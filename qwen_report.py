"""把采集结果渲染成 QQ 里好读的纯文本卡片。

规则（来自本机 skill「qianwen-usage」的展示要求）：
- nextCycleFlushTime 只有 autoRenew 为 true 时才算「额度重置」；
  autoRenew 为 false 时那个日期是「到期」，不能对用户说成重置。
- autoRenew 未知（null）时也不许承诺重置日期。
- 「剩 N 天」必须跟它修饰的那个日期同口径：重置日期后面 = 距重置还有几天（本周期剩几天），
  到期日期后面才是订阅周期的 remainingDays，两者不能混用。
"""
from __future__ import annotations

import math
import time
from datetime import datetime, timezone

from . import qwen_estimate as est_mod
from .agy_collectors import parse_time
from . import pace as pace_mod


def _tz(name: str):
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(str(name or "Asia/Shanghai"))
    except Exception:
        return timezone.utc


def _fmt_ts(ts: float, tz) -> str:
    return datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d %H:%M")


def _fmt_iso(s, tz) -> str:
    """把 CLI 给的 ISO 时间（2026-12-11T00:00:00.000+08:00）压成 2026-12-11 00:00。"""
    stamp = parse_time(s, absolute_only=True)
    if stamp is not None:
        try:
            return _fmt_ts(stamp, tz)
        except (ValueError, OverflowError, OSError):
            return "时间未知"
    s = str(s or "").strip()
    if not s:
        return ""
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return s[:16].replace("T", " ")


def _fmt_num(v, unit: str = "") -> str:
    if v is None:
        return "—"
    if abs(v - round(v)) < 1e-9:
        s = f"{int(round(v)):,}"
    else:
        s = f"{v:,.2f}"
    return f"{s} {unit}".strip() if unit else s


def _fmt_credits(v) -> str:
    """Credits 这种大数按整数显示，别拖一串小数。"""
    if v is None:
        return "—"
    if abs(v) >= 100:
        return f"{int(round(v)):,}"
    return f"{v:,.2f}"


def _fmt_tokens(v) -> str:
    if v is None:
        return "—"
    if v >= 1_000_000:
        return f"{v / 1_000_000:.2f}M tok"
    if v >= 1000:
        return f"{v / 1000:.0f}K tok"
    return f"{int(v)} tok"


def _fmt_big(n) -> str:
    """大数用 亿 / 万 显示，聊天里好读。"""
    if n is None:
        return "—"
    if n >= 1e8:
        return f"{n / 1e8:.2f} 亿"
    if n >= 1e4:
        return f"{n / 1e4:.1f} 万"
    return f"{int(n)}"


def _fmt_tokens_exact(n) -> str:
    """预估 token 给完整整数（带千分位），亿/万 只作括号里的辅助缩写。

    例：205123456 -> "205,123,456 tok（约 2.05 亿）"
    """
    if n is None:
        return "—"
    v = int(round(float(n)))
    full = f"{v:,}"
    if v >= 1e8:
        return f"{full} tok（约 {v / 1e8:.2f} 亿）"
    if v >= 1e4:
        return f"{full} tok（约 {v / 1e4:.1f} 万）"
    return f"{full} tok"


def _settings(settings: dict | None) -> dict:
    s = settings or {}
    hit = s.get("estimate_cache_hit")
    return {
        "cache_hit": float(0.93 if hit in (None, "") else hit),
        "output_ratio": float(s.get("estimate_output_ratio", 0.008) or 0.0),
        "model": str(s.get("estimate_model", "qwen4-max") or "qwen4-max"),
    }


# 进度条一律画「剩余量」：绿条越长 = 剩得越多（比画已用更符合直觉）
# 颜色按剩余健康度分档：剩余 > 30% 绿（充足）、10%~30% 黄（偏少）、< 10% 红（告急）
REM_GREEN_MIN = 30.0   # ≥ 这个值算充足
REM_YELLOW_MIN = 10.0  # ≥ 这个值算偏少，再低就告急
BAR_WIDTH = 16


def _remaining_pct(plan: dict):
    """额度剩余百分比。采集层直接给了就用，否则按总额/剩余算，再不行用 100-已用 反推。"""
    if not isinstance(plan, dict):
        return None
    rem = plan.get("remaining_pct")
    if rem is None:
        total, remaining = plan.get("total"), plan.get("remaining")
        if total and remaining is not None and total > 0:
            rem = remaining / total * 100
    if rem is None and plan.get("used_pct") is not None:
        rem = 100 - float(plan.get("used_pct"))
    if rem is None:
        return None
    return max(0.0, min(100.0, float(rem)))


def _used_pct(plan: dict):
    """额度已用百分比，只在标签里当陪衬显示；拿不到就由剩余量反推。"""
    if not isinstance(plan, dict):
        return None
    used = plan.get("used_pct")
    if used is None:
        rem = _remaining_pct(plan)
        if rem is not None:
            used = 100 - rem
    if used is None:
        return None
    return max(0.0, min(100.0, float(used)))


def _remaining_word(rem) -> str:
    """文本版没有颜色，补一句健康度，别让人自己算。剩余充足时就不啰嗦。"""
    if rem is None:
        return ""
    if rem < REM_YELLOW_MIN:
        return " · 告急"
    if rem < REM_GREEN_MIN:
        return " · 偏少"
    return ""


def _bar(remaining_pct) -> str:
    """文本进度条：填充 = 剩余量（不是已用）。"""
    if remaining_pct is None:
        return ""
    rem = max(0.0, min(100.0, float(remaining_pct)))
    filled = int(round(BAR_WIDTH * rem / 100))
    return "█" * filled + "░" * (BAR_WIDTH - filled)


def _days_left(raw, tz, now: float | None = None) -> int | None:
    """按传入的那个时间点算「还剩几天」（向上取整，不足一天算 1 天）。

    「剩 N 天」必须跟着它修饰的那个日期走：
    - 月度重置前面要的是本周期还剩几天（resetTime - 现在），
    - 订阅到期前面才是订阅周期剩余天数（periodRemainingDays）。
    不能拿订阅周期的 remainingDays 去修饰月度重置日期（那会差出好几倍）。
    """
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz or timezone.utc)
    now = now if now is not None else time.time()
    sec = dt.timestamp() - now
    if sec <= 0:
        return 0
    return max(1, int(math.ceil(sec / 86400.0)))


def _status_label(plan: dict) -> str:
    status = str(plan.get("status") or "")
    return {"active": "生效中", "expired": "已到期", "not_subscribed": "未订阅",
            "inactive": "未生效", "suspended": "已暂停"}.get(status.lower(), status)


def _limit_hint(plan: dict, tz=None, now: float | None = None) -> str:
    """周期结束/重置/到期的措辞，严格按 autoRenew 的三种状态分情况。

    autoRenew=true 时那个日期是「额度月度重置」，所以括号里的剩余天数按重置时间算；
    autoRenew=false/未知时那个日期是订阅周期终点，剩余天数沿用订阅周期的口径。
    """
    period = plan.get("period") or {}
    end_raw = period.get("end") or ""
    end = _fmt_iso(end_raw, tz) if tz else end_raw
    auto = plan.get("auto_renew")
    sub_days = period.get("remaining_days")
    if sub_days is None:
        sub_days = _days_left(end_raw, tz, now)  # 订阅周期没给天数就按周期终点自己算
    sub_tail = f"（剩 {sub_days} 天）" if sub_days is not None else ""
    reset_ts = parse_time(plan.get("reset_date"), absolute_only=True)
    end_ts = parse_time(end_raw, absolute_only=True)
    if auto is not True and end_raw and (plan.get("reset_date") == end_raw or
                                       (end_ts and reset_ts and reset_ts >= end_ts)):
        return f"订阅到期：{end}{sub_tail}" if auto is False else f"周期结束：{end}{sub_tail}（续费状态未知）"
    if plan.get("edition") == "individual" and plan.get("reset_date"):
        reset = plan["reset_date"]
        date = _fmt_iso(reset, tz) if tz else reset
        days = _days_left(reset, tz, now)
        extra = f"（剩 {days} 天）" if days is not None else ""
        if auto is False and end:
            extra += f" · 订阅到期 {end}（自动续费已关）"
        return f"月度重置：{date}{extra}"
    if auto is True and plan.get("edition") == "individual":
        return f"订阅到期：{end}{sub_tail}" if end else ""
    if auto is True:
        raw = ""
        for g in plan.get("groups") or []:
            if g.get("flush"):
                raw = g["flush"]
                break
        raw = raw or plan.get("reset_date")
        if not raw:
            return f"周期结束：{end}{sub_tail}" if end else ""
        flush = _fmt_iso(raw, tz) if tz else raw
        days = _days_left(raw, tz, now)
        tail = f"（剩 {days} 天）" if days is not None else ""
        return f"重置：{flush}{tail}" if flush else ""
    if auto is False:
        return f"到期：{end}{sub_tail}（自动续费已关，到期后套餐失效）" if end else "自动续费已关"
    return f"周期结束：{end}{sub_tail}（续费状态未知）" if end else ""


def _pace_line(series: list | None, now: float) -> str:
    """一行「理论 vs 实际」的进度对照（曲线版的文字兜底）。没采样就返回空串。"""
    if not series:
        return ""
    a = pace_mod.analyze(series, now)
    if a.idle or a.ideal is None:
        return ""
    diff = a.cur.used_pct - a.ideal
    flag = "🔴" if diff > 10 else "🟡" if diff > 0 else "🟢"
    return f"{flag}理论 {a.ideal:.0f}% / 实际 {a.cur.used_pct:.0f}%"


def render(
    result: dict,
    now: float | None = None,
    tz_name: str = "Asia/Shanghai",
    settings: dict | None = None,
    series: list | None = None,
    compact: bool = False,
) -> str:
    now = now or time.time()
    tz = _tz(tz_name)
    cfg = _settings(settings)
    lines: list[str] = []

    if result.get("missing_cli"):
        return _render_missing_cli(result)

    plan = result.get("plan") or {}
    errors = result.get("errors") or []
    notes = result.get("notes") or []

    if compact:
        lines.append(f"📊 千问 Token Plan · {datetime.fromtimestamp(now, tz):%m-%d %H:%M}")
        if not plan:
            lines.append("额度：没查到数据")
        else:
            rem = _remaining_pct(plan)
            unit = plan.get("unit") or "Credits"
            rem_val = plan.get("remaining")
            if rem is not None and rem_val is not None:
                lines.append(f"剩余 {rem:.0f}%（剩余 {_fmt_credits(rem_val)} {unit}）")
            elif rem is not None:
                lines.append(f"剩余 {rem:.0f}%")
            elif rem_val is not None:
                lines.append(f"剩余 {_fmt_credits(rem_val)} {unit}")
            else:
                lines.append(f"状态：{_status_label(plan) or '额度未知'}")
        if errors:
            lines.append(f"⚠️ {'；'.join(errors)}")
        return "\n".join(lines)

    lines.append(f"Qwen Token Plan · {_fmt_ts(now, tz)}")
    lines.append("")

    if not plan:
        lines.append("额度：没查到数据")
    else:
        name = plan.get("plan_name") or plan.get("product") or "Token Plan"
        status = _status_label(plan)
        if plan.get("subscribed") is False:
            lines.append(f"套餐：{name}")
            lines.append("状态：当前账号没有订阅 Token Plan")
        elif plan.get("total") is None and plan.get("remaining") is None and _remaining_pct(plan) is None:
            lines.append(f"套餐：{name}")
            lines.append(f"状态：{status or '未知'}（暂未获取到额度）")
            hint = _limit_hint(plan, tz, now)
            if hint:
                lines.append(hint)
        else:
            lines.append(f"套餐：{name}")
            if status:
                lines.append(f"状态：{status}")
            unit = plan.get("unit") or "Credits"
            if plan.get("remaining") is not None or plan.get("total") is not None:
                lines.append(
                    f"额度：{_fmt_credits(plan.get('remaining'))} / {_fmt_credits(plan.get('total'))} {unit}"
                )
            rem = _remaining_pct(plan)
            used = _used_pct(plan)
            if rem is not None:
                tip = f"剩余 {rem:.0f}%"
                if used is not None:
                    tip += f"（已用 {used:.0f}%）"
                lines.append(f"      {_bar(rem)} {tip}{_remaining_word(rem)}")
            hint = _limit_hint(plan, tz, now)
            if hint:
                lines.append(hint)
            paced = _pace_line(series, now)
            if paced:
                lines.append(f"      {paced}")
            if plan.get("addon") is not None:
                lines.append(f"加成包：{_fmt_num(plan.get('addon'))} {unit}")
            seats = plan.get("seats") or 0
            groups = plan.get("groups") or []
            if seats > 1 or len(groups) > 1:
                lines.append(f"席位：{seats} 席")
            for g in groups:
                spec = g.get("spec") or "seat"
                rem_g = _remaining_pct(g)
                tail = f"（剩余 {rem_g:.0f}%）" if rem_g is not None else ""
                lines.append(
                    f"  · {spec} × {g.get('seats') or 0}："
                    f"{_fmt_num(g.get('remaining'))} / {_fmt_num(g.get('total'))} {unit}{tail}"
                )

    # —— 预估可用 token（1 Credit = ¥0.01 刊例价，按 qwen4-max 日间标准价折算）——
    est = est_mod.estimate(
        result,
        cache_hit=cfg["cache_hit"],
        output_ratio=cfg["output_ratio"],
    )
    if est:
        lines.append("")
        if est.get("missing"):
            lines.append(f"预估 token（{cfg['model']}）：")
            lines.append("  · 拿不到该模型刊例价，估不出来（CLI 的 models info 没给价格）")
        else:
            lines.append(f"预估 token（{est.get('model') or cfg['model']} · 日间标准价）")
            lines.append(
                f"  · 剩余 {_fmt_credits(est['credits'])} Credits ≈ ¥{_fmt_num(est['money'])} 刊例价"
            )
            lines.append(f"  · 混合约 {_fmt_tokens_exact(est['tokens'])}")

    if errors:
        lines.append("")
        lines.append("没取到的部分：")
        for e in errors:
            lines.append(f"  · {e}")
        joined = " ".join(errors)
        if not plan:
            lines.append("")
            if "未登录" in joined or "auth login" in joined:
                lines += [
                    "CLI 还在，只是没登录：",
                    "1. 在跑 AstrBot 的这台机器上执行 qianwen auth login",
                    "2. 浏览器里完成授权后，回 QQ 发 /qwen 刷新",
                ]
            elif "超时" in joined:
                lines += ["CLI 跑超时了，网络慢就发 /qwen 刷新 再试一次，或者把 cli_timeout 调大。"]
            else:
                lines += ["先发 /qwen 刷新 重试一次；还不行就看上面的报错。"]

    if notes:
        lines.append("")
        lines.append("CLI 提示：")
        for n in notes[:5]:
            lines.append(f"  · {n}")

    lines.append("")
    lines.append(f"数据源：qianwen CLI · 查询于 {_fmt_ts(result.get('fetched_at') or now, tz)}")
    return "\n".join(lines)


def _render_missing_cli(result: dict) -> str:
    """没装 CLI 时给可操作的说明，绝不编造额度。"""
    configured = result.get("configured") or ""
    node_ok = bool(result.get("node_present"))
    lines = ["没查到 Qwen Token Plan 额度", "", "这台机器上没有可用的 qianwen CLI，所以查不了。"]
    if configured:
        lines.append("未找到配置的命令，请检查 qianwen_command。")
    if node_ok:
        lines += [
            "这台机器已经有 Node，只差 CLI 和登录：",
            "1. 装 CLI：npm install -g @qianwenai/qianwen-cli",
            "2. 登录一次：qianwen auth login（浏览器里完成授权，凭据由 CLI 自己保管）",
        ]
    else:
        lines += [
            "连 Node 都没装，需要两步：",
            "1. 装 Node.js 18 以上，然后装 CLI：npm install -g @qianwenai/qianwen-cli",
            "2. 登录一次：qianwen auth login（浏览器里完成授权，凭据由 CLI 自己保管）",
        ]
    lines.append("弄好之后直接发 /qwen 就能出额度，插件不用改。")
    return "\n".join(lines)


# ---------------------------------------------------------------- 图卡（matplotlib）

BG, PANEL, FG, MUTED = "#1c1c1e", "#2a2a2d", "#ececec", "#9a9aa0"
GREEN, YELLOW, RED, BLUE = "#30d158", "#ffd60a", "#ff453a", "#4f8cff"
QWEN_PURPLE = "#615ced"   # 千问主题色：预测曲线的折线 / 右轴 / 柱子都用它
# Windows 上 msyh.ttc = 微软雅黑；后面几个是别的系统兜底，避免中文变豆腐块
CJK_FONTS = [
    "Microsoft YaHei",
    "SimHei",
    "PingFang SC",
    "Hiragino Sans GB",
    "Noto Sans CJK SC",
    "Source Han Sans SC",
    "WenQuanYi Micro Hei",
    "DejaVu Sans",
]
CARD_W = 7.2          # 英寸，150 dpi 出 1080px 宽，手机竖屏正好
PAD_X = 0.62          # 左右留白


def _remaining_color(rem) -> str:
    """按剩余量健康度上色：充足绿 / 偏少黄 / 告急红。"""
    if rem is None:
        return BLUE
    if rem < REM_YELLOW_MIN:
        return RED
    if rem < REM_GREEN_MIN:
        return YELLOW
    return GREEN


def _card_blocks(result: dict, now: float, tz, cfg: dict | None = None) -> list[tuple]:
    """把结果拆成图卡上的行块，顺序即绘制顺序。"""
    cfg = cfg or _settings(None)
    plan = result.get("plan") or {}
    blocks: list[tuple] = []

    name = plan.get("plan_name") or plan.get("product") or "Qwen Token Plan"
    blocks.append(("title", "Qwen Token Plan"))
    blocks.append(("sub", f"{_fmt_ts(now, tz)} · {name}"))

    unit = plan.get("unit") or "Credits"
    rem = _remaining_pct(plan)
    used = _used_pct(plan)
    credit_text = f"{_fmt_credits(plan.get('remaining'))} / {_fmt_credits(plan.get('total'))} {unit}"
    has_credit = plan.get("total") is not None or plan.get("remaining") is not None
    if has_credit or rem is not None:
        # 大字主标题 = 剩余百分比（「已用」只作小字陪衬）；
        # Credits 绝对值挪到条下右侧小字，位置/字号跟原来互换
        if rem is not None:
            side = f"· 已用 {used:.0f}%" if used is not None else ""
            blocks.append(("big", f"剩余 {rem:.0f}%", side))
        else:
            blocks.append(("big", credit_text))
        blocks.append(("bar", rem, credit_text if has_credit else ""))
    else:
        blocks.append(("big", _status_label(plan) or "额度未知"))

    kv = []
    if plan.get("status"):
        kv.append(("状态", _status_label(plan)))
    hint = _limit_hint(plan, tz, now)
    if hint:
        kv.append(("周期", hint))
    if plan.get("addon") is not None:
        kv.append(("加成包", f"{_fmt_num(plan.get('addon'))} {unit}"))
    if plan.get("seats"):
        kv.append(("席位", f"{plan.get('seats')} 席"))
    for label, value in kv:
        blocks.append(("kv", label, value))

    for g in plan.get("groups") or []:
        label = f"{g.get('spec') or 'seat'} × {g.get('seats') or 0}"
        value = f"{_fmt_num(g.get('remaining'))} / {_fmt_num(g.get('total'))} {unit}"
        blocks.append(("item", label, value, _remaining_pct(g)))

    # —— 预估 token（1 Credit = ¥0.01 刊例价，只按日间标准价一档）——
    est = est_mod.estimate(
        result,
        cache_hit=cfg["cache_hit"],
        output_ratio=cfg["output_ratio"],
    ) if plan else None
    if est and not est.get("missing"):
        blocks.append(("section", f"预估 token · {est.get('model') or cfg['model']}"))
        # 用 item（左标签右数值）而不是 kv，免得长数值压到标签上
        blocks.append(("item", "额度折算", f"¥{_fmt_num(est['money'])} 刊例价", None))
        blocks.append(("item", "日间标准价", f"混合约 {_fmt_tokens_exact(est['tokens'])}", None))

    blocks.append(("footer", f"数据源 qianwen CLI · 查询于 {_fmt_ts(result.get('fetched_at') or now, tz)}"))
    return blocks


BIG_SIZE = 30          # 「剩余 xx%」主标题字号（比原 24 再大一档，额度更醒目）
BIG_SIDE_BASELINE = 0.34  # 主标题同行陪衬小字的基线偏移（跟 BIG_SIZE 配套）

_BLOCK_H = {
    "title": 0.46,
    "sub": 0.30,
    "big": 0.72,
    "bar": 0.52,
    "kv": 0.30,
    "section": 0.48,
    "item": 0.36,
    "footer": 0.34,
}


def _curve_spec(result: dict, series: list, now: float, tz) -> "pace_mod.PanelSpec":
    """拼出千问侧预测曲线的参数：标题 / 两行副标题 / 周期 / 配色。

    画法完全复用 pace.py（和 /agy 同一套）：白实线 = 理论已用（周期内匀速），
    灰点虚线 = 未来理论走势，紫折线 = 实际已用，绿/红填充 = 比理论省 / 超。
    """
    plan = result.get("plan") or {}
    a = pace_mod.analyze(series, now)
    cur = a.cur
    rem = _remaining_pct(plan)
    head = f"本月  剩余 {rem:.0f}%" if rem is not None else "本月"
    if a.idle:
        head += "  ·  未开始"
    lines = [head]
    if cur.resets_at:
        d = datetime.fromtimestamp(cur.resets_at, tz)
        end = parse_time((plan.get("period") or {}).get("end"), absolute_only=True)
        action = "重置"
        if plan.get("auto_renew") is not True and end and cur.resets_at >= end:
            action = "到期" if plan.get("auto_renew") is False else "周期结束"
        lines.append(f"{action}  {d:%m-%d %H:%M}  ·  {pace_mod.fmt_dur(cur.resets_at - now)}后"
                     f"  ·  周期 {cur.window_sec / 86400:.0f} 天")
    return pace_mod.PanelSpec(
        title="Qwen Token Plan · 月度额度",
        subtitle=lines,
        color=QWEN_PURPLE,
        cycle_sec=cur.window_sec,
        bin_sec=6 * 3600,                     # 一个月跨度，柱子按 6 小时一格
        span_days=cur.window_sec / 86400,     # X 轴 = 整个周期
        right=cur.resets_at if cur.resets_at and cur.resets_at > now else None,
        y_floor=1.0,
        icon_paths=("qwen.png",),
    )


CHART_AX = 2.6    # 曲线坐标轴高度（英寸）
CHART_HEAD = 1.0   # 坐标轴上方留给标题 + 副标题的高度（英寸）
CHART_FOOT = 0.5   # 坐标轴下方留给 X 轴刻度的空间
CHART_GAP = 0.3   # 图卡正文和曲线标题之间的空隙


def render_card(
    result: dict,
    now: float,
    tz_name: str = "Asia/Shanghai",
    out_path: str = "",
    settings: dict | None = None,
    series: list | None = None,
) -> str | None:
    """渲染额度图卡，返回图片路径；没有可画的数据时返回 None。

    只在有 Token Plan 数据时出图，失败/无数据一律交给文本版兜底。
    series 给了采样序列就在图卡下面接着画「预测使用曲线」（和 /agy 同款）。
    """
    if not result or not result.get("plan"):
        return None

    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle

    plt.rcParams["font.sans-serif"] = CJK_FONTS
    plt.rcParams["axes.unicode_minus"] = False

    tz = _tz(tz_name)
    blocks = _card_blocks(result, now, tz, _settings(settings))
    top, bottom = 0.30, 0.26
    series = list(series or [])
    spec = None
    if series:
        try:
            spec = _curve_spec(result, series, now, tz)
        except Exception:
            spec = None  # 曲线拼不出来就只发图卡，不影响额度显示
    extra = (CHART_GAP + CHART_HEAD + CHART_AX + CHART_FOOT) if spec else 0.0
    cards_h = top + bottom + sum(_BLOCK_H[b[0]] for b in blocks)
    height = cards_h + extra

    fig = plt.figure(figsize=(CARD_W, height), facecolor=BG)

    x0, x1 = PAD_X, CARD_W - PAD_X
    span = x1 - x0
    y = top  # 从顶部往下累计的英寸数

    def fx(x_in):
        return x_in / CARD_W

    def fy(y_in):
        return 1 - y_in / height

    def text(x_in, y_in, s, *, size=11, color=FG, weight="normal", ha="left", va="top", alpha=1.0):
        return fig.text(fx(x_in), fy(y_in), s, fontsize=size, color=color, fontweight=weight,
                        ha=ha, va=va, alpha=alpha)

    def rect(x_in, y_in, w_in, h_in, color, alpha=1.0):
        fig.patches.append(
            Rectangle((fx(x_in), fy(y_in)), w_in / CARD_W, h_in / height,
                      transform=fig.transFigure, facecolor=color, edgecolor="none",
                      alpha=alpha, zorder=1)
        )

    for b in blocks:
        kind = b[0]
        h = _BLOCK_H[kind]
        if kind == "title":
            title_x_in = x0
            icon_res = pace_mod.load_icon_image("qwen.png", 22.0)
            if icon_res is not None:
                from matplotlib.offsetbox import AnnotationBbox

                img_box, w_pt = icon_res
                ab = AnnotationBbox(
                    img_box,
                    (fx(x0), fy(y + 0.02 + 0.145)),
                    xycoords="figure fraction",
                    box_alignment=(0.0, 0.5),
                    frameon=False,
                    pad=0.0,
                )
                fig.add_artist(ab)
                title_x_in = x0 + (w_pt + 7.0) / 72.0
            text(title_x_in, y + 0.02, b[1], size=20, weight="bold")
        elif kind == "sub":
            text(x0, y + 0.04, b[1], size=10.5, color=MUTED)
        elif kind == "big":
            t = text(x0, y + 0.02, b[1], size=BIG_SIZE, weight="bold")
            side = b[2] if len(b) > 2 else ""
            if side:
                # 陪衬（· 已用 x%）跟在主标题后面，小一档字号，基线对齐
                try:
                    bb = t.get_window_extent(fig.canvas.get_renderer()).transformed(fig.transFigure.inverted())
                    x_side = bb.x1 * CARD_W + 0.16
                except Exception:
                    x_side = x0 + 2.4
                text(x_side, y + 0.02 + BIG_SIDE_BASELINE, side, size=13, color=MUTED, va="baseline")
        elif kind == "bar":
            # 这里的 pct 是「剩余百分比」：fill 越长 = 剩得越多
            pct, label = b[1], b[2]
            bar_h = 0.20
            rect(x0, y + 0.10, span, bar_h, PANEL)
            if pct is not None:
                fill = max(0.0, min(1.0, float(pct) / 100))
                if fill > 0:
                    rect(x0, y + 0.10, max(span * fill, 0.02), bar_h, _remaining_color(pct))
            if label:
                text(x1, y + 0.34, label, size=10.5, color=MUTED, ha="right")
        elif kind == "kv":
            text(x0, y + 0.02, b[1], size=10.5, color=MUTED)
            text(x0 + 0.95, y + 0.02, b[2], size=11, color=FG)
        elif kind == "section":
            rect(x0, y + 0.14, span, 0.012, MUTED, alpha=0.5)
            text(x0, y + 0.19, b[1], size=11.5, weight="bold", color=BLUE)
        elif kind == "item":
            _, label, value, pct = b
            text(x0, y + 0.02, label, size=10.5, color=FG)
            text(x1, y + 0.02, value, size=10.5, color=MUTED, ha="right")
            if pct is not None:
                bar_h = 0.06
                rect(x0, y + 0.27, span, bar_h, PANEL)
                fill = max(0.0, min(1.0, float(pct) / 100))
                if fill > 0:
                    rect(x0, y + 0.27, max(span * fill, 0.015), bar_h, _remaining_color(pct))
        elif kind == "footer":
            text(x0, y + 0.02, b[1], size=9.5, color=MUTED)
        y += h

    if spec:
        # 曲线区贴在图的最下方：下边留 X 轴刻度，上边留标题空间
        ax = fig.add_axes([0.085, CHART_FOOT / height, 0.82, CHART_AX / height])
        try:
            pace_mod.draw_panel(ax, series, spec, now, tz)
        except Exception:
            pass  # 曲线画不出来就留白，别把整张图卡带崩

    if not out_path:
        return None
    fig.savefig(out_path, dpi=150, facecolor=BG)
    plt.close(fig)
    return out_path

