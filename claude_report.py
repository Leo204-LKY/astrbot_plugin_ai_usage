"""Claude Code 额度摘要和每周曲线。"""
from __future__ import annotations

from datetime import datetime

from .agy_collectors import WEEK
from .pace import BG, CJK_FONTS, Analysis, PanelSpec, analyze, draw_panel
from .quota_report import format_quota_lines, fresh_series, weekly_subtitle


def build_analyses(store_series, now: float, lookback_h: float) -> list[Analysis]:
    return [
        analyze(series, now, lookback_h)
        for (provider, _), series in sorted(fresh_series(store_series, now).items())
        if provider == "claude"
    ]


def summary_text(analyses: list[Analysis], error: str, now: float, tz,
                 skipped: str = "", compact: bool = False) -> str:
    lines = [f"📊 Claude Code · {datetime.fromtimestamp(now, tz):%m-%d %H:%M}"]
    if skipped and not analyses:
        lines.append(f"ℹ️ {skipped}，已跳过")
    if error:
        lines.append(f"⚠️ 采集失败：{error}")
    visible = [a for a in analyses if a.cur.window not in ("5h", "weekly")] if compact else analyses
    lines.extend(format_quota_lines(visible, now, tz, strip_prefix=True))
    if not analyses and len(lines) == 1:
        lines.append("暂无额度数据")
    return "\n".join(lines)


def render_chart(store_series, now: float, tz, out_path: str, lookback_h: float = 24) -> str | None:
    store_series = fresh_series(store_series, now)
    weekly = store_series.get(("claude", "weekly"), [])
    if not weekly:
        return None
    five_hour = store_series.get(("claude", "5h"), [])
    aw = analyze(weekly, now, lookback_h)
    a5 = analyze(five_hour, now, lookback_h) if five_hour else None

    import matplotlib as mpl
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    axes_h, head, foot = 3.0, 1.25, 0.52
    height = axes_h + head + foot
    spec = PanelSpec(
        title="Claude Code · 每周额度",
        subtitle=weekly_subtitle(a5, aw, now),
        color="#D97757",
        cycle_sec=WEEK,
        span_days=7,
        icon_paths=("claude.png",),
    )
    with mpl.rc_context({"font.sans-serif": CJK_FONTS, "axes.unicode_minus": False}):
        fig = Figure(figsize=(7.2, height), facecolor=BG)
        FigureCanvasAgg(fig)
        ax = fig.subplots()
        draw_panel(ax, weekly, spec, now, tz, lookback_h)
        fig.subplots_adjust(left=0.095, right=0.905, top=1 - head / height, bottom=foot / height)
        fig.savefig(out_path, dpi=150, facecolor=BG)
    return out_path
