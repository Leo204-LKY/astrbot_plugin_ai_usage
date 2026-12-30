"""分析（理论用量、耗尽预测）+ 文字摘要 + 图表排版。

曲线本体在 pace.py（/agy 和 /qwen 共用同一套画法），这里只做 agy 侧的事：
按模型组取序列、整理文字摘要、把各组的图竖着拼成一张手机竖屏图。
"""
from __future__ import annotations

from datetime import datetime

from .agy_collectors import WEEK, Sample
from .pace import (
    BG,
    CJK_FONTS,
    Analysis,
    PanelSpec,
    analyze,
    draw_panel,
)

from .quota_report import format_quota_lines, fresh_series, weekly_subtitle

BIN_SEC = 2 * 3600                                # 柱状图每根柱代表的时长
GROUPS = {  # key -> (标题, 主色)
    "gemini": ("Gemini 模型", "#4285F4"),
    "claude-gpt": ("Claude / GPT 模型", "#10A37F"),
}
GROUP_SHORT_NAMES = {
    "gemini": "Gemini",
    "claude-gpt": "Claude+GPT",
}
GROUP_ICONS = {
    "gemini": ("gemini.png",),
    "claude-gpt": ("claude.png", "openai.png"),
}


# ---------------------------------------------------------------- 文字


def summary_text(analyses: list[Analysis], error: str, now: float, tz,
                 skipped: str = "", compact: bool = False) -> str:
    lines = [f"📊 Antigravity · {datetime.fromtimestamp(now, tz):%m-%d %H:%M}"]
    if skipped and not analyses:
        lines.append(f"ℹ️ {skipped}，已跳过")
    if error:
        lines.append(f"⚠️ 采集失败：{error}")
    if compact:
        by_group: dict[str, dict[str, Analysis]] = {}
        for a in analyses:
            g, _, kind = a.cur.window.partition(":")
            by_group.setdefault(g, {})[kind or "weekly"] = a
        ordered_groups = [g for g in GROUPS if g in by_group] + [g for g in by_group if g not in GROUPS]
        for g in ordered_groups:
            grp = by_group[g]
            glabel = GROUP_SHORT_NAMES.get(g, g)
            present = list(grp.values())
            if present and all(a.idle for a in present):
                lines.append(f"{glabel}：未开始")
                continue
            parts = []
            aw = grp.get("weekly")
            a5 = grp.get("5h")
            if aw is not None:
                if aw.idle:
                    parts.append("周未开始")
                else:
                    s = f"周剩 {100 - aw.cur.used_pct:.0f}%"
                    if aw.cur.used_pct >= 99.5:
                        s += " ❌已用完"
                    parts.append(s)
            if a5 is not None:
                if a5.idle:
                    parts.append("5h未开始")
                else:
                    s = f"5h剩 {100 - a5.cur.used_pct:.0f}%"
                    if a5.cur.used_pct >= 99.5:
                        s += " ❌已用完"
                    parts.append(s)
            for k, a in grp.items():
                if k not in ("weekly", "5h"):
                    if a.idle:
                        parts.append(f"{k}未开始")
                    else:
                        s = f"{k}剩 {100 - a.cur.used_pct:.0f}%"
                        if a.cur.used_pct >= 99.5:
                            s += " ❌已用完"
                        parts.append(s)
            lines.append(f"{glabel}：{' | '.join(parts)}")
    else:
        lines.extend(format_quota_lines(analyses, now, tz))
    if len(lines) == 1:
        lines.append("暂无额度数据")
    return "\n".join(lines)


def build_analyses(store_series, now, lookback_h, max_age=6 * 3600) -> list[Analysis]:
    out = [
        analyze(series, now, lookback_h)
        for (provider, _), series in sorted(fresh_series(store_series, now, max_age).items())
        if provider == "antigravity"
    ]
    out.sort(key=lambda a: (0 if a.cur.window.startswith("gemini") else 1, a.cur.window_sec))
    return out


def _draw_group(ax, title, color, icons, s5, sw, now, tz, lookback_h, days,
                shared_xlim: tuple[float, float] | None = None) -> bool:
    a5 = analyze(s5, now, lookback_h) if s5 else None
    aw = analyze(sw, now, lookback_h) if sw else None
    t0 = right = None
    if (aw is None or aw.idle) and shared_xlim is not None:
        t0, right = shared_xlim
    spec = PanelSpec(
        title=title,
        subtitle=weekly_subtitle(a5, aw, now),
        color=color,
        cycle_sec=WEEK,
        bin_sec=BIN_SEC,
        span_days=days,
        right=right,
        t0=t0,
        icon_paths=icons,
    )
    return draw_panel(ax, sw, spec, now, tz, lookback_h)


def render_chart(store_series: dict[tuple[str, str], list[Sample]], now: float, tz, out_path: str,
                 lookback_h: float = 24, days: float = 7) -> str | None:
    """所有模型组竖向拼成一张适合手机竖屏的图。
    左轴：每周已用（折线）+ 理论已用（白线）；右轴：每个采集间隔的消耗（柱）；红色竖虚线：每周重置。"""
    store_series = fresh_series(store_series, now)
    panels = []
    for group, (title, color) in GROUPS.items():
        s5 = store_series.get(("antigravity", f"{group}:5h"), [])
        sw = store_series.get(("antigravity", f"{group}:weekly"), [])
        if s5 or sw:
            panels.append((f"Antigravity · {title}", color, GROUP_ICONS[group], s5, sw))
    if not panels:
        return None

    # 寻找首个活动周期面板的 X 轴范围，供空闲面板对齐「现在」竖线
    shared_xlim: tuple[float, float] | None = None
    for _, _, _, _, sw in panels:
        if sw:
            aw = analyze(sw, now, lookback_h)
            if not aw.idle and aw.cur.resets_at:
                shared_xlim = (aw.cur.resets_at - WEEK, aw.cur.resets_at)
                break

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams["font.sans-serif"] = CJK_FONTS
    plt.rcParams["axes.unicode_minus"] = False
    n = len(panels)
    axes_h, head, foot, gap = 3.0, 1.25, 0.52, 1.72  # 英寸：图高、顶部标题区、底部（双行刻度）、两图之间
    height = n * axes_h + head + foot + (n - 1) * gap
    fig, axes = plt.subplots(n, 1, figsize=(7.2, height), facecolor=BG, squeeze=False)
    for ax, (title, color, icons, s5, sw) in zip(axes[:, 0], panels):
        _draw_group(ax, title, color, icons, s5, sw, now, tz, lookback_h, days, shared_xlim=shared_xlim)
    fig.subplots_adjust(left=0.095, right=0.905, top=1 - head / height, bottom=foot / height,
                        hspace=gap / axes_h)
    fig.savefig(out_path, dpi=150, facecolor=BG)
    plt.close(fig)
    return out_path
