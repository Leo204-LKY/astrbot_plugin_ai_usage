"""额度采集器。不依赖 AstrBot，可单独测试。

每个采集器返回 list[Sample]，used_pct 为已用百分比 (0-100)。
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime

from .pace import is_idle

H5 = 5 * 3600
WEEK = 7 * 86400
WIN_NAMES = {"5h": "5小时", "weekly": "每周"}


class SourceUnavailable(Exception):
    """本机没有这个数据源（没装 agy、没有凭据文件等），静默跳过，不算错误。"""


@dataclass
class Sample:
    provider: str          # antigravity / claude / codex
    window: str            # 唯一键，例如 "gemini:5h"
    label: str             # 展示名，例如 "Gemini · 5h"
    used_pct: float
    resets_at: float | None
    window_sec: int
    ts: float = field(default_factory=time.time)
    quota_multiplier: float | None = None  # 相对于同一额度池基准套餐的周额度倍率
    cancel_deadline: bool = False  # 只有明确取消或空闲才撤销未来计划
    single_bucket: bool = False  # 聚合前已确认只有一个额度池


# ---------------------------------------------------------------- 工具函数

class PublicError(RuntimeError):
    """仅包含可向用户展示的固定提示和运行状态。"""


_DUR_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(days?|hrs?|hours?|mins?|minutes?|[dhm]|天|小时|分钟?)(?![a-z])", re.I
)


def _number(v) -> float | None:
    if isinstance(v, bool):
        return None
    try:
        value = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def parse_duration(text: str) -> float | None:
    """把 '3h 20m' / '2 days 4 hours' / '1天11小时' 解析为秒。"""
    total, hit = 0.0, False
    for num, unit in _DUR_RE.findall(text or ""):
        u = unit.lower()
        mul = 86400 if u[0] in "d天" else 3600 if (u[0] == "h" or u == "小时") else 60
        total += float(num) * mul
        hit = True
    return total if hit and math.isfinite(total) else None


def parse_time(v, now: float | None = None, *, absolute_only: bool = False) -> float | None:
    """数字(秒/毫秒)、ISO 字符串或 'resets in 3h' 这类相对描述 -> epoch 秒。"""
    now = time.time() if now is None else now
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        value = _number(v)
        return value / 1000 if value is not None and value > 1e12 else value
    if isinstance(v, dict):  # protobuf Timestamp: {"seconds": ..., "nanos": ...}
        if "seconds" in v:
            return _number(v["seconds"])
        return None
    s = str(v).strip()
    if re.fullmatch(r"\d+(\.\d+)?", s):
        return parse_time(float(s), now)
    try:
        stamp = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return stamp.timestamp() if stamp.tzinfo is not None or not absolute_only else None
    except (ValueError, OverflowError, OSError):
        if absolute_only:
            return None
    d = parse_duration(s)
    return now + d if d is not None else None


def _group_key(name: str) -> tuple[str, str]:
    n = (name or "").lower()
    if "gemini" in n:
        return "gemini", "Gemini"
    if "claude" in n or "gpt" in n or "codex" in n:
        return "claude-gpt", "Claude+GPT"
    slug = re.sub(r"[^a-z0-9]+", "-", n).strip("-") or "default"
    return slug, name or "Default"


def _window_kind(text: str, resets_at: float | None, now: float) -> tuple[str, int]:
    t = (text or "").lower()
    if re.search(r"week|weekly|7d|7-day|seven|每周|周", t):
        return "weekly", WEEK
    if re.search(r"5h|5-hour|five|session", t):
        return "5h", H5
    if resets_at and resets_at - now > H5 + 600:
        return "weekly", WEEK
    return "5h", H5


# ---------------------------------------------------------------- Antigravity

_NAME_KEYS = ("displayName", "bucketId", "label", "modelName", "model", "name", "id")
_RESET_KEYS = ("resetTime", "resetAt", "resetsAt", "reset_time", "resets_at", "nextReset")


def _first(d: dict, keys) -> str | None:
    for k in keys:
        v = d.get(k)
        if isinstance(v, str) and v:
            return v
    return None


def parse_antigravity(obj, now: float | None = None) -> list[Sample]:
    """在任意 JSON 中查找 remainingFraction，兼容
    RetrieveUserQuotaSummary（groups[].buckets[].remaining.remainingFraction）和
    GetUserStatus（clientModelConfigs[].quotaInfo.remainingFraction）两种结构。"""
    now = time.time() if now is None else now
    leaves: list[tuple[float, list[dict]]] = []

    def walk(node, chain):
        if isinstance(node, dict):
            if "remainingFraction" in node:
                frac = _number(node["remainingFraction"])
                if frac is not None:
                    leaves.append((frac, chain + [node]))
            for v in node.values():
                walk(v, chain + [node])
        elif isinstance(node, list):
            for v in node:
                walk(v, chain)
        elif isinstance(node, str) and node.lstrip().startswith(("{", "[")):
            try:  # print 模式可能把 JSON 包在字符串字段里
                walk(json.loads(node), chain)
            except ValueError:
                pass

    walk(obj, [])

    best: dict[str, Sample] = {}
    for frac, chain in leaves:
        # 从叶子往上找重置时间和名字
        resets_at, desc = None, ""
        names = []
        for d in reversed(chain):
            if resets_at is None:
                for k in _RESET_KEYS:
                    if k in d:
                        resets_at = parse_time(d[k], now)
                        break
            if not desc and isinstance(d.get("description"), str):
                desc = d["description"]
            n = _first(d, _NAME_KEYS)
            if n:
                names.append(n)
        if resets_at is None and desc:
            resets_at = parse_time(desc, now)
        names = list(dict.fromkeys(names))  # 去重，保持由近到远
        group_src = names[-1] if names else ""
        # 最外层名字不带模型家族信息时，用最近的名字
        if _group_key(group_src)[0] not in ("gemini", "claude-gpt") and names:
            group_src = next((n for n in names if _group_key(n)[0] in ("gemini", "claude-gpt")), group_src)
        gkey, gname = _group_key(group_src)
        wkind, wsec = _window_kind(" ".join(names) + " " + desc, resets_at, now)
        key = f"{gkey}:{wkind}"
        used = max(0.0, min(100.0, (1 - frac) * 100))
        s = Sample("antigravity", key, f"{gname} · {WIN_NAMES[wkind]}", used, resets_at, wsec, now)
        # 同组同窗口多条（逐模型）时取最紧张的那条
        if key not in best or used > best[key].used_pct:
            best[key] = s
    return list(best.values())


_TEXT_LINE = re.compile(r"(?P<label>[A-Za-z][\w .+/()\-]*?)\s*[:：|│]?\s*(?P<pct>\d{1,3}(?:\.\d+)?)\s*%")


def parse_antigravity_text(text: str, now: float | None = None) -> list[Sample]:
    """兜底：解析 '/usage' 面板的纯文本。默认百分比为剩余额度，行内含 used/已用 时视为已用。"""
    now = time.time() if now is None else now
    out: dict[str, Sample] = {}
    group = ""
    for raw in (text or "").splitlines():
        line = re.sub(r"[│┃║╭╮╰╯─━═]+", " ", raw).strip()
        if not line:
            continue
        m = _TEXT_LINE.search(line)
        if not m:
            if re.search(r"gemini|claude|gpt|codex", line, re.I):
                group = line
            continue
        label = m.group("label").strip()
        pct = min(100.0, float(m.group("pct")))
        used = pct if re.search(r"used|已用", line, re.I) else 100 - pct
        rm = re.search(r"reset\w*\s*(?:in)?\s*(.+)$", line, re.I)
        resets_at = parse_time(rm.group(1), now) if rm else None
        gkey, gname = _group_key(label if _group_key(label)[0] in ("gemini", "claude-gpt") else group)
        wkind, wsec = _window_kind(line, resets_at, now)
        key = f"{gkey}:{wkind}"
        if key not in out or used > out[key].used_pct:
            out[key] = Sample("antigravity", key, f"{gname} · {WIN_NAMES[wkind]}", used, resets_at, wsec, now)
    return list(out.values())


def _split_cmd(cmd: str) -> list[str]:
    """拆分命令；Windows 上保留反斜杠路径，并把 .cmd/.bat 包一层 cmd /c。"""
    if os.name == "nt":
        argv = [a.strip('"') for a in shlex.split(cmd, posix=False)]
    else:
        argv = shlex.split(cmd)
    if not argv:
        raise SourceUnavailable("agy 命令为空")
    exe = shutil.which(argv[0])
    if not exe:
        if os.path.isfile(argv[0]):
            exe = argv[0]
        else:
            raise SourceUnavailable(f"未检测到 agy（{argv[0]}）")
    argv[0] = exe
    if os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
        argv = ["cmd", "/c", *argv]
    return argv


async def run_agy(cmd: str, timeout: float = 90, cwd: str | None = None) -> str:
    env = dict(os.environ, AGY_CLI_DISABLE_AUTO_UPDATE="true", NO_COLOR="1", TERM="dumb")
    try:
        proc = await asyncio.create_subprocess_exec(
            *_split_cmd(cmd), cwd=cwd, env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except FileNotFoundError as e:
        raise SourceUnavailable(f"未检测到 agy：{e}") from e
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise PublicError(f"agy 超时（{timeout}s）")
    text = out.decode("utf-8", "replace")
    if proc.returncode != 0 and not text.strip():
        raise PublicError(f"agy 退出码 {proc.returncode}，请检查登录状态")
    return text


def parse_agy_command_data(obj, now: float | None = None, *, reminder_samples: dict[str, Sample] | None = None,
                           account: str = "", pools: set | None = None) -> list[Sample]:
    """agy 1.5+ 的 `agy -p /usage --output-format json`：
    command.data.groups[].buckets[] = {id, name, window: "5h"|"weekly", remaining_fraction, reset_time}"""
    now = time.time() if now is None else now
    data = obj
    for field in ("command", "data", "groups"):
        if not isinstance(data, dict):
            return []
        data = data.get(field)
    out: dict[str, Sample] = {}
    if pools is None:
        pools = set()
    for g in data if isinstance(data, list) else []:
        if not isinstance(g, dict) or not isinstance(g.get("buckets"), list):
            continue
        gkey, gname = _group_key(_first(g, ("name",)) or "")
        for b in g["buckets"]:
            if not isinstance(b, dict):
                continue
            frac = _number(b.get("remaining_fraction"))
            resets_at = parse_time(b.get("reset_time"), now)
            win = str(b.get("window") or "").lower()
            bucket_id = b.get("id")
            if gkey == "gemini" and win == "weekly":
                pools.add((str(g.get("id") or gname), str(bucket_id or "")))
            if (reminder_samples is not None and win in WIN_NAMES and gkey in ("gemini", "claude-gpt")
                    and isinstance(bucket_id, str) and bucket_id.strip()):
                group_id = str(g.get("id") or g.get("name") or gkey)
                bucket = json.dumps([group_id, bucket_id], ensure_ascii=False)
                key = f"{win}:{account}:{bucket}"
                deadline = parse_time(b.get("reset_time"), now, absolute_only=True)
                duration = H5 if win == "5h" else WEEK
                if deadline is not None or (frac == 1 and "reset_time" in b and b["reset_time"] is None):
                    item = Sample("antigravity-reset", key, gname, 0, deadline, duration, now)
                    if frac is not None:
                        item.used_pct = (1 - frac) * 100
                        if deadline is None or (deadline > now and is_idle([item], now)):
                            item.cancel_deadline = True
                            item.resets_at = None
                    reminder_samples[key] = item
            if frac is None:  # 明确的重置时间仍可用于提醒，但不虚构用量
                continue
            if win not in ("5h", "weekly"):
                win, _ = _window_kind(f"{b.get('id', '')} {b.get('name', '')}", resets_at, now)
            if gkey == "gemini" and win == "weekly":
                pools.add((str(g.get("id") or gname), str(bucket_id or "")))
            wsec = H5 if win == "5h" else WEEK
            used = max(0.0, min(100.0, (1 - frac) * 100))
            key = f"{gkey}:{win}"
            if key not in out or used > out[key].used_pct:
                out[key] = Sample("antigravity", key, f"{gname} · {WIN_NAMES[win]}", used, resets_at, wsec, now)
    if "gemini:weekly" in out and len(pools) == 1:
        out["gemini:weekly"].single_bucket = bool(next(iter(pools))[1].strip())
    return list(out.values())


def parse_agy_output(text: str, now: float | None = None, *, reminder_samples: dict[str, Sample] | None = None,
                     account: str = "") -> list[Sample]:
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text or "")
    try:
        objs = [json.loads(text)]
    except ValueError:
        objs = []
        for line in text.splitlines():
            if line.lstrip().startswith("{"):
                try:
                    objs.append(json.loads(line))
                except ValueError:
                    pass
    # 流式输出可能分批推送窗口。同一窗口以最后一帧为准。
    latest = {}
    pools = set()
    for obj in objs:
        for sample in parse_agy_command_data(obj, now, reminder_samples=reminder_samples, account=account,
                                             pools=pools):
            latest[sample.window] = sample
    if len(pools) != 1 and "gemini:weekly" in latest:
        latest["gemini:weekly"].single_bucket = False
    if latest:
        return list(latest.values())
    samples = parse_antigravity(objs, now)
    if not samples:
        try:
            obj = json.loads(text)
            # print 模式的 json 输出通常把文本放在某个字符串字段里
            strings = []

            def collect(n):
                if isinstance(n, dict):
                    [collect(v) for v in n.values()]
                elif isinstance(n, list):
                    [collect(v) for v in n]
                elif isinstance(n, str):
                    strings.append(n)
            collect(obj)
            text = "\n".join(strings)
        except ValueError:
            pass
        samples = parse_antigravity_text(text, now)
    return samples


def _scrub_log(raw: str) -> str:
    """保留额度字段，遮盖常见登录字段、授权头和邮箱。"""
    raw = re.sub(r'(?i)("(?:access[_-]?token|refresh[_-]?token|id[_-]?token|token|authorization|'
                 r'api[_-]?key|cookie|password|secret|account[_-]?id)"\s*:\s*)"(?:\\.|[^"\\])*"',
                 r'\1"[已隐藏]"', raw)
    raw = re.sub(r'(?i)\bbearer\s+[^\s",]+', 'Bearer [已隐藏]', raw)
    return re.sub(r'[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}', '[邮箱已隐藏]', raw)


def save_raw_log(log_dir: str, raw: str, now: float, keep_days: float = 30):
    """把 agy 原始输出按天追加到 log_dir/agy-YYYY-MM-DD.jsonl，供事后分析重置行为；超过 keep_days 的文件删掉。"""
    os.makedirs(log_dir, exist_ok=True)
    day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    with open(os.path.join(log_dir, f"agy-{day}.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": now, "time": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
                            "raw": _scrub_log(raw)}, ensure_ascii=False) + "\n")
    clean_raw_logs(log_dir, now, keep_days)


def clean_raw_logs(log_dir: str, now: float, keep_days: float):
    if not os.path.isdir(log_dir) or os.path.islink(log_dir):
        return
    for name in os.listdir(log_dir):
        fp = os.path.join(log_dir, name)
        if (re.fullmatch(r"agy-\d{4}-\d{2}-\d{2}\.jsonl", name) and not os.path.islink(fp)
                and os.path.isfile(fp) and now - os.path.getmtime(fp) > keep_days * 86400):
            os.remove(fp)


async def collect_antigravity(cmd: str, timeout: float = 90, cwd: str | None = None,
                              raw_log_dir: str | None = None, raw_log_days: float = 30, *,
                              reminder_samples: dict[str, Sample] | None = None, account: str = "") -> list[Sample]:
    raw = await run_agy(cmd, timeout, cwd)
    now = time.time()
    if raw_log_dir:
        try:
            save_raw_log(raw_log_dir, raw, now, raw_log_days)
        except OSError:
            pass  # 日志写失败不影响采集
    samples = parse_agy_output(raw, now, reminder_samples=reminder_samples, account=account)
    for sample in samples:
        if sample.resets_at and sample.resets_at <= now and sample.used_pct == 0:
            sample.resets_at = None
    if not samples and not reminder_samples:
        raise PublicError("agy 输出中没有找到额度数据")
    return samples


# ---------------------------------------------------------------- Codex

def _rate_limit_lines(path: str):
    """从文件尾分块读取，仅解析包含额度的行，允许最后一行尚未写完。"""
    try:
        with open(path, "rb") as f:
            pos = f.seek(0, os.SEEK_END)
            tail = b""
            while pos:
                size = min(pos, 65536)
                pos -= size
                f.seek(pos)
                lines = (f.read(size) + tail).split(b"\n")
                tail = lines[0]
                for line in reversed(lines[1:]):
                    if b'"rate_limits"' in line:
                        yield line.decode("utf-8", "replace")
            if b'"rate_limits"' in tail:
                yield tail.decode("utf-8", "replace")
    except OSError:
        # 日志可能在遍历后被移动或清理，继续尝试其他会话。
        return


def _fetch_codex(codex_home: str) -> list[Sample]:
    root = os.path.join(os.path.expanduser(codex_home), "sessions")
    if not os.path.isdir(root):
        raise SourceUnavailable(f"未找到 Codex 会话目录：{root}")
    files = []
    for dp, _, fns in os.walk(root):
        for name in fns:
            if name.endswith(".jsonl"):
                path = os.path.join(dp, name)
                try:
                    files.append((os.path.getmtime(path), path))
                except OSError:
                    continue
    files.sort(reverse=True)
    now = time.time()
    latest = []
    for index, (modified, fp) in enumerate(files[:50]):
        if index >= 5 and latest:
            break
        # 日志追加顺序与文件修改顺序可能不同，按事件时间比较各文件最后一条有效记录。
        for line in _rate_limit_lines(fp):
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            rl = _find_key(obj, "rate_limits")
            if not isinstance(rl, dict):
                continue
            # 老日志没有事件时间时使用文件时间，避免每轮轮询都产生新采样。
            observed = parse_time(obj.get("timestamp"), 0) if isinstance(obj, dict) else None
            if observed is None or observed <= 0 or observed > now:
                observed = modified
            if observed > now:
                continue
            out = []
            for slot in ("primary", "secondary"):
                v = rl.get(slot)
                if not isinstance(v, dict):
                    continue
                used = _number(v.get("used_percent"))
                if used is None:
                    continue
                minutes = _number(v.get("window_minutes"))
                wsec = int(minutes) * 60 if minutes and minutes >= 1 else (H5 if slot == "primary" else WEEK)
                if wsec not in (H5, WEEK):
                    continue
                wk = "5h" if wsec == H5 else "weekly"
                resets_at = parse_time(v.get("resets_at"), observed)
                after = _number(v.get("resets_in_seconds"))
                if resets_at is None and after is not None:
                    resets_at = observed + after
                out.append(Sample("codex", wk, f"Codex · {WIN_NAMES[wk]}", used, resets_at, wsec, observed))
            if out:
                if not latest or observed > latest[0].ts:
                    latest = out
                break
    if latest:
        return latest
    raise RuntimeError("没有在 Codex 会话日志里找到 rate_limits（需要先用过一次 Codex）")


def _find_key(obj, key):
    if isinstance(obj, dict):
        if isinstance(obj.get(key), dict):
            return obj[key]
        for v in obj.values():
            r = _find_key(v, key)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_key(v, key)
            if r:
                return r
    return None


async def collect_codex(codex_home: str) -> list[Sample]:
    return await asyncio.to_thread(_fetch_codex, codex_home)
