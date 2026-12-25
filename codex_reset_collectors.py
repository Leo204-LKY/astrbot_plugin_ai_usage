"""Public Codex announcements. Source adapters return confirmed posts newest first."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

import aiohttp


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

    @property
    def scope(self) -> str:
        return " · ".join(filter(None, (self.plan, self.window)))

    @property
    def kind_label(self) -> str:
        return {"regular": "常规重置", "banked": "可累积重置"}.get(self.kind, self.kind)

    def describe(self, tz) -> str:
        parts = ["Codex 重置公告", _format_time(self.announced, tz), self.kind_label, self.scope]
        return " · ".join(filter(None, parts)) + (f"\n{self.url}" if self.url else "")

    def notification(self, tz) -> str:
        if self.source in ("weekly", "5h"):
            label = "每周" if self.source == "weekly" else "5 小时"
            return f"🔄 Codex {label}额度已重置\n重置：{_format_time(self.announced, tz)}"
        lines = [
            " · ".join(filter(None, ("🔄 Codex 额度已重置", self.kind_label))),
            f"发布：{_format_time(self.announced, tz)}",
        ]
        if self.effective is not None and self.effective != self.announced:
            lines.append(f"生效：{_format_time(self.effective, tz)}")
        if self.scope:
            lines.append(f"适用范围：{self.scope}")
        if self.source:
            lines.append(f"来源：{self.source}")
        if self.url:
            lines.append(f"原帖：{self.url}")
        lines.extend(["", "查询余额：/codex 刷新"])
        return "\n".join(lines)


def parse_resets(payload: dict) -> list[Reset]:
    events = []
    for row in payload["data"]:
        source = row["source"]
        if source["type"] != "x_post" or row["reset_type"] not in ("regular", "banked"):
            continue
        match = re.fullmatch(r"https://(?:x|twitter)\.com/\w+/status/([0-9]+)", source["url"])
        if not match:
            continue
        stamp = datetime.fromisoformat(row["announced_at"].replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError("Missing announcement timezone")
        events.append(Reset("x:" + match[1], stamp.timestamp(), row["reset_type"],
                            source["url"], "codex-resets.com"))
    if not events:
        raise ValueError("No recognized reset posts")
    return events


async def fetch_resets() -> list[Reset]:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
        async with session.get("https://codex-resets.com/api/v1/resets") as response:
            response.raise_for_status()
            return parse_resets(await response.json())


# Adapters must share canonical post keys for cross-source deduplication.
SOURCES = {"codex-resets.com": fetch_resets}
