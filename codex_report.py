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
    # 本地日志没有可核对的账户身份，周图仅展示最新采样。
    history = [] if window == "weekly" and account.key == "local-session" else stored.get(
        (sample.provider, sample.window), []
    )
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


def summary_text(snapshot: CodexSnapshot, stored: Series, now: float, tz, lookback_h: float = 24,
                 compact: bool = False) -> str:
    if compact:
        lines = [f'📊 Codex · {datetime.fromtimestamp(now, tz):%m-%d %H:%M}']
        for index, account in enumerate(snapshot.accounts, 1):
            prefix = f'账号 {index} · ' if len(snapshot.accounts) > 1 else ''
            windows = account.windows
            lines.append(f'{prefix}套餐 {account.plan} | 5h剩 {_remaining(windows.get("5h", {}))}'
                         f' | 周剩 {_remaining(windows.get("weekly", {}))}')
            if account.message:
                lines.append(account.message)
        if not snapshot.accounts:
            lines.append('未找到 Codex 账号')
        for name, raw in sorted(snapshot.images.items()):
            seconds = raw.get('seconds')
            period = f' · {fmt_dur(seconds)}' if seconds else ''
            lines.append(f'生图 {name}{period}：剩 {_remaining(raw)} | 重置 {_reset(raw.get("reset_at"), now)}')
        return '\n'.join(lines)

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
                 lookback_h: float = 24) -> str | None:
    candidates = [(_series(account, 'weekly', stored), _series(account, '5h', stored), index, account.plan)
                  for index, account in enumerate(snapshot.accounts, 1)]
    if not candidates:
        return None
    weekly_series, h5_series, index, plan = max(
        candidates, key=lambda row: (bool(row[0]), bool(row[1]))
    )
    if not weekly_series:
        return None

    import matplotlib as mpl
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    _, cycle = WINDOWS['weekly']
    weekly_status = analyze(weekly_series, now, lookback_h)
    h5_status = analyze(h5_series, now, lookback_h) if h5_series else None
    account_label = f'账号 {index} · ' if len(snapshot.accounts) > 1 else ''
    subtitle = [_subtitle_line('每周', weekly_status, now, tail=f'{account_label}套餐 {plan}')]
    if h5_status:
        subtitle.append(_subtitle_line('5小时', h5_status, now))

    axes_h, head, foot = 3.0, 1.25, 0.52  # 单面板（每周额度），与 /agy 排版一致
    height = axes_h + head + foot
    with mpl.rc_context({'font.sans-serif': CJK_FONTS, 'axes.unicode_minus': False}):
        fig = Figure(figsize=(7.2, height), facecolor=BG)
        FigureCanvasAgg(fig)
        ax = fig.subplots(1, 1)
        spec = PanelSpec(title='Codex · 每周额度', subtitle=subtitle, color='#d97757',
                         cycle_sec=cycle, bin_sec=7200,
                         span_days=cycle / 86400, icon_paths=('openai.png',))
        draw_panel(ax, weekly_series, spec, now, tz, lookback_h)
        fig.subplots_adjust(left=0.095, right=0.905, top=1 - head / height, bottom=foot / height)
        fig.savefig(out_path, dpi=150, facecolor=BG)
    return str(out_path)
