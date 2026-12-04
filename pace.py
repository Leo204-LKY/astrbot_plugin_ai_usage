"""理论配额 vs 实际用量的预测曲线核心（/agy 和 /qwen 共用）。

口径（沿用 agy 那套，qwen 只是换了周期长度和配色）：
- 理论已用 % = 周期已过时长 / 周期总时长 × 100（默认周期内匀速可用）
- 实际已用 % = 采样里的 used_pct
- 实际低于理论 = 还有余量（绿填充），高于理论 = 会提前用完（红填充）
- 采样对象只要有 ts / used_pct / resets_at / window_sec 四个字段就能画，
  不依赖任何具体采集器（agy_collectors.Sample 或 qwen 的采样都行）
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

BG, PANEL, FG, MUTED, GRID = "#1c1c1e", "#2a2a2d", "#ececec", "#9a9aa0", "#3a3a3d"
RESET_RED = "#ff453a"
AHEAD_RED, BEHIND_GREEN = "#ff453a", "#30d158"   # 实际用量超前 / 落后于理论
CJK_FONTS = ["Microsoft YaHei", "SimHei", "PingFang SC", "Hiragino Sans GB",
             "Noto Sans CJK SC", "Source Han Sans SC", "WenQuanYi Micro Hei", "DejaVu Sans"]

IDLE_PCT = 0.5   # 低于这个用量视为“没用过”
DROP_PCT = 5.0   # 同一 reset_time 下用量回落超过这么多，视为被提前重置
WEEKDAYS = "一二三四五六日"


def weekday_label(d) -> str:
    return f"周{WEEKDAYS[d.weekday()]}"


def fmt_dur(sec: float) -> str:
    sec = max(0, int(sec))
    d, h, m = sec // 86400, sec % 86400 // 3600, sec % 3600 // 60
    if d:
        return f"{d}天{h}小时"
    if h:
        return f"{h}小时{m}分"
    return f"{m}分钟"


# ---------------------------------------------------------------- 分析


@dataclass
class Analysis:
    cur: object               # 当前周期的最后一个采样
    ideal: float | None       # 理论应已用 %
    rate: float | None        # %/小时
    rate_src: str             # "recent" / "window"
    eta: float | None         # 预计耗尽时间（epoch），None 表示重置前不会耗尽或无法估计
    idle: bool = False        # 周期还没开始计时（用完后没再用 / 从未用过），没有理论值和倒计时


def same_window(a, b) -> bool:
    """a、b 为同一序列中相邻的两个采样（a 在前），判断是否属于同一额度周期。"""
    if a.used_pct < IDLE_PCT and b.used_pct < IDLE_PCT:
        return True  # 空闲期 reset_time 可能每次都往后滚，不能据此切段
    if b.used_pct < a.used_pct - DROP_PCT:
        return False  # 用量明显回落 = 重置了，即使 reset_time 没变
    if a.resets_at is None or b.resets_at is None:
        return a.resets_at is None and b.resets_at is None
    return abs(a.resets_at - b.resets_at) < 600


def segments(series: list) -> list[list]:
    segs, seg = [], []
    for s in series:
        if seg and not same_window(seg[-1], s):
            segs.append(seg)
            seg = []
        seg.append(s)
    if seg:
        segs.append(seg)
    return segs


def is_idle(seg: list, now: float) -> bool:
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


def analyze(series: list, now: float, lookback_h: float = 3) -> Analysis:
    seg = segments(series)[-1]
    cur = seg[-1]
    if is_idle(seg, now):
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


# ---------------------------------------------------------------- 每间隔消耗


def interval_usage(sw: list) -> list[tuple[float, float, float]]:
    """每个采集间隔新消耗的额度：(区间起点, 区间宽度秒, 消耗 %)。

    用量会小幅回吐（agy 实测 ±1%），所以按周期内的最高水位算增量，回吐后再涨回来不重复计；
    跨周期且用量下降 = 重置，取重置后的用量；reset_time 变了但用量没降，只算增量。"""
    out = []
    hw = None
    for a, b in zip(sw, sw[1:]):
        if b.ts <= a.ts:
            continue
        if hw is None:
            hw = a.used_pct
        if not same_window(a, b) and b.used_pct < a.used_pct:
            d, hw = b.used_pct, b.used_pct
        else:
            d, hw = max(0.0, b.used_pct - hw), max(hw, b.used_pct)
        out.append((a.ts, min(b.ts - a.ts, 3 * 3600), d))
    return out


def binned_usage(sw: list, bin_sec: float) -> list[tuple[float, float]]:
    """把每个采集间隔的消耗按时间重叠比例分摊到固定时长的格子里：(格子起点, 消耗 %)。"""
    bins: dict[int, float] = {}
    for t, w, d in interval_usage(sw):
        if d <= 0 or w <= 0:
            continue
        k = int(t // bin_sec)
        while k * bin_sec < t + w:
            lo, hi = max(t, k * bin_sec), min(t + w, (k + 1) * bin_sec)
            bins[k] = bins.get(k, 0.0) + d * (hi - lo) / w
            k += 1
    return sorted((k * bin_sec, v) for k, v in bins.items())


def fill_pace(ax, sg: list, cycle_end: float, cycle_sec: float, a0: float, a1: float, dt, alpha: float):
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
        ideal.append((t - cycle_end + cycle_sec) / cycle_sec * 100)
        x.append(dt(t))
    ahead = [u >= v for u, v in zip(actual, ideal)]
    ax.fill_between(x, actual, ideal, where=ahead, interpolate=True, color=AHEAD_RED, alpha=alpha, lw=0, zorder=2)
    ax.fill_between(x, actual, ideal, where=[not a for a in ahead], interpolate=True,
                    color=BEHIND_GREEN, alpha=alpha, lw=0, zorder=2)


def nice_ceil(v: float) -> float:
    for step in (0.5, 1, 2, 2.5, 5, 10, 20, 25, 50, 100):
        if v <= step:
            return step
    return v


# ---------------------------------------------------------------- 画一个面板


@dataclass
class PanelSpec:
    title: str                       # 大标题，例如 "Qwen Token Plan · 月度额度"
    subtitle: list[str]              # 标题下的灰字行
    color: str                       # 该面板的主色（折线 / 右轴 / 柱）
    cycle_sec: float                 # 一个额度周期多长（秒）
    bin_sec: float = 2 * 3600        # 右轴柱子每根代表多久
    span_days: float | None = None   # X 轴宽度（天），默认 = 一个周期
    right: float | None = None       # X 轴右端 epoch，默认 min(预计耗尽, 下次重置)
    y_floor: float = 0.5             # 右轴最小量程（%）；柱高按 95 分位定


def draw_panel(ax, series: list, spec: PanelSpec, now: float, tz, lookback_h: float = 3) -> bool:
    """在一个 Axes 上画「理论 vs 实际」预测曲线。series 为空时只画空的坐标轴。"""
    import matplotlib.dates as mdates
    from matplotlib.ticker import FuncFormatter, MaxNLocator, NullFormatter

    sw = list(series or [])
    aw = analyze(sw, now, lookback_h) if sw else None
    cur = aw.cur if aw else None
    # 右端 = 预计耗尽和下次重置中较早的那个
    ends = [t for t in ((aw.eta, cur.resets_at) if aw and not aw.idle else ()) if t and t > now]
    right = spec.right or (min(ends) if ends else now + 3 * 3600)
    span = spec.span_days * 86400 if spec.span_days else (max(cur.window_sec, 86400) if cur else 86400)
    t0 = right - span
    pad = span * 0.025
    if sw:
        sw = [s for s in sw if s.ts >= t0]

    def dt(t):
        return datetime.fromtimestamp(t, tz)

    def day_hm(t):
        d = dt(t)
        return f"{weekday_label(d)} {d:%H:%M}"

    # 右轴：每个采集间隔的消耗（柱）。左轴画在上层，柱在下层。
    ax2 = ax.twinx()
    ax.set_zorder(ax2.get_zorder() + 1)
    ax.patch.set_visible(False)
    ax2.set_facecolor(PANEL)
    bars = binned_usage(sw, spec.bin_sec) if sw else []
    if bars:
        ax2.bar([dt(t) for t, _ in bars], [d for _, d in bars],
                width=spec.bin_sec / 86400 * 0.78, align="edge",
                color=spec.color, alpha=0.4, linewidth=0)
    # 刻度按 95 分位定，避免个别特别高的柱把其他柱压扁；超出的柱会被截断
    vals = sorted(d for _, d in bars if d > 0)
    p95 = vals[int(len(vals) * 0.95) - 1] if len(vals) >= 10 else (vals[-1] if vals else 0)
    ax2.set_ylim(0, nice_ceil(max(p95, spec.y_floor)) * 2)  # 柱大致只占下半部分，不挡折线
    ax2.yaxis.set_major_locator(MaxNLocator(5, steps=[1, 2, 2.5, 5, 10]))
    ax2.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:g}%"))
    ax2.tick_params(colors=spec.color, labelsize=8)

    if sw and cur is not None:
        segs = segments(sw)
        last = len(segs) - 1
        # 每一段：白线 = 理论已用；理论线与实际折线之间填色，红 = 用得比理论快，绿 = 有余量。
        # 当前周期亮，更早的周期淡，作为参考。
        # 每段只画到下一段开始为止（提前重置时旧周期的线不再延伸到现在），空闲未开始的段不画。
        prev_end = t0
        for i, sg in enumerate(segs):
            r = sg[-1].resets_at
            seg_end = segs[i + 1][0].ts if i < last else now
            if r is None or is_idle(sg, sg[-1].ts if i < last else now):
                prev_end = max(prev_end, min(seg_end, now))
                continue
            a0, a1 = max(r - spec.cycle_sec, prev_end), min(r, seg_end, now)
            if a1 > a0:
                k = 1.0 if i == last else 0.4
                ax.plot([dt(a0), dt(a1)],
                        [(a0 - r + spec.cycle_sec) / spec.cycle_sec * 100,
                         (a1 - r + spec.cycle_sec) / spec.cycle_sec * 100],
                        color="white", lw=1.1, alpha=0.85 * k)
                fill_pace(ax, sg, r, spec.cycle_sec, max(a0, sg[0].ts), a1, dt, 0.2 if i == last else 0.07)
                prev_end = a1
        if cur.resets_at and not aw.idle:
            ax.plot([dt(now), dt(cur.resets_at)], [aw.ideal, 100], color="white", lw=1, alpha=0.25, ls=(0, (2, 3)))

        # 折线：周期内已用（贴顶 100% 时不能被裁掉一半，所以 clip_on=False）
        for i, sg in enumerate(segs):
            ax.plot([dt(s.ts) for s in sg], [s.used_pct for s in sg], color=spec.color,
                    lw=1.7 if i == last else 1.2, alpha=1 if i == last else 0.5,
                    drawstyle="steps-post", solid_joinstyle="miter", clip_on=False, zorder=4)
        ax.plot([dt(cur.ts)], [cur.used_pct], "o", color=spec.color, ms=4.5, clip_on=False, zorder=5)

        # 预测：虚线 + 耗尽点的 ×
        if aw.rate and aw.rate > 0 and cur.used_pct < 99.5:
            end = aw.eta or cur.resets_at
            if end:
                y_end = min(100, cur.used_pct + aw.rate * (end - now) / 3600)
                ax.plot([dt(now), dt(end)], [cur.used_pct, y_end], ls=(0, (4, 3)), color=spec.color, lw=1.4,
                        clip_on=False, zorder=4)
                if aw.eta:
                    ax.plot([dt(aw.eta)], [100], marker="X", color=RESET_RED, ms=8, clip_on=False, zorder=6)
                    eh = dt(round(aw.eta / 3600) * 3600)
                    ax.annotate(f"{weekday_label(eh)} {eh:%H}:00", (dt(aw.eta), 100), xytext=(6, -20),
                                textcoords="offset points", ha="right", color=RESET_RED, fontsize=9, zorder=7,
                                bbox=dict(boxstyle="round,pad=0.25", fc=PANEL, ec="none"))

        # 红色竖虚线：上次 / 下次重置，时间标在图框上方
        if cur.resets_at and not aw.idle:
            for t, ha in ((cur.resets_at - spec.cycle_sec, "left"), (cur.resets_at, "right")):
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
    if span <= 9 * 86400:
        # 短周期（agy 一周）：0 点画分隔线，星期名写在当天正中（12 点）
        ax.xaxis.set_major_locator(mdates.DayLocator(tz=tz))
        ax.xaxis.set_major_formatter(NullFormatter())
        ax.xaxis.set_minor_locator(mdates.HourLocator(byhour=12, tz=tz))
        ax.xaxis.set_minor_formatter(FuncFormatter(lambda v, _: weekday_label(mdates.num2date(v, tz))))
    else:
        # 长周期（qwen 一个月）：每 7 天一条主刻度 + 日期标签，免得挤成一团
        step = 7 if span > 14 * 86400 else 3
        ax.xaxis.set_major_locator(mdates.DayLocator(interval=step, tz=tz))
        ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{mdates.num2date(v, tz):%m/%d}"))
        ax.xaxis.set_minor_locator(mdates.DayLocator(tz=tz))
        ax.xaxis.set_minor_formatter(NullFormatter())
    ax.tick_params(which="both", colors=MUTED, labelsize=8)
    ax.tick_params(axis="x", which="both", length=0, pad=6)
    ax.grid(True, which="major", color=GRID, lw=0.6)  # 双轴时 ax2 的 x 刻度被隐藏，网格要画在 ax 上
    ax.set_axisbelow(True)
    for sp in (*ax.spines.values(), *ax2.spines.values()):
        sp.set_visible(False)

    # 标题 + 关键数字
    ax.annotate(spec.title, (0, 1), xycoords="axes fraction", xytext=(0, 56),
                textcoords="offset points", color=FG, fontsize=14, fontweight="bold", va="bottom")
    ax.annotate("\n".join(spec.subtitle or []), (0, 1), xycoords="axes fraction", xytext=(0, 24),
                textcoords="offset points", color=MUTED, fontsize=9.5, va="bottom", linespacing=1.5)
    return bool(sw)
