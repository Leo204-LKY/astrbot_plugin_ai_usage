"""分析（理论用量、耗尽预测）+ 图表 + 文字摘要。"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from .collectors import WEEK, Sample

PROVIDER_NAMES = {"antigravity": "Antigravity", "claude": "Claude Code", "codex": "Codex"}
PROVIDER_ORDER = ["antigravity", "claude", "codex"]


@dataclass
class Analysis:
    cur: Sample
    ideal: float | None        # 理论应已用 %
    rate: float | None         # %/小时
    rate_src: str              # "recent" / "window"
    eta: float | None          # 预计耗尽时间（epoch），None 表示重置前不会耗尽或无法估计
    idle: bool = False         # 周期还没开始计时（用完后没再用 / 从未用过），没有理论值和倒计时


IDLE_PCT = 0.5   # 低于这个用量视为“没用过”
DROP_PCT = 5.0   # 同一 reset_time 下用量回落超过这么多，视为被提前重置


def _same_window(a: Sample, b: Sample) -> bool:
    """a、b 为同一序列中相邻的两个采样（a 在前），判断是否属于同一额度周期。"""
    if a.used_pct < IDLE_PCT and b.used_pct < IDLE_PCT:
        return True  # 空闲期 reset_time 可能每次都往后滚，不能据此切段
    if b.used_pct < a.used_pct - DROP_PCT:
        return False  # 用量明显回落 = 重置了，即使 reset_time 没变
    if a.resets_at is None or b.resets_at is None:
        return a.resets_at is None and b.resets_at is None
    return abs(a.resets_at - b.resets_at) < 600


def _segments(series: list[Sample]) -> list[list[Sample]]:
    segs, seg = [], []
    for s in series:
        if seg and not _same_window(seg[-1], s):
            segs.append(seg)
            seg = []
        seg.append(s)
    if seg:
        segs.append(seg)
    return segs


def _idle(seg: list[Sample], now: float) -> bool:
    """这一段的周期是否还没开始计时。"""
    cur = seg[-1]
    if cur.used_pct >= IDLE_PCT:
        return False
    if cur.resets_at is None or cur.resets_at <= now:
        return True
    # agy 实测：未开始的桶 reset_time = 查询时刻 + 窗口长度（逐秒变化），单个采样即可识别
    if abs(cur.resets_at - (cur.ts + cur.window_sec)) < 120:
        return True
    # reset_time 跟着采集时间一起往后滚 = 还没开始，接口只是在报“如果现在开始，何时重置”
    for prev in reversed(seg[:-1]):
        gap = cur.ts - prev.ts
        if prev.resets_at and gap >= 300:
            return cur.resets_at - prev.resets_at >= gap * 0.5
    return False


def analyze(series: list[Sample], now: float, lookback_h: float = 3) -> Analysis:
    seg = _segments(series)[-1]
    cur = seg[-1]
    if _idle(seg, now):
        return Analysis(cur, None, None, "", None, idle=True)
    ideal = rate = eta = None
    src = ""
    start = cur.resets_at - cur.window_sec if cur.resets_at else None
    if start is not None:
        ideal = max(0.0, min(100.0, (now - start) / cur.window_sec * 100))
    # 当前周期内、最近 lookback 小时的点做线性回归
    pts = [s for s in seg if s.ts >= now - lookback_h * 3600]
    if len(pts) >= 3 and pts[-1].ts - pts[0].ts >= 1800:
        n = len(pts)
        mx = sum(p.ts for p in pts) / n
        my = sum(p.used_pct for p in pts) / n
        sxx = sum((p.ts - mx) ** 2 for p in pts)
        if sxx > 0:
            rate = sum((p.ts - mx) * (p.used_pct - my) for p in pts) / sxx * 3600
            src = "recent"
    if rate is None and start is not None and now - start > 600:
        rate = cur.used_pct / ((now - start) / 3600)  # 窗口内平均速率
        src = "window"
    if rate and rate > 0.01:
        t = now + (100 - cur.used_pct) / rate * 3600
        if cur.resets_at is None or t < cur.resets_at:
            eta = t
    return Analysis(cur, ideal, rate, src, eta)


# ---------------------------------------------------------------- 文字

WEEKDAYS = "一二三四五六日"


def _wd(d: datetime) -> str:
    return f"周{WEEKDAYS[d.weekday()]}"


def _fmt_dur(sec: float) -> str:
    sec = max(0, int(sec))
    d, h, m = sec // 86400, sec % 86400 // 3600, sec % 3600 // 60
    if d:
        return f"{d}天{h}小时"
    if h:
        return f"{h}小时{m}分"
    return f"{m}分钟"


def summary_text(analyses: dict[str, list[Analysis]], errors: dict[str, str], now: float, tz,
                 skipped: dict[str, str] | None = None) -> str:
    skipped = skipped or {}
    lines = [f"📊 AI 额度 · {datetime.fromtimestamp(now, tz):%m-%d %H:%M}"]
    for p in PROVIDER_ORDER:
        if p not in analyses and p not in errors and p not in skipped:
            continue
        lines.append(f"\n【{PROVIDER_NAMES[p]}】")
        if p in skipped and p not in analyses:
            lines.append(f"ℹ️ {skipped[p]}，已跳过")
        if p in errors:
            lines.append(f"⚠️ 采集失败：{errors[p]}")
        for a in analyses.get(p, []):
            c = a.cur
            parts = [f"{c.label.split(' · ', 1)[-1] if p != 'antigravity' else c.label}：剩 {100 - c.used_pct:.0f}%"]
            if a.idle:
                parts.append("⏸未开始（首次使用后开始计时）")
                lines.append(" | ".join(parts))
                continue
            if a.ideal is not None:
                diff = c.used_pct - a.ideal
                flag = "🔴" if diff > 10 else "🟡" if diff > 0 else "🟢"
                parts.append(f"{flag}理论 {a.ideal:.0f}% / 实际 {c.used_pct:.0f}%")
            if c.resets_at:
                parts.append(f"{_fmt_dur(c.resets_at - now)}后重置")
            if c.used_pct >= 99.5:
                parts.append("❌已用完")
            elif a.eta:
                eh = datetime.fromtimestamp(round(a.eta / 3600) * 3600, tz)
                parts.append(f"⏳预计{_wd(eh)}{eh:%H}:00耗尽")
            elif a.rate is not None and c.resets_at:
                parts.append("重置前用不完")
            lines.append(" | ".join(parts))
    if len(lines) == 1:
        lines.append("暂无额度数据（没有启用任何数据源）")
    return "\n".join(lines)


# ---------------------------------------------------------------- 图表

BG, PANEL, FG, MUTED, GRID = "#1c1c1e", "#2a2a2d", "#ececec", "#9a9aa0", "#3a3a3d"
RESET_RED = "#ff453a"
AHEAD_RED, BEHIND_GREEN = "#ff453a", "#30d158"   # 实际用量超前 / 落后于理论
BIN_SEC = 2 * 3600                                # 柱状图每根柱代表的时长
GROUPS = {  # key -> (标题, 主色)
    "gemini": ("Gemini 模型", "#4f8cff"),
    "claude-gpt": ("Claude / GPT 模型", "#d97757"),
}
CJK_FONTS = ["Microsoft YaHei", "SimHei", "PingFang SC", "Hiragino Sans GB",
             "Noto Sans CJK SC", "Source Han Sans SC", "WenQuanYi Micro Hei", "DejaVu Sans"]


def build_analyses(store_series, now, lookback_h, max_age=6 * 3600) -> dict[str, list[Analysis]]:
    out: dict[str, list[Analysis]] = {}
    for (p, w), series in sorted(store_series.items()):
        if not series or now - series[-1].ts > max_age:  # 太久没采到的窗口不显示
            continue
        out.setdefault(p, []).append(analyze(series, now, lookback_h))
    for p in out:
        out[p].sort(key=lambda a: (0 if a.cur.window.startswith("gemini") else 1, a.cur.window_sec))
    return out


def _interval_usage(sw: list[Sample]) -> list[tuple[float, float, float]]:
    """每个采集间隔新消耗的每周额度：(区间起点, 区间宽度秒, 消耗 %)。
    agy 的用量会小幅回吐（实测 ±1% 内），所以按周期内的最高水位算增量，回吐后再涨回来不重复计；
    跨周期且用量下降 = 重置，取重置后的用量；reset_time 变了但用量没降，只算增量。"""
    out = []
    hw = None
    for a, b in zip(sw, sw[1:]):
        if b.ts <= a.ts:
            continue
        if hw is None:
            hw = a.used_pct
        if not _same_window(a, b) and b.used_pct < a.used_pct:
            d, hw = b.used_pct, b.used_pct
        else:
            d, hw = max(0.0, b.used_pct - hw), max(hw, b.used_pct)
        out.append((a.ts, min(b.ts - a.ts, 3 * 3600), d))
    return out


def _binned_usage(sw: list[Sample], bin_sec: int = BIN_SEC) -> list[tuple[float, float]]:
    """把每个采集间隔的消耗按时间重叠比例分摊到固定时长的格子里：(格子起点, 消耗 %)。"""
    bins: dict[int, float] = {}
    for t, w, d in _interval_usage(sw):
        if d <= 0 or w <= 0:
            continue
        k = int(t // bin_sec)
        while k * bin_sec < t + w:
            lo, hi = max(t, k * bin_sec), min(t + w, (k + 1) * bin_sec)
            bins[k] = bins.get(k, 0.0) + d * (hi - lo) / w
            k += 1
    return sorted((k * bin_sec, v) for k, v in bins.items())


def _fill_pace(ax, sg: list[Sample], r: float, a0: float, a1: float, dt, alpha: float):
    """在 [a0, a1] 内给实际用量（阶梯）与理论用量（直线）之间填色。"""
    if a1 <= a0 or alpha <= 0:
        return
    ts = [s.ts for s in sg]
    n = 600
    grid = [a0 + (a1 - a0) * j / n for j in range(n + 1)]
    # 把采样时刻也放进网格，让填色边缘和阶梯折线对齐
    grid = sorted(set(grid + [t for t in ts if a0 < t < a1] + [t - 1 for t in ts if a0 < t - 1 < a1]))
    actual, ideal, x = [], [], []
    j = 0
    for t in grid:
        while j + 1 < len(ts) and ts[j + 1] <= t:
            j += 1
        actual.append(sg[j].used_pct)
        ideal.append((t - r + WEEK) / WEEK * 100)
        x.append(dt(t))
    ahead = [u >= v for u, v in zip(actual, ideal)]
    ax.fill_between(x, actual, ideal, where=ahead, interpolate=True, color=AHEAD_RED, alpha=alpha, lw=0, zorder=2)
    ax.fill_between(x, actual, ideal, where=[not a for a in ahead], interpolate=True,
                    color=BEHIND_GREEN, alpha=alpha, lw=0, zorder=2)


def _nice_ceil(v: float) -> float:
    for step in (0.5, 1, 2, 2.5, 5, 10, 20, 25, 50, 100):
        if v <= step:
            return step
    return v


def _draw_group(fig, ax, store_series, group, now, tz, lookback_h, days) -> bool:
    import matplotlib.dates as mdates
    from matplotlib.ticker import FuncFormatter, MaxNLocator, NullFormatter

    s5 = store_series.get(("antigravity", f"{group}:5h"), [])
    sw = store_series.get(("antigravity", f"{group}:weekly"), [])
    if not s5 and not sw:
        return False
    title, color = GROUPS.get(group, (group, "#4f8cff"))
    a5 = analyze(s5, now, lookback_h) if s5 else None
    aw = analyze(sw, now, lookback_h) if sw else None
    # 右端 = 预计耗尽和下次重置中较早的那个，往前数 7 天
    ends = [t for t in ((aw.eta, aw.cur.resets_at) if aw and not aw.idle else ()) if t and t > now]
    right = min(ends) if ends else now + 3 * 3600
    t0 = right - days * 86400
    pad = days * 86400 * 0.025
    s5 = [s for s in s5 if s.ts >= t0]
    sw = [s for s in sw if s.ts >= t0]

    def dt(t):
        return datetime.fromtimestamp(t, tz)

    def day_hm(t):
        d = dt(t)
        return f"{_wd(d)} {d:%H:%M}"

    # 右轴：每个采集间隔的消耗（柱）。左轴画在上层，柱在下层。
    ax2 = ax.twinx()
    ax.set_zorder(ax2.get_zorder() + 1)
    ax.patch.set_visible(False)
    ax2.set_facecolor(PANEL)
    bars = _binned_usage(sw)
    if bars:
        ax2.bar([dt(t) for t, _ in bars], [d for _, d in bars],
                width=BIN_SEC / 86400 * 0.78, align="edge",
                color=color, alpha=0.4, linewidth=0)
    # 刻度按 95 分位定，避免个别特别高的柱把其他柱压扁；超出的柱会被截断
    vals = sorted(d for _, d in bars if d > 0)
    p95 = vals[int(len(vals) * 0.95) - 1] if len(vals) >= 10 else (vals[-1] if vals else 0)
    ax2.set_ylim(0, _nice_ceil(max(p95, 0.5)) * 2)  # 柱大致只占下半部分，不挡折线
    ax2.yaxis.set_major_locator(MaxNLocator(5, steps=[1, 2, 2.5, 5, 10]))
    ax2.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:g}%"))
    ax2.tick_params(colors=color, labelsize=8)

    if sw:
        cur = aw.cur
        segs = _segments(sw)
        last = len(segs) - 1
        # 每一段：白线 = 理论已用；理论线与实际折线之间填色，红 = 用得比理论快，绿 = 有余量。
        # 当前周期亮，更早的周期淡，作为参考。
        # 每段只画到下一段开始为止（提前重置时旧周期的线不再延伸到现在），空闲未开始的段不画。
        prev_end = t0
        for i, sg in enumerate(segs):
            r = sg[-1].resets_at
            seg_end = segs[i + 1][0].ts if i < last else now
            if r is None or _idle(sg, sg[-1].ts if i < last else now):
                prev_end = max(prev_end, min(seg_end, now))
                continue
            a0, a1 = max(r - WEEK, prev_end), min(r, seg_end, now)
            if a1 > a0:
                k = 1.0 if i == last else 0.4
                ax.plot([dt(a0), dt(a1)], [(a0 - r + WEEK) / WEEK * 100, (a1 - r + WEEK) / WEEK * 100],
                        color="white", lw=1.1, alpha=0.85 * k)
                _fill_pace(ax, sg, r, max(a0, sg[0].ts), a1, dt, 0.2 if i == last else 0.07)
                prev_end = a1
        if cur.resets_at and not aw.idle:
            ax.plot([dt(now), dt(cur.resets_at)], [aw.ideal, 100], color="white", lw=1, alpha=0.25, ls=(0, (2, 3)))

        # 折线：每周已用（贴顶 100% 时不能被裁掉一半，所以 clip_on=False）
        for i, sg in enumerate(segs):
            ax.plot([dt(s.ts) for s in sg], [s.used_pct for s in sg], color=color,
                    lw=1.7 if i == last else 1.2, alpha=1 if i == last else 0.5,
                    drawstyle="steps-post", solid_joinstyle="miter", clip_on=False, zorder=4)
        ax.plot([dt(cur.ts)], [cur.used_pct], "o", color=color, ms=4.5, clip_on=False, zorder=5)

        # 预测：虚线 + 耗尽点的 ×
        if aw.rate and aw.rate > 0 and cur.used_pct < 99.5:
            end = aw.eta or cur.resets_at
            if end:
                y_end = min(100, cur.used_pct + aw.rate * (end - now) / 3600)
                ax.plot([dt(now), dt(end)], [cur.used_pct, y_end], ls=(0, (4, 3)), color=color, lw=1.4,
                        clip_on=False, zorder=4)
                if aw.eta:
                    ax.plot([dt(aw.eta)], [100], marker="X", color=RESET_RED, ms=8, clip_on=False, zorder=6)
                    eh = dt(round(aw.eta / 3600) * 3600)
                    ax.annotate(f"{_wd(eh)} {eh:%H}:00", (dt(aw.eta), 100), xytext=(6, -20),
                                textcoords="offset points", ha="right", color=RESET_RED, fontsize=9, zorder=7,
                                bbox=dict(boxstyle="round,pad=0.25", fc=PANEL, ec="none"))

        # 红色竖虚线：上次 / 下次重置，时间标在图框上方
        if cur.resets_at and not aw.idle:
            for t, ha in ((cur.resets_at - WEEK, "left"), (cur.resets_at, "right")):
                if t0 - 60 <= t <= right + 60:
                    ax.axvline(dt(t), color=RESET_RED, ls="--", lw=1.2, alpha=0.85)
                    ax.annotate(day_hm(t), (dt(t), 1), xycoords=("data", "axes fraction"),
                                xytext=(3 if ha == "left" else -3, 3), textcoords="offset points",
                                color=RESET_RED, fontsize=8.5, va="bottom", ha=ha)

    ax.axvline(dt(now), color=MUTED, lw=0.8, alpha=0.6)
    ax.set_xlim(dt(t0 - pad * 0.3), dt(right + pad))
    ax.set_ylim(0, 100)
    ax.set_yticks(range(0, 101, 20))
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:.0f}%"))
    # 0 点画分隔线，星期名写在当天正中（12 点）
    ax.xaxis.set_major_locator(mdates.DayLocator(tz=tz))
    ax.xaxis.set_major_formatter(NullFormatter())
    ax.xaxis.set_minor_locator(mdates.HourLocator(byhour=12, tz=tz))
    ax.xaxis.set_minor_formatter(FuncFormatter(lambda v, _: _wd(mdates.num2date(v, tz))))
    ax.tick_params(which="both", colors=MUTED, labelsize=8)
    ax.tick_params(axis="x", which="both", length=0, pad=6)
    ax.grid(True, which="major", color=GRID, lw=0.6)  # 双轴时 ax2 的 x 刻度被隐藏，网格要画在 ax 上
    ax.set_axisbelow(True)
    for sp in (*ax.spines.values(), *ax2.spines.values()):
        sp.set_visible(False)

    # 标题 + 两行关键数字
    lines = []
    if aw:
        c = aw.cur
        s = f"每周  剩余 {100 - c.used_pct:.0f}%"
        if aw.idle:
            s += "  ·  未开始（首次使用后开始计时）"
        elif aw.ideal is not None:
            s += f"  ·  理论应用 {aw.ideal:.0f}% / 实际 {c.used_pct:.0f}%"
        lines.append(s)
    if a5:
        c = a5.cur
        s = f"5小时  剩余 {100 - c.used_pct:.0f}%"
        if a5.idle:
            s += "  ·  未开始（首次使用后开始计时）"
        elif c.resets_at:
            s += f"  ·  {_fmt_dur(c.resets_at - now)}后重置"
        lines.append(s)
    ax.annotate(f"Antigravity · {title}", (0, 1), xycoords="axes fraction", xytext=(0, 56),
                textcoords="offset points", color=FG, fontsize=14, fontweight="bold", va="bottom")
    ax.annotate("\n".join(lines), (0, 1), xycoords="axes fraction", xytext=(0, 24),
                textcoords="offset points", color=MUTED, fontsize=9.5, va="bottom", linespacing=1.5)
    return True


def render_chart(store_series: dict[tuple[str, str], list[Sample]], now: float, tz, out_path: str,
                 lookback_h: float = 3, days: float = 7) -> str | None:
    """所有模型组竖向拼成一张适合手机竖屏的图。
    左轴：每周已用（折线）+ 理论已用（白线）；右轴：每个采集间隔的消耗（柱）；红色竖虚线：每周重置。"""
    groups = [g for g in GROUPS
              if store_series.get(("antigravity", f"{g}:weekly")) or store_series.get(("antigravity", f"{g}:5h"))]
    if not groups:  # 没有 Antigravity 数据（例如没装 agy）就不出图
        return None

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams["font.sans-serif"] = CJK_FONTS
    plt.rcParams["axes.unicode_minus"] = False
    n = len(groups)
    axes_h, head, foot, gap = 3.0, 1.25, 0.4, 1.65  # 英寸：图高、顶部标题区、底部、两图之间
    height = n * axes_h + head + foot + (n - 1) * gap
    fig, axes = plt.subplots(n, 1, figsize=(7.2, height), facecolor=BG, squeeze=False)
    for ax, g in zip(axes[:, 0], groups):
        _draw_group(fig, ax, store_series, g, now, tz, lookback_h, days)
    fig.subplots_adjust(left=0.085, right=0.915, top=1 - head / height, bottom=foot / height,
                        hspace=gap / axes_h)
    fig.savefig(out_path, dpi=150, facecolor=BG)
    plt.close(fig)
    return out_path
