"""额度报告共用的文字格式。"""
from datetime import datetime

from .pace import Analysis, fmt_dur as _fmt_dur, weekday_label as _wd


def fresh_series(stored, now: float, max_age=6 * 3600):
    """文字和图卡使用相同的过期判断，保留有效窗口内的历史点。"""
    return {key: series for key, series in stored.items()
            if series and now - series[-1].ts <= max_age
            and (not series[-1].resets_at or series[-1].resets_at > now)}


def format_quota_lines(analyses: list[Analysis], now: float, tz, *, strip_prefix: bool = False) -> list[str]:
    lines = []
    for a in analyses:
        c = a.cur
        label = c.label.split(" · ", 1)[-1] if strip_prefix else c.label
        parts = [f"{label}：剩 {100 - c.used_pct:.0f}%"]
        if a.idle:
            parts.append("⏸未开始（首次使用后开始计时）")
            lines.append(" | ".join(parts))
            continue
        if a.ideal is not None:
            diff = c.used_pct - a.ideal
            flag = "🔴" if diff > 10 else "🟡" if diff > 0 else "🟢"
            parts.append(f"{flag}理论 {a.ideal:.0f}% / 实际 {c.used_pct:.0f}%")
        if a.early_reset:
            parts.append("⚡提前重置")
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
    return lines


def weekly_subtitle(a5: Analysis | None, aw: Analysis | None, now: float) -> list[str]:
    """标题下面那两行灰字：每周一行、5小时一行。"""
    lines = []
    if aw:
        c = aw.cur
        s = f"每周  剩余 {100 - c.used_pct:.0f}%"
        if aw.idle:
            s += "  ·  未开始"
        elif c.resets_at:
            s += f"  ·  {_fmt_dur(c.resets_at - now)}后重置"
        lines.append(s)
    if a5:
        c = a5.cur
        s = f"5小时  剩余 {100 - c.used_pct:.0f}%"
        if a5.idle:
            s += "  ·  未开始"
        elif c.resets_at:
            s += f"  ·  {_fmt_dur(c.resets_at - now)}后重置"
        lines.append(s)
    return lines
