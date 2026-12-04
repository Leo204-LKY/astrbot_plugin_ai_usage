from __future__ import annotations

from datetime import datetime
from pathlib import Path

from .agy_collectors import Sample
from .codex_collectors import WINDOWS, CodexAccount, CodexSnapshot
from .pace import BG, CJK_FONTS, PanelSpec, analyze, draw_panel, fmt_dur

Series = dict[tuple[str, str], list[Sample]]


def _series(account: CodexAccount, window: str, stored: Series) -> list[Sample]:
    sample = account.sample(window)
    if sample is None:
        return []
    history = stored.get((sample.provider, sample.window), [])
    return [s for s in history if s.ts < sample.ts] + [sample]


def _percent(value: float | None) -> str:
    return '—' if value is None else f'{value:g}%'


def _remaining(raw: dict) -> str:
    used = raw.get('used_percent')
    return _percent(None if used is None else round(100 - used, 2))


def _reset(reset_at: float | None, now: float) -> str:
    if reset_at is None:
        return '—'
    return fmt_dur(reset_at - now) if reset_at > now else '已到点'


def summary_text(snapshot: CodexSnapshot, stored: Series, now: float, tz, lookback_h: float = 3) -> str:
    lines = [f'📊 Codex 额度 · {datetime.fromtimestamp(now, tz):%m-%d %H:%M}']
    for index, account in enumerate(snapshot.accounts, 1):
        if len(snapshot.accounts) > 1:
            lines.append(f'【账号 {index} · {account.plan}】')
        if account.message:
            lines.append(account.message)
        for window, (label, _) in WINDOWS.items():
            raw = account.windows.get(window, {})
            series = _series(account, window, stored)
            status = analyze(series, now, lookback_h) if series else None
            ideal = _percent(round(status.ideal, 1)) if status and status.ideal is not None else '—'
            eta = '—'
            if status:
                if status.cur.used_pct >= 100:
                    eta = '已耗尽'
                elif status.eta:
                    eta = f'{datetime.fromtimestamp(status.eta, tz):%m-%d %H:%M}'
                elif status.rate is not None and (status.cur.resets_at or 0) > now:
                    eta = '重置前未耗尽'
            lines.append(f'{label}：剩余 {_remaining(raw)} | 理论 {ideal} / 实际 {_percent(raw.get("used_percent"))}'
                         f' | 重置 {_reset(raw.get("reset_at"), now)} | 耗尽 ETA {eta}')
    if not snapshot.accounts:
        lines.append('未找到 Codex 账号')

    lines.append('\n【余额统计】')
    for index, account in enumerate(snapshot.accounts, 1):
        prefix = f'账号 {index} · ' if len(snapshot.accounts) > 1 else ''
        windows = account.windows
        lines.append(f'{prefix}套餐 {account.plan} | 5h 剩余 {_remaining(windows.get("5h", {}))}'
                     f' | 每周剩余 {_remaining(windows.get("weekly", {}))}')
    if not snapshot.images:
        lines.append('生图窗口（最近快照）：暂无记录')
    for name, raw in sorted(snapshot.images.items()):
        seconds = raw.get('seconds')
        period = f' · {fmt_dur(seconds)}' if seconds else ''
        lines.append(f'生图窗口（最近快照）：{name}{period} | 剩余 {_remaining(raw)}'
                     f' | 重置 {_reset(raw.get("reset_at"), now)}')
    return '\n'.join(lines)


def render_chart(snapshot: CodexSnapshot, stored: Series, now: float, tz, out_path: str | Path,
                 lookback_h: float = 3) -> str | None:
    candidates = [([_series(account, window, stored) for window in WINDOWS], index, account.plan)
                  for index, account in enumerate(snapshot.accounts, 1)]
    if not candidates:
        return None
    panels, index, plan = max(candidates, key=lambda row: sum(bool(s) for s in row[0]))
    if not any(panels):
        return None

    import matplotlib as mpl
    import matplotlib.dates as mdates
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.ticker import NullLocator

    axes_h, head, foot, gap = 3.0, 1.25, 0.4, 1.65  # 与 0.1.0 图表排版一致
    height = 2 * axes_h + head + foot + gap
    with mpl.rc_context({'font.sans-serif': CJK_FONTS, 'axes.unicode_minus': False}):
        fig = Figure(figsize=(7.2, height), facecolor=BG)
        FigureCanvasAgg(fig)
        axes = fig.subplots(2, 1)
        for ax, series, (window, (label, cycle)), color in zip(
                axes, panels, WINDOWS.items(), ('#4f8cff', '#d97757')):
            status = analyze(series, now, lookback_h) if series else None
            remaining = _percent(round(100 - status.cur.used_pct, 2)) if status else '—'
            account_label = f'账号 {index} · ' if len(snapshot.accounts) > 1 else ''
            subtitle = [f'{account_label}套餐 {plan}   ·   剩余 {remaining}']
            if status:
                subtitle.append(f'重置 {_reset(status.cur.resets_at, now)}   ·   已用 {_percent(status.cur.used_pct)}')
            projected = [stamp for stamp in (status.eta, status.cur.resets_at)
                         if stamp and stamp > now] if status and not status.idle else []
            right = min(projected, default=now + cycle / 6)
            if status:
                right = max(now, min(right, status.cur.ts + cycle * 0.96))
            spec = PanelSpec(title=f'Codex · {label}额度', subtitle=subtitle, color=color,
                             cycle_sec=cycle, bin_sec=1800 if window == '5h' else 7200,
                             span_days=cycle / 86400, right=right)
            draw_panel(ax, series, spec, now, tz, lookback_h)
            if window == '5h':
                ax.xaxis.set_major_locator(mdates.HourLocator(tz=tz))
                ax.xaxis.set_major_formatter(mdates.DateFormatter('%H:%M', tz=tz))
                ax.xaxis.set_minor_locator(NullLocator())
        fig.subplots_adjust(left=0.085, right=0.915, top=1 - head / height, bottom=foot / height,
                            hspace=gap / axes_h)
        fig.savefig(out_path, dpi=150, facecolor=BG)
    return str(out_path)
