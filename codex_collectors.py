from __future__ import annotations

import asyncio
import json
import math
import re
import time
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path

import aiohttp

from .agy_collectors import Sample, SourceUnavailable, collect_codex as collect_codex_offline, parse_time
from .quota import QuotaMultipliers

AUTH_DIR = Path(r"./cliproxyapi/auth")  # 默认 cliproxyapi auth 目录，可在插件配置 codex_auth_dir 中覆盖
PROXY_URL = None  # 默认无代理，可在插件配置 codex_proxy_url 中覆盖
USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
CACHE_SECONDS = 120
WINDOWS = {"5h": ("5小时", 18000), "weekly": ("每周", 604800)}
_PLANS = {"free", "plus", "pro", "team", "business", "enterprise", "edu", "go"}
_PRO_TIER = re.compile(r"pro[-_ ]?(100|200|500|5x|20x)")
_IMAGE_HEADER = re.compile(r"(x-imagegen-.+)-primary-(.+)")


def _object(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _window(percent, seconds, reset_at, reset_after, observed_at):
    used = _number(percent)
    reset = parse_time(reset_at, absolute_only=True)
    after = _number(reset_after)
    if reset is None and after is not None and observed_at is not None:
        reset = observed_at + after
    if reset is not None and not 0 < reset < 253402214400:  # datetime 可显示的范围
        reset = None
    if used is None and reset is None:
        return None
    used = min(100.0, max(0.0, used)) if used is not None else None
    return {"used_percent": used, "seconds": _number(seconds), "reset_at": reset}


def _usage_windows(data: dict, observed_at: float) -> dict:
    rate = data.get("rate_limit")
    if not isinstance(rate, dict):
        return {}
    windows = {}
    for key, default_seconds in (("primary_window", 18000), ("secondary_window", 604800)):
        raw = rate.get(key)
        if not isinstance(raw, dict):
            continue
        seconds = _number(raw.get("limit_window_seconds")) or default_seconds
        window = _window(raw.get("used_percent"), seconds, raw.get("reset_at"),
                         raw.get("reset_after_seconds"), observed_at)
        if window and seconds in (18000, 604800):
            windows["5h" if seconds == WINDOWS["5h"][1] else "weekly"] = window
    return windows


def _image_windows(path: Path) -> dict:
    snapshot = _object(path)
    headers = snapshot.get("headers")
    if not isinstance(headers, dict):
        return {}
    try:
        observed_at = datetime.fromisoformat(snapshot.get("captured_at", "")).timestamp()
    except (TypeError, ValueError, OSError, OverflowError):
        observed_at = None
    buckets = {}
    active = str(headers.get("x-codex-active-limit", "")).strip().lower()
    for key, value in headers.items():
        match = _IMAGE_HEADER.fullmatch(key)
        if match:
            name, field = match.groups()
            buckets.setdefault(name.removeprefix("x-"), {})[field] = value
        elif key.startswith("x-codex-primary-") and active.startswith(("imagegen", "image-gen", "codex-image", "gpt-image")):
            buckets.setdefault(active, {})[key.removeprefix("x-codex-primary-")] = value
    windows = {}
    for name, data in buckets.items():
        seconds = _number(data.get("window-seconds"))
        minutes = _number(data.get("window-minutes"))
        if seconds is None and minutes is not None:
            seconds = minutes * 60
        window = _window(data.get("used-percent"), seconds, data.get("reset-at"),
                         data.get("reset-after-seconds"), observed_at)
        if window:
            windows[name] = window
    return windows


@dataclass(frozen=True)
class CodexAccount:
    key: str
    plan: str
    windows: dict
    observed_at: float
    message: str = ""
    weekly_account_key: str | None = None
    weekly_multiplier: float | None = None

    def sample(self, window: str) -> Sample | None:
        raw = self.windows.get(window)
        if not raw or raw["used_percent"] is None:
            return None
        label, seconds = WINDOWS[window]
        key = self.weekly_account_key
        multiplier = self.weekly_multiplier if key and window == "weekly" else None
        return Sample("codex", f"{key or self.key}:{window}", f"{self.plan} · {label}",
                      raw["used_percent"], raw["reset_at"], seconds, self.observed_at, multiplier)


@dataclass(frozen=True)
class CodexSnapshot:
    accounts: tuple[CodexAccount, ...]
    images: dict

    def deadlines_without_usage(self) -> list[Sample]:
        # 截止时间可用而百分比缺失时也应提醒，不生成虚构的 0% 用量。
        return [
            Sample("codex-reset", f"{account.weekly_account_key or account.key}:{window}",
                   "", 0, raw["reset_at"], WINDOWS[window][1], account.observed_at)
            for account in self.accounts if account.key != "local-session"
            for window, raw in account.windows.items()
            if raw["used_percent"] is None and raw["reset_at"]
        ]

    def to_samples(self) -> list[Sample]:
        return [sample for account in self.accounts for window in WINDOWS
                if (sample := account.sample(window)) is not None]


def _pro_tier(name: str) -> str | None:
    match = _PRO_TIER.fullmatch(name)
    if match is None:
        return None
    tier = match[1]
    return "pro-" + {"5x": "100", "20x": "200"}.get(tier, tier)


def _plan_from_filename(path: Path) -> str:
    stem = path.stem.lower()
    parts = stem.rsplit("-", 1)
    match = re.search(rf"-({_PRO_TIER.pattern})$", stem)
    if match:
        return _pro_tier(match[1]) or "未知"
    return parts[-1] if len(parts) == 2 and parts[-1] in _PLANS else "未知"


def _reported_plan(data: dict, fallback: str) -> str:
    raw = data.get("plan_type")
    if not isinstance(raw, str):
        return fallback
    name = raw.strip().lower()
    if name == "pro" and _pro_tier(fallback):
        return fallback
    return _pro_tier(name) or (name if name in _PLANS else fallback)


class CodexCollector:
    def __init__(
        self,
        snapshot_path: Path,
        cache_seconds: int = CACHE_SECONDS,
        *,
        auth_dir: str | Path = "",
        proxy_url: str | None = None,
        codex_home: str = "~/.codex",
        weekly_multipliers: QuotaMultipliers | None = None,
        offline_only: bool = False,
    ):
        self.snapshot_path = snapshot_path
        self.cache_seconds = cache_seconds
        raw_auth = str(auth_dir or "").strip()
        self.offline_only = offline_only
        self.auth_error = False
        try:
            self.auth_dir = Path(raw_auth).expanduser() if raw_auth and not offline_only else AUTH_DIR
        except (RuntimeError, OSError, ValueError):
            self.auth_error = True
            self.auth_dir = None
        raw_proxy = str(proxy_url or "").strip()
        self.proxy_url = raw_proxy or PROXY_URL
        self.codex_home = str(codex_home or "~/.codex").strip() or "~/.codex"
        self.weekly_multipliers = weekly_multipliers
        self._cache: tuple[float, tuple[CodexAccount, ...]] | None = None
        self._lock = asyncio.Lock()
        self.active_accounts: set[str] | None = None
        self.inventory_complete = False
        self._cached_inventory = None
        self._expired_response = False

    def _auth_paths(self):
        if self.offline_only or self.auth_dir is None:
            return None
        try:
            return sorted(p for p in self.auth_dir.iterdir() if p.match("codex-*.json"))
        except (OSError, ValueError):
            return None

    def configured_accounts(self) -> set[str] | None:
        paths = self._auth_paths()
        self.inventory_complete = paths is not None
        if paths is None:
            return None
        keys = set()
        for path in paths:
            account = _object(path).get("account_id")
            if not isinstance(account, str) or not account.strip():
                # 不完整的目录扫描不能证明其他账号已删除，已确认的账号仍可正常推送。
                self.inventory_complete = False
                continue
            keys.add("account-" + sha256(account.strip().encode()).hexdigest()[:24])
        return keys

    async def _fetch_one(self, session: aiohttp.ClientSession, path: Path) -> CodexAccount:
        key = sha256(path.name.casefold().encode()).hexdigest()[:24]
        plan = _plan_from_filename(path)
        weekly_key = None

        def result(windows: dict, message: str = "", observed_at: float | None = None):
            ts = time.time() if observed_at is None else observed_at
            multiplier = self.weekly_multipliers.at(plan, ts) if self.weekly_multipliers else None
            return CodexAccount(key, plan, windows, ts, message, weekly_key, multiplier)

        auth = _object(path)
        token, account = auth.get("access_token"), auth.get("account_id")
        if not all(isinstance(v, str) and v.strip() for v in (token, account)):
            return result({}, "缺少账号字段")
        weekly_key = "account-" + sha256(account.strip().encode()).hexdigest()[:24]
        headers = {"Authorization": f"Bearer {token}", "ChatGPT-Account-Id": account,
                   "Accept": "application/json"}
        try:
            async with session.get(USAGE_URL, headers=headers, proxy=self.proxy_url,
                                   allow_redirects=False) as response:
                if response.status != 200:
                    return result({}, f"HTTP {response.status}")
                data = await response.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            return result({}, f"查询失败（{type(exc).__name__}）")
        observed_at = time.time()
        if isinstance(data, dict):
            plan = _reported_plan(data, plan)
        windows = _usage_windows(data, observed_at) if isinstance(data, dict) else {}
        return result(windows, "" if windows else "响应未包含额度窗口", observed_at)

    async def _collect_offline_fallback(self, reason: str = "") -> CodexAccount | None:
        """API 不可用或未配置 auth 目录时，回退读取本地 ~/.codex/sessions 会话日志。"""
        try:
            samples = await collect_codex_offline(self.codex_home)
        except (SourceUnavailable, Exception):
            return None
        if not samples:
            return None
        windows = {}
        observed_at = max(s.ts for s in samples)
        expired = False
        for s in samples:
            if s.window in WINDOWS:
                if s.resets_at and s.resets_at <= time.time():
                    expired = True
                    continue
                windows[s.window] = {
                    "used_percent": s.used_pct,
                    "seconds": s.window_sec,
                    "reset_at": s.resets_at,
                }
        if not windows and not expired:
            return None
        prefix = f"{reason}，已" if reason else ""
        msg = f"ℹ️ {prefix}回退至本地 Codex 会话日志（仅反映最近一次使用时的额度）"
        if expired:
            msg += "。已过期的窗口当前额度未知"
        return CodexAccount("local-session", "本地会话", windows, observed_at, msg)

    async def _fetch_accounts(self, *, online_only=False) -> tuple[CodexAccount, ...]:
        paths = self._auth_paths()
        self.inventory_complete = paths is not None
        if not paths:
            self.active_accounts = None if paths is None else set()
            if online_only:
                return ()
            fallback = await self._collect_offline_fallback()
            return (fallback,) if fallback else ()
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            accounts = tuple(await asyncio.gather(*(self._fetch_one(session, path) for path in paths)))
        current_accounts = self._current(accounts, time.time())
        self._expired_response = current_accounts != accounts
        accounts = current_accounts
        # 同一在线账户可能在换套餐时同时存在新旧认证文件。
        by_key: dict[str, CodexAccount] = {}
        observed_plans: dict[str, set[str]] = {}
        for account in accounts:
            key = account.weekly_account_key or account.key
            if account.windows:
                observed_plans.setdefault(key, set()).add(account.plan)
            current = by_key.get(key)
            if current is None or (bool(account.windows), account.observed_at) > (
                bool(current.windows), current.observed_at
            ):
                by_key[key] = account
        accounts = tuple(
            replace(account, plan="未知", weekly_multiplier=None)
            if len(observed_plans.get(key, ())) > 1 else account
            for key, account in by_key.items()
        )
        self.inventory_complete = all(a.weekly_account_key for a in accounts)
        self.active_accounts = {a.weekly_account_key for a in accounts if a.weekly_account_key}
        if online_only or any(a.windows for a in accounts):
            return accounts
        # 所有在线账号均未拿到有效额度窗口时，尝试离线会话日志兜底
        fallback = await self._collect_offline_fallback("在线查询未获取到额度")
        return (fallback,) if fallback else accounts

    @staticmethod
    def _current(accounts, now):
        result = []
        for account in accounts:
            windows = {name: raw for name, raw in account.windows.items()
                       if not raw.get("reset_at") or raw["reset_at"] > now}
            if len(windows) != len(account.windows):
                account = replace(account, windows=windows, message=(
                    account.message + " 已到期窗口的当前额度未知，请稍后刷新。").strip())
            result.append(account)
        return tuple(result)

    async def collect(self, force: bool = False, *, online_only=False) -> CodexSnapshot:
        async with self._lock:
            if online_only:
                accounts = await self._fetch_accounts(online_only=True)
                self._cache = None
                return CodexSnapshot(self._current(accounts, time.time()), {})
            # 缓存复用前核对账号，认证文件同名换号时不能泄露上一账号余额。
            inventory = self.configured_accounts()
            if (force or self._cache is None or time.monotonic() >= self._cache[0]
                    or inventory != self._cached_inventory or (inventory is not None and not self.inventory_complete)):
                self._expired_response = False
                accounts = await self._fetch_accounts()
                self._cached_inventory = inventory
                now = time.time()
                # 一次重新拉取后服务端仍返回旧周期时，短暂缓存“未知”，避免每条指令都请求全部账号。
                ttl = min(self.cache_seconds, 30) if self._expired_response else self.cache_seconds
                for account in accounts:
                    for raw in account.windows.values():
                        deadline = raw.get("reset_at")
                        if deadline:
                            ttl = min(ttl, deadline - now if deadline > now else 30)
                self._cache = (time.monotonic() + ttl, self._current(accounts, now))
            accounts = self._current(self._cache[1], time.time())
        return CodexSnapshot(accounts, _image_windows(self.snapshot_path))
