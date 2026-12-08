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

from .agy_collectors import Sample, SourceUnavailable, collect_codex as collect_codex_offline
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
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _window(percent, seconds, reset_at, reset_after, observed_at):
    used = _number(percent)
    reset = _number(reset_at)
    after = _number(reset_after)
    if reset is None and after is not None and observed_at is not None:
        reset = observed_at + after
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
        key = self.weekly_account_key if window == "weekly" else None
        multiplier = self.weekly_multiplier if key is not None else None
        return Sample("codex", f"{key or self.key}:{window}", f"{self.plan} · {label}",
                      raw["used_percent"], raw["reset_at"], seconds, self.observed_at, multiplier)


@dataclass(frozen=True)
class CodexSnapshot:
    accounts: tuple[CodexAccount, ...]
    images: dict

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
    ):
        self.snapshot_path = snapshot_path
        self.cache_seconds = cache_seconds
        raw_auth = str(auth_dir or "").strip()
        self.auth_dir = Path(raw_auth).expanduser() if raw_auth else AUTH_DIR
        raw_proxy = str(proxy_url or "").strip()
        self.proxy_url = raw_proxy or PROXY_URL
        self.codex_home = str(codex_home or "~/.codex").strip() or "~/.codex"
        self.weekly_multipliers = weekly_multipliers
        self._cache: tuple[float, tuple[CodexAccount, ...]] | None = None
        self._lock = asyncio.Lock()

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
        for s in samples:
            if s.window in WINDOWS:
                windows[s.window] = {
                    "used_percent": s.used_pct,
                    "seconds": s.window_sec,
                    "reset_at": s.resets_at,
                }
        if not windows:
            return None
        prefix = f"{reason}，已" if reason else ""
        msg = f"ℹ️ {prefix}回退至本地 Codex 会话日志（仅反映最近一次使用时的额度）"
        return CodexAccount("local-session", "本地会话", windows, observed_at, msg)

    async def _fetch_accounts(self) -> tuple[CodexAccount, ...]:
        paths = sorted(self.auth_dir.glob("codex-*.json")) if self.auth_dir.exists() else []
        if not paths:
            fallback = await self._collect_offline_fallback()
            return (fallback,) if fallback else ()
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            accounts = tuple(await asyncio.gather(*(self._fetch_one(session, path) for path in paths)))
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
        if any(a.windows for a in accounts):
            return accounts
        # 所有在线账号均未拿到有效额度窗口时，尝试离线会话日志兜底
        fallback = await self._collect_offline_fallback("在线查询未获取到额度")
        return (fallback,) if fallback else accounts

    async def collect(self, force: bool = False) -> CodexSnapshot:
        async with self._lock:
            if force or self._cache is None or time.monotonic() >= self._cache[0]:
                accounts = await self._fetch_accounts()
                self._cache = (time.monotonic() + self.cache_seconds, accounts)
            accounts = self._cache[1]
        return CodexSnapshot(accounts, _image_windows(self.snapshot_path))
