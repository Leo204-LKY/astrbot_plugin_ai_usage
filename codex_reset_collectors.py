"""Public quota announcements. Confirmed resets and scheduled notices are distinct events."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone

import aiohttp

from .settings import PROVIDERS

PUBLIC_PROVIDERS = {
    "codex-resets.com": "codex",
    "claude-resets.com": "claude",
    "antigravity-resets.com": "antigravity",
}


def public_target_prefix(source: str) -> str:
    # Keep the original Codex subscription timestamps on upgrade.
    return "" if source == "codex-resets.com" else f"public:{source}:"


def quota_reset_source(provider: str, window: str, account: str = "") -> str:
    if provider == "antigravity":
        return f"{provider}:{window}:{account}"
    if provider == "codex":
        return window
    return f"{provider}:{window}{account}"


def _format_time(ts: float, tz) -> str:
    stamp = datetime.fromtimestamp(ts, tz)
    offset = stamp.strftime("%z")
    zone = "UTC"
    if offset and offset != "+0000":
        zone += f"{offset[0]}{int(offset[1:3])}"
        if offset[3:] != "00":
            zone += f":{offset[3:]}"
    return f"{stamp:%Y-%m-%d %H:%M} {zone}"


@dataclass(frozen=True)
class Reset:
    key: str
    announced: float
    kind: str
    url: str
    source: str
    effective: float | None = None
    window: str = ""
    plan: str = ""
    post_text: str = ""

    @property
    def scheduled(self) -> bool:
        return self.key.startswith("scheduled:")

    @property
    def scope(self) -> str:
        return " · ".join(filter(None, (self.plan, self.window)))

    @property
    def kind_label(self) -> str:
        return {"regular": "常规重置", "banked": "可累积重置"}.get(self.kind, self.kind)

    @property
    def platform(self) -> str:
        return PROVIDERS[PUBLIC_PROVIDERS[self.source]][2]

    def describe(self, tz) -> str:
        parts = [f"{self.platform} 重置公告", _format_time(self.announced, tz), self.kind_label, self.scope]
        return " · ".join(filter(None, parts)) + (f"\n{self.url}" if self.url else "")

    def notification(self, tz, *, can_query=True, post_mode="off", translation="") -> str:
        if self.source.startswith("qwen:monthly"):
            return f"🔄 千问 Token Plan · 月度额度已到重置时间\n{_format_time(self.announced, tz)}"
        if self.source.startswith("antigravity:"):
            label = "每周" if self.window == "weekly" else "5 小时"
            return (f"🔄 Antigravity · {label}额度已到重置时间\n"
                    f"{self.plan} · {_format_time(self.announced, tz)}")
        if self.source.startswith("claude:"):
            label = "7 天" if self.window == "weekly" else "5 小时"
            return f"🔄 Claude Code · {label}额度已到重置时间\n{_format_time(self.announced, tz)}"
        if self.source in ("weekly", "5h"):
            label = "每周" if self.source == "weekly" else "5 小时"
            count = f"（{self.plan} 个账号）" if self.plan else ""
            return f"🔄 Codex {label}额度已到预计重置时间{count}\n{_format_time(self.announced, tz)}"
        if self.scheduled:
            title = f"📅 {self.platform} 计划重置预告"
        elif self.kind == "banked":
            title = f"🎁 {self.platform} 平台公告 · 需手动使用"
        else:
            title = f"🔄 {self.platform} 平台公告 · 额度已重置"
        lines = [
            f"{title} · {self.kind_label}",
            f"发布：{_format_time(self.announced, tz)}",
        ]
        if self.scheduled:
            lines.append(f"预计最晚：{_format_time(self.effective, tz)}")
            lines.append("实际重置后将另行通知。")
        elif self.effective is not None and self.effective != self.announced:
            lines.append(f"生效：{_format_time(self.effective, tz)}")
        if self.scope:
            lines.append(f"适用范围：{self.scope}")
        if self.source:
            lines.append(f"来源：{self.source}")
        label = "站点摘要" if self.source == "claude-resets.com" else "X 推文"
        if post_mode == "zh" and translation:
            lines.extend(["", f"{label}（AI 翻译）：{translation}"])
        elif post_mode in ("en", "zh") and self.post_text:
            lines.extend(["", f"{label}（英文原文）：{self.post_text}"])
        if self.url:
            lines.append(f"原帖：{self.url}")
        if can_query:
            command = PROVIDERS[PUBLIC_PROVIDERS[self.source]][0]
            lines.extend(["", f"查询余额：/{command} 刷新"])
        return "\n".join(lines)


def _timestamp(value: str) -> float:
    if not isinstance(value, str):
        raise ValueError("Missing reset time")
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("Missing reset timezone")
    return stamp.timestamp()


def _parse_event(row: dict, *, scheduled: bool = False) -> Reset | None:
    source = row["source"]
    if row["reset_type"] not in ("regular", "banked"):
        return None
    match = re.fullmatch(r"https://(?:x|twitter)\.com/\w+/status/([0-9]+)", source.get("url") or "")
    if not match:
        return None
    announced = _timestamp(row["announced_at"])
    key = "x:" + match[1]
    effective = None
    if scheduled:
        if source["type"] != "x_post" or row["status"] != "scheduled":
            return None
        effective = _timestamp(row["scheduled_for"])
        if effective <= announced:
            raise ValueError("Invalid scheduled reset time")
        key = "scheduled:" + key
    elif source["type"] == "observed":
        # A reset observed later can link back to the original announcement.
        key = "observed:" + key
    elif source["type"] != "x_post" or row.get("status") == "scheduled":
        return None
    text = row.get("text") if source["type"] == "x_post" else None
    return Reset(key, announced, row["reset_type"], source["url"], "codex-resets.com", effective,
                 post_text=text.strip() if isinstance(text, str) else "")


def parse_resets(payload: dict) -> list[Reset]:
    events = [event for row in payload["data"] if (event := _parse_event(row))]
    if not events:
        raise ValueError("No recognized reset posts")
    return events


def parse_status(payload: dict) -> list[Reset]:
    data = payload["data"]
    events = []
    if data.get("latest_reset"):
        latest = _parse_event(data["latest_reset"])
        if latest:
            events.append(latest)
    if data["scheduled_reset"]:
        plan = _parse_event(data["scheduled_reset"], scheduled=True)
        if plan:
            events.append(plan)
    return events


async def _fetch(url: str) -> dict:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
        async with session.get(url) as response:
            response.raise_for_status()
            return await response.json()


async def fetch_resets() -> list[Reset]:
    return parse_resets(await _fetch("https://codex-resets.com/api/v1/resets"))


async def fetch_status() -> list[Reset]:
    return parse_status(await _fetch("https://codex-resets.com/api/v1/status"))


def _public_event(row: dict, source: str) -> Reset | None:
    url = row.get("url")
    if not isinstance(url, str):
        return None
    match = re.fullmatch(r"https://(?:x|twitter)\.com/\w+/status/([0-9]+)", url)
    if not match:
        return None
    if source == "claude-resets.com":
        if row.get("kind") != "reset" or row.get("verification") == "provisional":
            return None
        kind = row.get("resetType", "regular")
        date, text = row.get("date"), row.get("note")
        scope = row.get("scope") if isinstance(row.get("scope"), str) else ""
        scope = {"all": "全部用户", "affected users": "受影响用户"}.get(scope, scope)
        if kind == "banked" and row.get("usableUntil"):
            deadline = _format_time(_timestamp(row["usableUntil"]), timezone.utc)
            scope = f"{scope or '以原帖为准'} · 使用截止 {deadline}"
    else:
        kind = row.get("type")
        date, text = row.get("timestamp"), row.get("quoteText")
        models = row.get("models")
        scope = "、".join(m for m in models if isinstance(m, str)) if isinstance(models, list) else ""
    if kind not in ("regular", "banked"):
        return None
    return Reset(f"{source}:x:{match[1]}", _timestamp(date), kind, url, source, plan=scope,
                 post_text=text.strip() if isinstance(text, str) else "")


def _public_history(rows, source: str, provisional=()) -> list[Reset]:
    events = []
    for row in rows:
        if not isinstance(row, dict) or row.get("id") in provisional:
            continue
        try:
            event = _public_event(row, source)
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        if event:
            events.append(event)
    if not events:
        raise ValueError(f"No recognized resets from {source}")
    return events


def parse_claude_resets(payload: dict) -> list[Reset]:
    provisional = payload.get("meta", {}).get("provisionalEventIds") or []
    return _public_history(payload["providers"]["claude"]["events"], "claude-resets.com", provisional)


def parse_agy_resets(payload: dict) -> list[Reset]:
    return _public_history(payload["resets"], "antigravity-resets.com")


async def fetch_claude_resets() -> list[Reset]:
    return parse_claude_resets(await _fetch("https://claude-resets.com/api/resets"))


async def fetch_agy_resets() -> list[Reset]:
    return parse_agy_resets(await _fetch("https://antigravity-resets.com/api/v1/resets"))


SOURCES = {
    "codex-resets.com": fetch_resets,
    "claude-resets.com": fetch_claude_resets,
    "antigravity-resets.com": fetch_agy_resets,
}
