import asyncio
import time
from datetime import timezone
from pathlib import Path

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

from .collectors import SourceUnavailable, collect_antigravity, collect_claude, collect_codex
from .report import build_analyses, render_chart, summary_text
from .store import Store

PLUGIN_NAME = "astrbot_plugin_ai_usage"


def _tz(name: str):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        return timezone.utc


@register(PLUGIN_NAME, "likey", "定时采集 Antigravity / Claude Code / Codex 剩余额度，/usage 出图", "0.1.0")
class UsagePlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.data_dir = Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.store = Store(self.data_dir / "usage.db")
        self.errors: dict[str, str] = {}
        self.skipped: dict[str, str] = {}  # 本机没有的数据源，不算错误
        self._lock = asyncio.Lock()
        self._task = asyncio.create_task(self._loop())

    # ------------------------------------------------------------ 采集

    def _collectors(self):
        c = self.config
        if c.get("enable_antigravity", True):
            yield "antigravity", lambda: collect_antigravity(
                c.get("agy_command", "agy -p /usage --output-format json"),
                c.get("agy_timeout", 90), str(self.data_dir),
                raw_log_dir=str(self.data_dir / "raw") if c.get("keep_raw_log", True) else None,
                raw_log_days=c.get("raw_log_days", 30))
        if c.get("enable_claude", False):
            yield "claude", lambda: collect_claude(c.get("claude_credentials_path", "~/.claude/.credentials.json"))
        if c.get("enable_codex", False):
            yield "codex", lambda: collect_codex(c.get("codex_home", "~/.codex"))

    async def collect_all(self, min_gap: float = 0):
        async with self._lock:
            now = time.time()
            for name, fn in self._collectors():
                if min_gap and now - self.store.last_ts(name) < min_gap:
                    continue
                try:
                    samples = await fn()
                    self.store.add(samples)
                    self.errors.pop(name, None)
                    self.skipped.pop(name, None)
                except SourceUnavailable as e:
                    if name not in self.skipped:  # 只在状态变化时记一次日志
                        logger.info(f"[usage] 跳过 {name}: {e}")
                    self.skipped[name] = str(e)
                    self.errors.pop(name, None)
                except Exception as e:  # 单个来源失败不影响其他
                    self.errors[name] = str(e)[:200]
                    logger.warning(f"[usage] {name} 采集失败: {e}")
            self.store.prune(self.config.get("retention_days", 8))

    async def _loop(self):
        await asyncio.sleep(5)
        while True:
            try:
                await self.collect_all()
            except Exception as e:
                logger.error(f"[usage] 定时采集异常: {e}")
            await asyncio.sleep(max(5, self.config.get("interval_minutes", 30)) * 60)

    # ------------------------------------------------------------ 指令

    def _allowed(self, event: AstrMessageEvent) -> bool:
        allowed = {str(u).strip() for u in self.config.get("allowed_users", []) or [] if str(u).strip()}
        if not allowed:  # 留空 = 所有人可用
            return True
        sender = str(event.get_sender_id())
        if sender not in allowed:
            logger.info(f"[usage] 用户 {sender} 不在允许列表中，已忽略")
            return False
        return True

    @filter.command("usage", alias={"额度", "quota"})
    async def usage(self, event: AstrMessageEvent):
        """查看 AI 工具剩余额度"""
        if not self._allowed(event):
            event.stop_event()
            msg = self.config.get("deny_message", "")
            if msg:
                yield event.plain_result(msg)
            return
        # 最近 3 分钟内采过就直接用，否则先刷新
        await self.collect_all(min_gap=180)
        now = time.time()
        tz = _tz(self.config.get("timezone", "Asia/Shanghai"))
        lookback = self.config.get("rate_lookback_hours", 3)
        series = self.store.since(now - 7 * 86400)
        analyses = build_analyses(series, now, lookback)
        chain = [Comp.Plain(summary_text(analyses, self.errors, now, tz, self.skipped))]
        try:
            path = await asyncio.to_thread(render_chart, series, now, tz, str(self.data_dir / "usage.png"), lookback)
            if path:
                chain.append(Comp.Image.fromFileSystem(path))
        except Exception as e:
            logger.error(f"[usage] 出图失败: {e}")
            chain.append(Comp.Plain(f"\n(出图失败：{e})"))
        yield event.chain_result(chain)

    async def terminate(self):
        self._task.cancel()
