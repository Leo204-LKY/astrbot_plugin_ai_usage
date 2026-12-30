from __future__ import annotations

from datetime import datetime
from pathlib import Path

from .agy_collectors import Sample
from .codex_collectors import WINDOWS, CodexAccount, CodexSnapshot
from .codex_reset_collectors import Reset
from .pace import BG, CJK_FONTS, PanelSpec, analyze, draw_panel, fmt_dur

Series = dict[tuple[str, str], list[Sample]]


def _series(account: CodexAccount, window: str, stored: Series) -> list[Sample]:
    sample = account.sample(window)
    if sample is None:
        return []
    # 本地日志没有可核对的账户身份，周图仅展示最新采样。
    history = [] if window == "weekly" and account.key == "local-session" else stored.get(
        (sample.provider, sample.window), []
    )
    return [s for s in history if s.ts < sample.ts] + [sample]


def _account_message(account, tz):
    if account.key == "local-session":
        return account.message + f"（采样于 {datetime.fromtimestamp(account.observed_at, tz):%m-%d %H:%M}）"
    return account.message


def _percent(value: float | None) -> str:
    return '—' if value is None else f'{value:g}%'


def _remaining(raw: dict) -> str:
    used = raw.get('used_percent')
    return _percent(None if used is None else round(100 - used, 2))


def _reset(reset_at: float | None, now: float) -> str:
    if reset_at is None:
        return '—'
    return fmt_dur(reset_at - now) if reset_at > now else '已到点'


def _visible(events, series, window, plan, now):
    if not series:
        return []
    cycle = WINDOWS[window][1]
    status = analyze(series, now)
    end = status.cur.resets_at if not status.idle and status.cur.resets_at else now
    return [event for event in events if event.window in ("", window)
            and (not event.plan or event.plan.lower() == plan.lower())
            and end - cycle <= event.announced <= min(now, end)]


def summary_text(snapshot: CodexSnapshot, stored: Series, now: float, tz, lookback_h: float = 24,
                 compact: bool = False, resets: list[Reset] | None = None) -> str:
    notes = []
    if resets:
        visible = [event for account in snapshot.accounts for window in WINDOWS
                   for event in _visible(resets, _series(account, window, stored), window, account.plan, now)]
        if visible:
            notes.append(max(visible, key=lambda event: event.announced).describe(tz))
    if compact:
        lines = [f'📊 Codex · {datetime.fromtimestamp(now, tz):%m-%d %H:%M}']
        for index, account in enumerate(snapshot.accounts, 1):
            prefix = f'账号 {index} · ' if len(snapshot.accounts) > 1 else ''
            windows = account.windows
            lines.append(f'{prefix}套餐 {account.plan} | 5h剩 {_remaining(windows.get("5h", {}))}'
                         f' | 周剩 {_remaining(windows.get("weekly", {}))}')
            if account.message:
                lines.append(_account_message(account, tz))
        if not snapshot.accounts:
            lines.append('未找到 Codex 账号')
        for name, raw in sorted(snapshot.images.items()):
            seconds = raw.get('seconds')
            period = f' · {fmt_dur(seconds)}' if seconds else ''
            if raw.get("reset_at") and raw["reset_at"] <= now:
                lines.append(f'生图 {name}{period}：快照已过期，当前余额未知')
                continue
            lines.append(f'生图 {name}{period}：剩 {_remaining(raw)} | 重置 {_reset(raw.get("reset_at"), now)}')
        return '\n'.join(lines + notes)

    lines = [f'📊 Codex 额度 · {datetime.fromtimestamp(now, tz):%m-%d %H:%M}']
    for index, account in enumerate(snapshot.accounts, 1):
        if len(snapshot.accounts) > 1:
            lines.append(f'【账号 {index} · {account.plan}】')
        if account.message:
            lines.append(_account_message(account, tz))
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
    for name, raw in sorted(snapshot.images.items()):
        seconds = raw.get('seconds')
        period = f' · {fmt_dur(seconds)}' if seconds else ''
        if raw.get("reset_at") and raw["reset_at"] <= now:
            lines.append(f'生图窗口：{name}{period} | 快照已过期，当前余额未知')
            continue
        lines.append(f'生图窗口（最近快照）：{name}{period} | 剩余 {_remaining(raw)}'
                     f' | 重置 {_reset(raw.get("reset_at"), now)}')
    return '\n'.join(lines + notes)


def _subtitle_line(label: str, status, now: float, tail: str = '') -> str:
    c = status.cur
    s = f'{label}  剩余 {_percent(round(100 - c.used_pct, 2))}'
    if status.idle:
        s += '  ·  未开始'
    elif c.resets_at:
        s += f'  ·  {fmt_dur(c.resets_at - now)}后重置' if c.resets_at > now else '  ·  已到点'
    if tail:
        s += f'  ·  {tail}'
    return s


def render_chart(snapshot: CodexSnapshot, stored: Series, now: float, tz, out_path: str | Path,
                 lookback_h: float = 24, resets: list[Reset] | None = None,
                 show_5h: bool = False) -> str | None:
    candidates = [(_series(account, 'weekly', stored), _series(account, '5h', stored), index, account.plan)
                  for index, account in enumerate(snapshot.accounts, 1)]
    if not candidates:
        return None
    weekly_series, h5_series, index, plan = max(
        candidates, key=lambda row: (bool(row[0]), bool(row[1]))
    )
    if not weekly_series and (not show_5h or not h5_series):
        return None

    import matplotlib as mpl
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    account_label = f'账号 {index} · ' if len(snapshot.accounts) > 1 else ''
    panels = []
    if weekly_series:
        panels.append(("weekly", weekly_series, 7200))
    if h5_series and show_5h:
        panels.append(("5h", h5_series, 600))

    axes_h, head, foot = 3.0, 1.25, 0.52
    height = (axes_h + head + foot) * len(panels)
    with mpl.rc_context({'font.sans-serif': CJK_FONTS, 'axes.unicode_minus': False}):
        fig = Figure(figsize=(7.2, height), facecolor=BG)
        FigureCanvasAgg(fig)
        axes = fig.subplots(len(panels), 1, squeeze=False)
        for (ax,), (window, series, bins) in zip(axes, panels):
            label, cycle = WINDOWS[window]
            status = analyze(series, now, lookback_h)
            subtitle = [_subtitle_line(label, status, now, tail=f'{account_label}套餐 {plan}')]
            if not show_5h and h5_series:
                subtitle.append(_subtitle_line('5小时', analyze(h5_series, now, lookback_h), now))
            announcements = [event.announced for event in resets or []
                             if event.announced <= now and event.window in ("", window)
                             and (not event.plan or event.plan.lower() == plan.lower())]
            spec = PanelSpec(title=f'Codex · {label}额度', subtitle=subtitle, color='#6366F1',
                             cycle_sec=cycle, bin_sec=bins, span_days=cycle / 86400,
                             icon_paths=('openai.png',))
            if window == "5h" and (status.idle or not status.cur.resets_at):
                spec.right = now
            draw_panel(ax, series, spec, now, tz, lookback_h,
                       reset_announcements=announcements)
        fig.subplots_adjust(left=0.095, right=0.905, top=1 - head / height, bottom=foot / height,
                            hspace=(head + foot) / axes_h)
        fig.savefig(out_path, dpi=150, facecolor=BG)
    return str(out_path)
