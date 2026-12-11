"""分析（理论用量、耗尽预测）+ 文字摘要 + 图表排版。

曲线本体在 pace.py（/agy 和 /qwen 共用同一套画法），这里只做 agy 侧的事：
按模型组取序列、整理文字摘要、把各组的图竖着拼成一张手机竖屏图，并在家庭模式下叠加成员彩色折线。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from .agy_collectors import WEEK, Sample
from .agy_family import FamilyBreakdown, UNTRACKED_HIDE_THRESHOLD
from .pace import (
    BG,
    CJK_FONTS,
    Analysis,
    OverlayCurve,
    PanelSpec,
    analyze,
    draw_panel,
    fmt_dur,
    legend_extra_inches,
)
from .quota_report import format_quota_lines, weekly_subtitle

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


def _fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(max(0, int(n)))


def _fmt_ago(ts: float, now: float, tz) -> str:
    if not ts or ts <= 0:
        return "暂无"
    diff = now - ts
    if diff < 60:
        return "刚刚"
    if diff < 3600:
        return f"{int(diff // 60)}分钟前"
    if diff < 24 * 3600:
        return f"{int(diff // 3600)}小时前"
    return f"{datetime.fromtimestamp(ts, tz):%m-%d %H:%M}"


def _format_family_compact_line(bd: FamilyBreakdown | None) -> str:
    if bd is None or bd.idle:
        return ""
    curves = bd.chart_curves
    if not curves:
        return ""
    parts = [f"{c.name} {c.total_pct:.1f}%" for c in curves]
    return "  └ " + " · ".join(parts)


# ---------------------------------------------------------------- 文字


def summary_text(
    analyses: list[Analysis],
    error: str,
    now: float,
    tz,
    skipped: str = "",
    compact: bool = False,
    family_breakdowns: dict[str, FamilyBreakdown] | None = None,
    relay_warning: str = "",
) -> str:
    header = "📊 Antigravity 家庭额度" if family_breakdowns else "📊 Antigravity"
    lines = [f"{header} · {datetime.fromtimestamp(now, tz):%m-%d %H:%M}"]
    if skipped and not analyses:
        lines.append(f"ℹ️ {skipped}，已跳过")
    if error:
        lines.append(f"⚠️ 采集失败：{error}")
    if relay_warning:
        lines.append(f"⚠️ 中转同步异常（已用本地缓存）：{relay_warning}")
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
            if family_breakdowns:
                sub = _format_family_compact_line(family_breakdowns.get(g))
                if sub:
                    lines.append(sub)
    else:
        lines.extend(format_quota_lines(analyses, now, tz))
        if family_breakdowns:
            fb_lines = []
            for g in GROUPS:
                bd = family_breakdowns.get(g)
                if bd is None or bd.idle or not bd.chart_curves:
                    continue
                glabel = GROUP_SHORT_NAMES.get(g, g)
                parts = [f"{c.name} {c.total_pct:.1f}%({c.share_pct:.0f}%)" for c in bd.chart_curves]
                fb_lines.append(f"{glabel}周分账：{' · '.join(parts)}")
            if fb_lines:
                lines.append("")
                lines.append("【家庭本周分账】")
                lines.extend(fb_lines)
    if len(lines) == 1:
        lines.append("暂无额度数据")
    return "\n".join(lines)


def members_detail_text(
    family_breakdowns: dict[str, FamilyBreakdown],
    activity_by_member: dict[str, dict[str, Any]],
    *,
    relay_error: str,
    last_sync_ts: float,
    now: float,
    tz,
) -> str:
    """生成 `/agy 成员` 的家庭周额度明细与设备同步状态文字报告。"""
    lines = [f"👨‍👩‍👧‍👦 Antigravity 家庭周额度明细 · {datetime.fromtimestamp(now, tz):%m-%d %H:%M}"]
    if relay_error:
        lines.append(f"⚠️ 中转同步异常（已用本地缓存）：{relay_error}")
    elif last_sync_ts > 0:
        lines.append(f"中转同步：{_fmt_ago(last_sync_ts, now, tz)}")

    has_pool = False
    for g in GROUPS:
        bd = family_breakdowns.get(g)
        if bd is None:
            continue
        has_pool = True
        glabel = GROUP_SHORT_NAMES.get(g, g)
        if bd.idle:
            lines.append(f"\n【{glabel} · 每周】未开始")
            continue
        reset_tail = f" · {fmt_dur(bd.cycle_end - now)}后重置" if bd.cycle_end and bd.cycle_end > now else ""
        lines.append(
            f"\n【{glabel} · 每周】全家已用 {bd.total_used_pct:.1f}%（剩 {100.0 - bd.total_used_pct:.1f}%{reset_tail}）"
        )
        rank = 0
        for m in bd.members:
            if m.total_pct < 0.05 and m.event_count <= 0:
                continue
            rank += 1
            total_tok = m.input_tokens + m.cache_read_tokens + m.output_tokens
            tok_part = f" · {_fmt_tokens(total_tok)} tok" if total_tok > 0 else ""
            lines.append(f"{rank}. {m.name}：{m.total_pct:.1f}%（占 {m.share_pct:.0f}%{tok_part}）")
        if bd.untracked is not None and bd.untracked.total_pct >= UNTRACKED_HIDE_THRESHOLD:
            lines.append(f"· {bd.untracked.name}：{bd.untracked.total_pct:.1f}%（占 {bd.untracked.share_pct:.0f}%）")
        if rank == 0 and (bd.untracked is None or bd.untracked.total_pct < UNTRACKED_HIDE_THRESHOLD):
            lines.append("暂无成员消耗记录")

    if not has_pool:
        lines.append("\n暂无 Antigravity 每周总表采样，请稍后再查或发送 /agy 刷新。")

    if activity_by_member:
        lines.append("\n【近 14 天成员同步状态】")
        ordered = sorted(
            activity_by_member.values(),
            key=lambda x: (-float(x.get("last_event_ts") or 0.0), str(x.get("member") or "")),
        )
        for item in ordered:
            dev_cnt = int(item.get("device_count") or 0)
            ev_cnt = int(item.get("events_count") or 0)
            last_ev = _fmt_ago(float(item.get("last_event_ts") or 0.0), now, tz)
            lines.append(f"· {item['member']}：{dev_cnt} 台设备 · {ev_cnt} 次调用 · 最近活跃 {last_ev}")
    else:
        lines.append("\n尚未收到任何成员设备的上报记录。")

    return "\n".join(lines)


def build_analyses(store_series, now, lookback_h, max_age=6 * 3600) -> list[Analysis]:
    out = [
        analyze(series, now, lookback_h)
        for (provider, _), series in sorted(store_series.items())
        if provider == "antigravity" and series and now - series[-1].ts <= max_age
    ]
    out.sort(key=lambda a: (0 if a.cur.window.startswith("gemini") else 1, a.cur.window_sec))
    return out


def _overlays_from_breakdown(bd: FamilyBreakdown | None) -> tuple[OverlayCurve, ...]:
    if bd is None or bd.idle:
        return ()
    return tuple(
        OverlayCurve(
            label=c.name,
            color=c.color,
            points=c.points,
            total_pct=c.total_pct,
            share_pct=c.share_pct,
            dashed=c.is_untracked,
        )
        for c in bd.chart_curves
    )


def _draw_group(
    ax,
    title,
    color,
    icons,
    s5,
    sw,
    now,
    tz,
    lookback_h,
    days,
    shared_xlim: tuple[float, float] | None = None,
    overlay_curves: tuple[OverlayCurve, ...] = (),
) -> bool:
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
        overlay_curves=overlay_curves,
        dim_background=bool(overlay_curves),
        legend_cols=2,
        total_legend_label="全家总计" if overlay_curves else "",
    )
    return draw_panel(ax, sw, spec, now, tz, lookback_h)


def render_chart(
    store_series: dict[tuple[str, str], list[Sample]],
    now: float,
    tz,
    out_path: str,
    lookback_h: float = 24,
    days: float = 7,
    family_breakdowns: dict[str, FamilyBreakdown] | None = None,
) -> str | None:
    """所有模型组竖向拼成一张适合手机竖屏的图。
    左轴：每周已用（折线）+ 理论已用（白线）+ 家庭成员分色折线；右轴：新增消耗柱；红色竖虚线：每周重置。"""
    panels = []
    for group, (title, color) in GROUPS.items():
        s5 = store_series.get(("antigravity", f"{group}:5h"), [])
        sw = store_series.get(("antigravity", f"{group}:weekly"), [])
        if s5 or sw:
            overlays = _overlays_from_breakdown((family_breakdowns or {}).get(group))
            panels.append((f"Antigravity · {title}", color, GROUP_ICONS[group], s5, sw, overlays))
    if not panels:
        return None

    # 寻找首个活动周期面板的 X 轴范围，供空闲面板对齐「现在」竖线
    shared_xlim: tuple[float, float] | None = None
    for _, _, _, _, sw, _ in panels:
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
    axes_h, head, foot, base_gap = 3.0, 1.25, 0.52, 1.72
    left, right_edge = 0.095, 0.905
    extras = [legend_extra_inches(len(ov) + 1 if ov else 0, ncol=2) for *_, ov in panels]

    if not any(extras):
        height = n * axes_h + head + foot + (n - 1) * base_gap
        fig, axes = plt.subplots(n, 1, figsize=(7.2, height), facecolor=BG, squeeze=False)
        for ax, (title, color, icons, s5, sw, ov) in zip(axes[:, 0], panels):
            _draw_group(ax, title, color, icons, s5, sw, now, tz, lookback_h, days,
                        shared_xlim=shared_xlim, overlay_curves=ov)
        fig.subplots_adjust(left=left, right=right_edge, top=1 - head / height, bottom=foot / height,
                            hspace=base_gap / axes_h)
    else:
        # 逐面板精确排布纵坐标，避免多行成员图例与下一面板标题或画布底边冲突
        gaps = [base_gap + extras[i] for i in range(n - 1)]
        bottom_margin = foot + extras[-1]
        height = head + n * axes_h + sum(gaps) + bottom_margin
        fig = plt.figure(figsize=(7.2, height), facecolor=BG)
        y_top = height - head
        for idx, (title, color, icons, s5, sw, ov) in enumerate(panels):
            y_bot = y_top - axes_h
            ax = fig.add_axes([left, y_bot / height, right_edge - left, axes_h / height])
            _draw_group(ax, title, color, icons, s5, sw, now, tz, lookback_h, days,
                        shared_xlim=shared_xlim, overlay_curves=ov)
            if idx < n - 1:
                y_top = y_bot - gaps[idx]

    fig.savefig(out_path, dpi=150, facecolor=BG)
    plt.close(fig)
    return out_path
