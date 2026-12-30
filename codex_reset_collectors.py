"""Public Codex announcements. Confirmed resets and scheduled notices are distinct events."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser

import aiohttp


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
    def post_id(self) -> str:
        key = self.key.removeprefix("scheduled:")
        return key[2:] if key.startswith("x:") else ""

    @property
    def scope(self) -> str:
        return " · ".join(filter(None, (self.plan, self.window)))

    @property
    def kind_label(self) -> str:
        return {"regular": "常规重置", "banked": "可累积重置"}.get(self.kind, self.kind)

    def describe(self, tz) -> str:
        parts = ["Codex 重置公告", _format_time(self.announced, tz), self.kind_label, self.scope]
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
        title = "📅 Codex 计划重置预告" if self.scheduled else "🔄 Codex 平台公告 · 额度已重置"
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
        if post_mode == "zh" and translation:
            lines.extend(["", f"X 推文（中文翻译）：{translation}"])
        elif post_mode in ("en", "zh") and self.post_text:
            lines.extend(["", f"X 推文（英文原文）：{self.post_text}"])
        if self.url:
            lines.append(f"原帖：{self.url}")
        if can_query:
            lines.extend(["", "查询余额：/codex 刷新"])
        return "\n".join(lines)


def _timestamp(value: str) -> float:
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


class _TranslationParser(HTMLParser):
    """中文版历史列表按推文 ID 匹配，跳过 observed 等站点记录。"""

    def __init__(self):
        super().__init__()
        self.posts: dict[str, str] = {}
        self._post_id = ""
        self._parts = None

    def handle_starttag(self, tag, attrs):
        if tag == "li":
            self._post_id = dict(attrs).get("data-tweet-id") or ""
            self._parts = None
        elif tag == "p" and self._post_id.isdecimal() and dict(attrs).get("data-role") == "tweet-display-text":
            self._parts = []
        elif tag == "br" and self._parts is not None:
            self._parts.append("\n")

    def handle_data(self, data):
        if self._parts is not None:
            self._parts.append(data)

    def handle_endtag(self, tag):
        if tag == "li":
            self._post_id = ""
            self._parts = None
        elif tag == "p" and self._parts is not None:
            text = "".join(self._parts).strip()
            if re.search(r"[一-鿿]", text):
                self.posts[self._post_id] = text
            self._parts = None


async def fetch_translations() -> dict[str, str]:
    parser = _TranslationParser()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
        async with session.get("https://codex-resets.com/zh-CN") as response:
            response.raise_for_status()
            parser.feed(await response.text())
            parser.close()
    return parser.posts


async def _fetch(endpoint: str) -> dict:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
        async with session.get(f"https://codex-resets.com/api/v1/{endpoint}") as response:
            response.raise_for_status()
            return await response.json()


async def fetch_resets() -> list[Reset]:
    return parse_resets(await _fetch("resets"))


async def fetch_status() -> list[Reset]:
    return parse_status(await _fetch("status"))


SOURCES = {"codex-resets.com": fetch_resets}
