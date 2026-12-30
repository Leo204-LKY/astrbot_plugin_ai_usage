"""Qwen Token Plan 额度采集器（数据源：qianwen CLI）。

为什么走 CLI：按本机 skill「qianwen-usage」，用量/账单/Token Plan 的查询工具就是
qianwen CLI（OAuth 2.0 设备码登录，凭据由 CLI 自己存进系统钥匙串/加密文件）。
本模块只调用 CLI 的**只读**查询子命令，自己不读、不存、不打印任何 token 或密钥：

    qianwen usage summary --period <p> --format json
    qianwen subscription tokenplan status --format json
    qianwen subscription tokenplan list --format json
    qianwen models info <model> --format json

不依赖 AstrBot，可单独跑自检。
"""
from __future__ import annotations

import asyncio
import calendar
import json
import math
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone

from .agy_collectors import Sample, parse_time

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# 万一 CLI 把凭据打到 stderr，先把这类片段抹掉再往日志/回复里放
SECRET_RE = re.compile(r"(eyJ[\w-]*\.[\w-]+\.[\w-]+|sk-[A-Za-z0-9_\-]{4,}|Bearer\s+\S+|[A-Za-z0-9_\-]{32,})", re.I)

_NOWINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


class CliMissing(Exception):
    """本机没有 qianwen CLI（或没有 Node），属于环境未就绪。"""


class CliError(Exception):
    """CLI 跑了但失败（未登录/网络/版本过旧等），message 已脱敏。"""


# ---------------------------------------------------------------- CLI 定位 / 调用


def resolve_cli(configured: str = "") -> str:
    """找到 qianwen 可执行文件；找不到返回空串。

    顺序：配置里写死的路径 -> PATH -> Windows 上 npm 全局目录。
    """
    raw = str(configured or "").strip().strip('"')
    if raw:
        p = os.path.expanduser(raw)
        if os.path.isfile(p):
            return p
        w = shutil.which(p)
        if w:
            return w
    for name in ("qianwen", "qianwen.cmd", "qianwen.exe", "qianwen.bat"):
        w = shutil.which(name)
        if w:
            return w
    if os.name == "nt":
        for base in (os.environ.get("APPDATA"), os.environ.get("LOCALAPPDATA")):
            if not base:
                continue
            for name in ("qianwen.cmd", "qianwen.exe", "qianwen"):
                p = os.path.join(base, "npm", name)
                if os.path.isfile(p):
                    return p
    return ""


def scrub(text: str, limit: int = 300) -> str:
    """脱敏 + 截断，专门给错误信息用。"""
    s = ANSI_RE.sub("", str(text or "")).strip()
    s = SECRET_RE.sub("***", s)
    s = re.sub(r"\s+", " ", s)
    return s[:limit]


def _argv(cmd: str, args: list[str]) -> list[str]:
    argv = [cmd, *args]
    if os.name == "nt" and cmd.lower().endswith((".cmd", ".bat")):
        # .cmd/.bat 必须经 cmd /c，否则 Windows 上直接 exec 会失败
        argv = ["cmd", "/c", *argv]
    return argv


async def run(cmd: str, args: list[str], timeout: float = 60, node_dir: str = "") -> tuple[int, str, str]:
    """跑一条只读 CLI 命令，返回 (退出码, stdout, stderr)。"""
    env = dict(os.environ, NO_COLOR="1", TERM="dumb", FORCE_COLOR="0")
    nd = node_dir or find_node_dir(cmd)
    if nd:
        # npm 的 .cmd 壳子靠 PATH 找 node，这里把便携 Node 目录塞进去
        env["PATH"] = nd + os.pathsep + env.get("PATH", "")
    try:
        proc = await asyncio.create_subprocess_exec(
            *_argv(cmd, args),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            creationflags=_NOWINDOW,  # 防止 Windows 弹黑窗
        )
    except OSError as e:
        raise CliMissing("启动 qianwen 失败，请检查命令路径和执行权限") from e
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        raise CliError(f"qianwen 超时（{timeout:.0f}s）")
    return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def _extract_json(text: str):
    """从 stdout 里抠出第一个完整 JSON 文档（CLI 可能混日志行）。"""
    s = ANSI_RE.sub("", str(text or "")).strip()
    if not s:
        return None
    try:
        return json.loads(s)
    except ValueError:
        pass
    start = s.find("{")
    if start < 0:
        return None
    depth, in_str, esc = 0, False, False
    for i in range(start, len(s)):
        ch = s[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(s[start : i + 1])
                except ValueError:
                    return None
    return None


def _unwrap(obj):
    """兼容裸 payload 与 {data: {...}, diagnostics: [...]} 两种外层。"""
    if not isinstance(obj, dict):
        return None
    data = obj.get("data")
    if isinstance(data, dict):
        merged = dict(data)
        if "diagnostics" not in merged and obj.get("diagnostics"):
            merged["diagnostics"] = obj.get("diagnostics")
        return merged
    if data is None and "data" in obj:
        return None
    return obj


def _friendly_error(code: int) -> str:
    """把退出码翻成人话（退出码语义见 qianwen-usage skill）。"""
    return {
        1: "命令执行失败",
        2: "未登录，需要先在服务器上执行 qianwen auth login",
        3: "网络异常，连不上 QianWen 服务",
        4: "配置/参数错误",
        130: "被中断",
    }.get(code, f"退出码 {code}")


async def fetch_json(cmd: str, args: list[str], timeout: float = 60, node_dir: str = "") -> dict:
    """调用一条 CLI 命令并取回 JSON payload；失败抛 CliError/CliMissing。

    与 skill 的约定一致：非零退出码也先尝试解析 stdout 上的 JSON，可能有部分结果。
    """
    code, out, _ = await run(cmd, args, timeout, node_dir=node_dir)
    obj = _extract_json(out)
    payload = _unwrap(obj)
    if payload:
        return payload
    if code != 0:
        raise CliError(_friendly_error(code))
    raise CliError("qianwen 输出无法解析为 JSON")


# ---------------------------------------------------------------- 数值/字段归一


def _num(v):
    if v is None or v == "" or isinstance(v, bool):
        return None
    try:
        n = float(v)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _int(v):
    n = _num(v)
    return int(n) if n is not None else None


def _used_pct(total, remaining):
    if total and remaining is not None and total > 0:
        return max(0.0, min(100.0, (total - remaining) / total * 100))
    return None


def normalize_summary(obj: dict) -> dict:
    """`qianwen usage summary --format json` -> 内部结构。"""
    obj = obj or {}
    tp = obj.get("token_plan") if isinstance(obj.get("token_plan"), dict) else {}
    free = []
    for item in obj.get("free_tier") or []:
        if not isinstance(item, dict):
            continue
        q = item.get("quota") if isinstance(item.get("quota"), dict) else {}
        free.append(
            {
                "model": item.get("model_id") or item.get("model") or "",
                "remaining": _num(q.get("remaining")),
                "total": _num(q.get("total")),
                "unit": q.get("unit") or "",
                "used_pct": _num(q.get("used_pct")),
            }
        )
    payg_raw = obj.get("pay_as_you_go") if isinstance(obj.get("pay_as_you_go"), dict) else {}
    models = []
    for m in payg_raw.get("models") or []:
        if not isinstance(m, dict):
            continue
        usage = m.get("usage") if isinstance(m.get("usage"), dict) else {}
        models.append(
            {
                "model": m.get("model_id") or m.get("model") or "",
                "tokens": _num(usage.get("tokens_total")),
                "cost": _num(m.get("cost")),
                "currency": m.get("currency") or "CNY",
            }
        )
    total = payg_raw.get("total") if isinstance(payg_raw.get("total"), dict) else {}
    return {
        "period": obj.get("period") if isinstance(obj.get("period"), dict) else {},
        "token_plan": {
            "subscribed": tp.get("subscribed"),
            "plan_name": tp.get("planName") or tp.get("plan_name") or "",
            "status": tp.get("status") or "",
            "total": _num(tp.get("totalCredits")),
            "remaining": _num(tp.get("remainingCredits")),
            "used_pct": _num(tp.get("usedPct")),
            "addon": _num(tp.get("addonRemaining")),
            "reset_date": tp.get("resetDate") or "",
        },
        "free_tier": free,
        "payg": {
            "models": models,
            "total": _num(total.get("cost")),
            "currency": total.get("currency") or "CNY",
        },
        "diagnostics": obj.get("diagnostics") or [],
    }


def normalize_tokenplan(obj: dict) -> dict:
    """`qianwen subscription tokenplan status --format json` -> 内部结构。

    新版 CLI（实测 1.12.0）顶层是 {"individual": {...}, "team": {...}, ...}，
    个人版只给百分比（monthlyCredits.usedPct/remainingPct），没有绝对 Credits；
    老版/团队版才有 seatSummary.total 的绝对数。两种都兼容。
    """
    obj = obj or {}
    indiv = obj.get("individual") if isinstance(obj.get("individual"), dict) else None
    team = obj.get("team") if isinstance(obj.get("team"), dict) else None

    def _edition(e: dict) -> dict:
        period = e.get("period") if isinstance(e.get("period"), dict) else {}
        auto = e.get("autoRenew") if isinstance(e.get("autoRenew"), dict) else None
        confirm = (
            e.get("confirmedAutoRenew")
            if isinstance(e.get("confirmedAutoRenew"), dict)
            else None
        )
        days = _int(period.get("remainingDays"))
        auto_enabled = None
        if auto and auto.get("enabled") is not None:
            auto_enabled = bool(auto.get("enabled"))
        elif confirm and confirm.get("enabled") is not None:
            auto_enabled = bool(confirm.get("enabled"))
        mc = e.get("monthlyCredits") if isinstance(e.get("monthlyCredits"), dict) else {}
        seat = e.get("seatSummary") if isinstance(e.get("seatSummary"), dict) else {}
        stotal = seat.get("total") if isinstance(seat.get("total"), dict) else {}
        groups = []
        for g in seat.get("groups") or []:
            if not isinstance(g, dict):
                continue
            gt, gr = _num(g.get("totalValue")), _num(g.get("surplusValue"))
            groups.append(
                {
                    "spec": g.get("specType") or "",
                    "seats": _int(g.get("seats")) or 0,
                    "total": gt,
                    "remaining": gr,
                    "used_pct": _used_pct(gt, gr),
                    "flush": g.get("nextCycleFlushTime") or "",
                }
            )
        tiers = []
        for t in e.get("tiers") or []:
            if not isinstance(t, dict):
                continue
            tiers.append(
                {
                    "tier": t.get("tier") or "",
                    "window": t.get("windowType") or "",
                    "used_pct": _num(t.get("usedPct")),
                    "remaining_pct": _num(t.get("remainingPct")),
                    "reset_at": t.get("resetAt") or "",
                }
            )
        # 提醒、文字和曲线共用同一个月度时间，不能直接取第一个档位。
        raw = mc.get("resetTime")
        deadline = parse_time(raw, absolute_only=True)
        if deadline is None:
            dates = {parse_time(t["reset_at"], absolute_only=True): t["reset_at"] for t in tiers
                     if str(t["window"]).strip().lower() in ("month", "monthly")}
            dates.pop(None, None)
            if len(dates) == 1:
                deadline, raw = dates.popitem()
        reset_date = ""
        if deadline is not None:
            # 保留原始时区，避免在 UTC 午夜附近错减一个日历月。
            stamp = _parse_iso(raw)
            if stamp and stamp.tzinfo:
                reset_date = stamp.isoformat()
            else:
                try:
                    reset_date = datetime.fromtimestamp(deadline, timezone.utc).isoformat()
                except (ValueError, OverflowError, OSError):
                    deadline = None
        return {
            "edition": e.get("edition") or "",
            "status": e.get("status") or "",
            "tier": e.get("specCode") or e.get("name") or "",
            "name": e.get("name") or "",
            "period": {
                "start": period.get("start") or "",
                "end": period.get("end") or e.get("endAt") or "",
                "remaining_days": days if days is not None else _int(e.get("remainingDays")),
            },
            "auto_renew": auto_enabled,
            "used_pct": _num(mc.get("usedPct")),
            "remaining_pct": _num(mc.get("remainingPct")),
            "reset_time": reset_date,
            "monthly_reset_time": deadline,
            "total": _num(stotal.get("totalValue")),
            "remaining": _num(stotal.get("surplusValue")),
            "seats": _int(stotal.get("seats")) or 0,
            "unit": stotal.get("unit") or "Credits",
            "groups": groups,
            "tiers": tiers,
            "harness": [
                {
                    "name": h.get("toolName") or "",
                    "remaining": _num(h.get("remainingQuota")),
                    "total": _num(h.get("totalQuota")),
                    "unit": h.get("quotaUnit") or "",
                }
                for h in (e.get("harnessAllowances") or [])
                if isinstance(h, dict)
            ],
        }

    out = {"editions": {}, "legacy": {}, "diagnostics": obj.get("diagnostics") or []}
    if indiv:
        out["editions"]["individual"] = _edition(indiv)
    if team:
        out["editions"]["team"] = _edition(team)

    # 老形状：顶层直接给 period / seatSummary / product
    period = obj.get("period") if isinstance(obj.get("period"), dict) else {}
    seat = obj.get("seatSummary") if isinstance(obj.get("seatSummary"), dict) else {}
    total = seat.get("total") if isinstance(seat.get("total"), dict) else {}
    auto = obj.get("autoRenew") if isinstance(obj.get("autoRenew"), dict) else None
    if period or total:
        out["legacy"] = {
            "product": obj.get("product") or "",
            "period": {
                "start": period.get("start") or "",
                "end": period.get("end") or "",
                "remaining_days": _int(period.get("remainingDays")),
            },
            "auto_renew": bool(auto.get("enabled")) if auto else None,
            "total": _num(total.get("totalValue")),
            "remaining": _num(total.get("surplusValue")),
            "seats": _int(total.get("seats")) or 0,
            "unit": total.get("unit") or "Credits",
        }
    return out


def normalize_planlist(obj: dict) -> dict:
    """`qianwen subscription tokenplan list --format json` -> 当前档位 + 该档总额度。

    这份数据很关键：个人版只报百分比，只有这里能拿到「这档一个月到底多少 Credits」。
    """
    obj = obj or {}
    sections = obj.get("sections") or []
    indiv = next(
        (s for s in sections if isinstance(s, dict) and s.get("edition") == "individual"),
        None,
    )
    if not indiv:
        return {}
    cur = indiv.get("currentPlanDetails") if isinstance(indiv.get("currentPlanDetails"), dict) else {}
    if str(cur.get("quotaWindowType") or cur.get("windowType") or "").strip().lower() not in ("", "month", "monthly"):
        # 套餐总额可从下方的月档提取，其他周期的用量百分比不能用于月度记录。
        cur = {}
    tier = str(indiv.get("currentPlan") or "")
    total_credits = None
    for p in indiv.get("plans") or []:
        if not isinstance(p, dict) or p.get("tier") != tier:
            continue
        windows = [w for w in p.get("quotaWindows") or [] if isinstance(w, dict)]
        for w in windows:
            kind = str(w.get("windowType") or w.get("quotaWindowType") or "").lower()
            if kind in ("month", "monthly") or (not kind and len(windows) == 1):
                total_credits = _num(w.get("totalCredits"))
                break
        break
    return {
        "edition": "individual",
        "tier": tier,
        "billing_cycle": indiv.get("currentBillingCycle") or "",
        "subscription_status": indiv.get("subscriptionStatus") or "",
        "used_pct": _num(cur.get("usedPct")),
        "remaining_pct": _num(cur.get("remainingPct")),
        "total_credits": total_credits,
        "quota_window": cur.get("quotaWindowType") or "",
        "end_at": cur.get("endAt") or "",
    }


def normalize_pricing(obj: dict) -> dict:
    """`qianwen models info <model> --format json` -> 刊例价（CNY / 1M tokens）。"""
    obj = obj or {}
    if isinstance(obj.get("data"), dict):
        obj = obj["data"]
    pricing = obj.get("pricing") if isinstance(obj.get("pricing"), dict) else {}
    tiers = pricing.get("tiers") or []
    if not isinstance(tiers, list) or not tiers or not isinstance(tiers[0], dict):
        return {}
    t = tiers[0]
    unit = t.get("unit") or pricing.get("unit") or "CNY/1M tokens"
    if re.sub(r"\s+", "", str(unit)).lower() not in ("cny/1mtokens", "cny/1mtoken"):
        return {}
    out = {
        "model": obj.get("id") or "",
        "label": t.get("label") or "",
        "input": _num(t.get("input")),
        "output": _num(t.get("output")),
        "cache_read": _num(t.get("cache_read")),
        "cache_creation": _num(t.get("cache_creation")),
        "unit": unit,
    }
    if out["input"] is None and out["output"] is None:
        return {}
    return out


def normalize_limit(obj: dict) -> dict:
    obj = obj or {}
    return {
        "status": obj.get("status") or "",
        "amount": _num(obj.get("limitAmount")),
        "currency": obj.get("currency") or "CNY",
        "alert": _num(obj.get("alertThreshold")),
    }


# ---------------------------------------------------------------- 额度采样（画预测曲线用）

QWEN_WINDOW = "tokenplan:monthly"     # 采样库里的窗口键
QWEN_LABEL = "Token Plan · 月度"      # 图上的展示名


def _parse_iso(v):
    s = str(v or "").strip()
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _shift_months(dt: datetime, months: int) -> datetime:
    """按日历月偏移（1 月 31 日往前一个月会落到 2 月 28/29 日）。"""
    y = dt.year + (dt.month - 1 + months) // 12
    m = (dt.month - 1 + months) % 12 + 1
    return dt.replace(year=y, month=m, day=min(dt.day, calendar.monthrange(y, m)[1]))


def cycle_window(result: dict) -> tuple[float | None, float | None]:
    """qwen 的额度周期 = Token Plan 月度窗口，返回 (周期起点, 周期终点) epoch 秒。

    个人版仅取明确的月度日期，旧版允许使用已经确认是月度长度的订阅周期。
    起点 = 终点往前推一个日历月，且不会早于订阅开始时间。
    拿不到重置时刻就返回 (None, None)，曲线上按“没有周期”处理。
    """
    plan = (result or {}).get("plan") or {}
    end_dt = _parse_iso(plan.get("reset_date"))
    if end_dt is None and plan.get("edition") != "individual":
        period = plan.get("period") or {}
        start_dt, candidate = _parse_iso(period.get("start")), _parse_iso(period.get("end"))
        if start_dt and candidate and 27 <= (candidate.timestamp() - start_dt.timestamp()) / 86400 <= 32:
            return start_dt.timestamp(), candidate.timestamp()
    if end_dt is None or end_dt.year <= 1:
        return None, None
    start = _shift_months(end_dt, -1).timestamp()
    pstart = _parse_iso((plan.get("period") or {}).get("start"))
    if pstart is not None and pstart.timestamp() > start:
        start = pstart.timestamp()
    return start, end_dt.timestamp()


def quota_sample(result: dict, now: float | None = None) -> Sample | None:
    """把一次 /qwen 采集结果抽成一条采样，攒起来就是画实际用量曲线的历史。

    只取「已用百分比 + 周期终点 + 周期长度」三样，和 agy 的采样结构完全一致，
    所以能直接用同一个库、同一套图。
    """
    now = now or time.time()
    plan = (result or {}).get("plan") or {}
    used = plan.get("used_pct")
    if used is None:
        used = _used_pct(plan.get("total"), plan.get("remaining"))
    if used is None and plan.get("remaining_pct") is not None:
        used = 100 - float(plan["remaining_pct"])
    if used is None:
        return None
    _start, end = cycle_window(result)
    if not end or _start is None or not _start <= now < end:
        return None
    ws = max(60.0, end - _start)
    return Sample("qwen", QWEN_WINDOW, QWEN_LABEL,
                  max(0.0, min(100.0, float(used))), end, int(ws), now)


# ---------------------------------------------------------------- 汇总


def _diag_notes(*payloads) -> list[str]:
    notes = []
    for p in payloads:
        if not isinstance(p, dict) or not isinstance(p.get("diagnostics"), list):
            continue
        for d in p["diagnostics"]:
            if not isinstance(d, dict):
                continue
            # CLI 诊断内容可能包含请求地址、凭据或本机路径。
            code = str(d.get("errorCode") or "")
            suffix = f"（{code}）" if re.fullmatch(r"[0-9]{3,5}", code) else ""
            notes.append("部分接口查询失败" + suffix)
    return notes


async def collect(
    cli: str,
    timeout: float = 60,
    *,
    period: str = "month",
    node_dir: str = "",
    model_id: str = "qwen4-max",
    reminder_only: bool = False,
    background: bool = False,
    pricing_cache: dict | None = None,
) -> dict:
    """跑一遍 CLI，返回给 report 用的结果字典。

    仅提醒时只请求套餐状态。后台采样省略刊例价，手动查询按模型缓存价格。
    免费额度、按量付费、按量限额都已按需精简掉，不再查询。
    任意一条失败都不影响其它条，失败原因收进 errors。
    """
    jobs: dict[str, list[str]] = {
        # summary 只用来兜底 Token Plan 的 status / 套餐名（老版本 CLI 没有 subscription 组）
        "summary": ["usage", "summary", "--period", str(period or "month"), "--format", "json"],
        "tokenplan": ["subscription", "tokenplan", "status", "--format", "json"],
        # planlist 给「当前档位一个月多少 Credits」，pricing 给模型刊例价，都是预估 token 的算料
        "planlist": ["subscription", "tokenplan", "list", "--format", "json"],
        "pricing": ["models", "info", str(model_id or "qwen4-max"), "--format", "json"],
    }

    cached_at, cached_price = (pricing_cache or {}).get(model_id, (0, {}))
    if time.monotonic() - cached_at >= 6 * 3600:
        cached_price = {}
    if reminder_only:
        jobs = {"tokenplan": jobs["tokenplan"]}
    elif background or cached_price:
        # 定时采样不需要模型价格。档位包含实时百分比，不能长期缓存。
        del jobs["pricing"]
    names = list(jobs)
    raw = await asyncio.gather(
        *[fetch_json(cli, jobs[n], timeout, node_dir=node_dir) for n in names], return_exceptions=True
    )

    sections: dict[str, dict] = {}
    errors: list[str] = []
    missing_cli = False
    for name, res in zip(names, raw):
        if isinstance(res, Exception):
            reason = str(res) if isinstance(res, (CliMissing, CliError)) else "查询失败"
            if isinstance(res, CliMissing):
                missing_cli = True
            # planlist/pricing 拿不到只影响「预估 token」，不算主数据失败，单独提示
            if name in ("planlist", "pricing"):
                errors.append(f"估算用{_label(name)}拿不到：{reason}")
            else:
                errors.append(f"{_label(name)}：{reason}")
            continue
        sections[name] = res

    result = {
        "cli": cli,
        "fetched_at": time.time(),
        "ok": False,
        "missing_cli": missing_cli,
        "errors": errors,
        "plan": None,
        "pricing": None,
        "notes": [],
    }
    if missing_cli and not sections:
        return result

    def normalize(name, parser):
        if name not in sections:
            return {}
        try:
            return parser(sections[name])
        except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError):
            errors.append(f"{_label(name)}数据格式异常")
            return {}

    summary = normalize("summary", normalize_summary)
    tp = normalize("tokenplan", normalize_tokenplan)
    planlist = normalize("planlist", normalize_planlist)
    pricing = normalize("pricing", normalize_pricing) or cached_price
    if pricing_cache is not None and "pricing" in sections and all(pricing.get(k) is not None for k in ("input", "output")):
        pricing_cache[model_id] = time.monotonic(), pricing
    if pricing:
        result["pricing"] = pricing

    plan: dict = {}
    editions = (tp or {}).get("editions") or {}
    indiv = editions.get("individual") or {}
    team = editions.get("team") or {}
    legacy = (tp or {}).get("legacy") or {}

    if indiv or team or legacy:
        # 日期缺失时保留旧计划，只有明确失效时才取消。
        result["monthly_reset_at"] = None
        state = str(indiv.get("status") or "").lower()
        if state == "active":
            deadline = indiv["monthly_reset_time"]
            expiry = parse_time(indiv["period"].get("end"), absolute_only=True)
            if (indiv.get("auto_renew") is False and expiry and deadline and deadline >= expiry):
                result["cancel_monthly_reset"] = True
                if deadline > expiry:
                    indiv["reset_time"] = ""
            else:
                result["monthly_reset_at"] = deadline
        elif state in ("not_subscribed", "inactive", "expired", "suspended") or (not indiv and (team or legacy)):
            result["cancel_monthly_reset"] = True

    list_only = not (indiv or team or legacy) and any(
        planlist.get(k) is not None for k in ("used_pct", "remaining_pct"))
    if list_only or (indiv and str(indiv.get("status") or "").lower() not in ("not_subscribed", "")):
        # 同一次响应的已用和剩余必须互补，不能混用两个时间点的百分比。
        total = planlist.get("total_credits")
        used_pct = remaining_pct = None
        for data in (planlist, indiv):
            used, left = data.get("used_pct"), data.get("remaining_pct")
            if used is not None and 0 <= used <= 100:
                used_pct, remaining_pct = used, 100 - used
                break
            if left is not None and 0 <= left <= 100:
                used_pct, remaining_pct = 100 - left, left
                break
        remaining = None
        if total is not None and remaining_pct is not None:
            remaining = total * remaining_pct / 100.0
        tier_name = str(planlist.get("tier") or indiv.get("tier") or "").strip()
        plan.update(
            {
                "edition": "individual",
                "plan_name": f"Token Plan Individual · {tier_name.title() or 'Standard'}",
                "status": indiv.get("status") or "",
                "tier": tier_name,
                "period": indiv.get("period") or {},
                "auto_renew": indiv.get("auto_renew"),
                "total": total,
                "remaining": remaining,
                "used_pct": used_pct,
                "unit": indiv.get("unit") or "Credits",
                "quota_window": planlist.get("quota_window") or "monthly",
                "reset_date": indiv.get("reset_time") or "",
                "seats": 0,
                "groups": [],
                "subscribed": True,
                "billing_cycle": planlist.get("billing_cycle") or "",
                "credit_source": "planlist_total × remaining_pct"
                if total is not None
                else "只有百分比，缺档位总额",
            }
        )
    elif legacy.get("total") is not None or legacy.get("remaining") is not None:
        plan.update(
            {
                "edition": "team",
                "plan_name": legacy.get("product") or "Token Plan",
                "period": legacy.get("period") or {},
                "auto_renew": legacy.get("auto_renew"),
                "total": legacy.get("total"),
                "remaining": legacy.get("remaining"),
                "seats": legacy.get("seats") or 0,
                "unit": legacy.get("unit") or "Credits",
                "groups": [],
                "subscribed": True,
                "credit_source": "seatSummary",
            }
        )
    elif team:
        plan.update(
            {
                "edition": "team",
                "plan_name": team.get("name") or "Token Plan Team",
                "status": team.get("status") or "",
                "subscribed": str(team.get("status") or "") == "active",
                "total": team.get("total"),
                "remaining": team.get("remaining"),
                "unit": team.get("unit") or "Credits",
                "seats": team.get("seats") or 0,
                "groups": team.get("groups") or [],
                "period": team.get("period") or {},
                "auto_renew": team.get("auto_renew"),
            }
        )

    if summary:
        stp = summary["token_plan"]
        if stp.get("plan_name") and not plan.get("plan_name"):
            plan["plan_name"] = stp["plan_name"]
        if stp.get("status") and not plan.get("status"):
            plan["status"] = stp["status"]
        if plan.get("used_pct") is None and stp.get("used_pct") is not None:
            plan["used_pct"] = stp["used_pct"]
        # summary 的 addon / 绝对额度只在个人版算不出来时兜底
        if plan.get("total") is None and stp.get("total") is not None:
            plan["total"] = stp["total"]
        if plan.get("edition") == "individual" and plan.get("used_pct") is not None:
            if plan.get("total") is not None:
                plan["remaining"] = plan["total"] * (100 - plan["used_pct"]) / 100
        elif plan.get("remaining") is None and stp.get("remaining") is not None:
            plan["remaining"] = stp["remaining"]
        if stp.get("addon") is not None:
            plan["addon"] = stp["addon"]
        if plan.get("edition") != "individual" and stp.get("reset_date") and not plan.get("reset_date"):
            plan["reset_date"] = stp["reset_date"]
        if plan.get("edition") != "individual" and not plan.get("period"):
            plan["period"] = {
                "start": summary["period"].get("from") or "",
                "end": summary["period"].get("to") or "",
                "remaining_days": None,
            }
    if plan:
        if plan.get("used_pct") is None:
            plan["used_pct"] = _used_pct(plan.get("total"), plan.get("remaining"))
        result["plan"] = plan
        # 部分结果可展示，但仅有价格、档位或套餐名时不覆盖有效缓存。
        result["ok"] = any(plan.get(k) is not None for k in ("remaining", "used_pct"))

    result["notes"] = _diag_notes(sections.get("summary"), sections.get("tokenplan"))
    return result


def node_present() -> bool:
    """本机有没有 Node（qianwen CLI 是 Node 程序）。只用于把提示写准一点。"""
    if shutil.which("node") or shutil.which("node.exe"):
        return True
    return bool(find_node_dir())


def find_node_dir(cli: str = "", configured: str = "") -> str:
    """找到带 node.exe 的目录；找不到返回空串。

    npm 生成的 qianwen.cmd 只是壳，真正跑的是 node，所以调 CLI 时要保证 node 在这条
    子进程的 PATH 里。查找顺序：配置里的 node_dir -> CLI 安装前缀的隔壁 node 目录
    （便携安装常见布局 <tools>\\npm-global\\qianwen.cmd + <tools>\\node\\node.exe）
    -> PATH -> Windows 常见安装位置。
    """
    cands: list[str] = []
    if configured:
        cands.append(str(configured))
    if cli:
        # <prefix>\qianwen.cmd 的爷爷目录下的 node
        cands.append(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(cli))), "node"))
        cands.append(os.path.dirname(os.path.abspath(cli)))
    for base in (os.environ.get("ProgramFiles"), os.environ.get("LOCALAPPDATA")):
        if base:
            cands.append(os.path.join(base, "nodejs"))
            cands.append(os.path.join(base, "Programs", "nodejs"))
    for c in cands:
        try:
            if c and os.path.isfile(os.path.join(c, "node.exe")):
                return os.path.abspath(c)
        except OSError:
            continue
    return ""


def missing_cli_result(configured: str = "") -> dict:
    """没找到 CLI 时的统一结果，report 会把它翻成可操作的提示。"""
    return {
        "cli": "",
        "configured": str(configured or ""),
        "node_present": node_present(),
        "fetched_at": time.time(),
        "ok": False,
        "missing_cli": True,
        "errors": [],
        "plan": None,
        "notes": [],
    }


def _label(name: str) -> str:
    return {
        "summary": "用量汇总",
        "tokenplan": "Token Plan 状态",
        "planlist": "档位额度表",
        "pricing": "模型刊例价",
    }.get(name, name)
