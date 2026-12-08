"""AI 额度监控与查询插件。

/agy    反重力额度（可选附带 Claude Code 文字摘要），带图卡。
/qwen   千问 Token Plan 额度，带图卡；别名 qw/qwen额度。
/codex  Codex 5 小时、每周额度和生图窗口（支持本地会话离线兜底），带图卡。
"""
import asyncio
from collections.abc import Mapping
from dataclasses import replace
from hashlib import sha256
import time
from pathlib import Path

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

from . import agy_collectors, agy_report, codex_report, qwen_collectors, qwen_report
from .codex_collectors import CACHE_SECONDS, CodexCollector, CodexSnapshot
from .gate import check_permission, norm_qq
from .quota import QuotaMultipliers
from .store import Store

PLUGIN_NAME = "astrbot_plugin_ai_usage"


@register(
    PLUGIN_NAME,
    "likey",
    "AI 额度监控与查询：/agy（含 Claude Code）、/qwen、/codex",
    "1.1.1",
)
class UsagePlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.data_path = Path(get_astrbot_data_path())
        self.data_dir = self.data_path / "plugin_data" / PLUGIN_NAME
        self.data_dir.mkdir(parents=True, exist_ok=True)

        # 公共采样库（与 v0.1.0 保持同一文件名 usage.db，平滑延续历史数据）
        self.store = Store(self.data_dir / "usage.db")

        # Codex 采集器（在线 API 优先，失败/无配置时回退本地会话日志）
        self._codex = CodexCollector(
            self.data_dir / "codex_image_limit.json",
            cache_seconds=int(self._cfg("codex", "codex_cache_seconds", CACHE_SECONDS)),
            auth_dir=str(self._cfg("codex", "codex_auth_dir", "") or ""),
            proxy_url=str(self._cfg("codex", "codex_proxy_url", "") or ""),
            codex_home=str(self._cfg("codex", "codex_home", "~/.codex") or "~/.codex"),
            weekly_multipliers=self._weekly_multipliers("codex", "codex_weekly_multipliers", "plan"),
        )

        # 千问部分：结果缓存
        self._cache: tuple[float, dict] | None = None
        self._lock = asyncio.Lock()
        self._disabled_notified: set[str] = set()

        # 反重力 + Claude Code 部分：后台采集
        self._agy_errors: dict[str, str] = {}
        self._agy_skipped: dict[str, str] = {}
        self._agy_lock = asyncio.Lock()
        self._agy_account = str(self._cfg("antigravity", "agy_weekly_account", "") or "").strip()
        self._agy_weekly_suffix = (
            "@" + sha256(self._agy_account.encode()).hexdigest()[:24] if self._agy_account else ""
        )
        self._agy_multipliers = self._weekly_multipliers("antigravity", "agy_weekly_multipliers", "account")
        self._agy_weekly_collected = False
        self._agy_task: asyncio.Task | None = None
        if bool(self._cfg("antigravity", "agy_enable", False)) or bool(self._cfg("claude", "enable_claude", False)):
            self._agy_task = asyncio.create_task(self._agy_loop())

        # Codex 部分：后台采集
        self._codex_lock = asyncio.Lock()
        self._codex_card_lock = asyncio.Lock()
        self._codex_task: asyncio.Task | None = None
        if bool(self._cfg("codex", "codex_enable", False)) and bool(self._cfg("codex", "codex_auto_collect", True)):
            self._codex_task = asyncio.create_task(self._codex_loop())

        # 千问部分：后台定时采集（CLI 没有历史序列，曲线只能靠插件自己攒采样）
        self._qwen_task: asyncio.Task | None = None
        self._qwen_last_error = ""
        self._qwen_no_cli_logged = False
        if bool(self._cfg("qwen", "qwen_enable", False)) and bool(self._cfg("qwen", "qwen_auto_collect", True)):
            self._qwen_task = asyncio.create_task(self._qwen_loop())

    # ------------------------------------------------------------ 公共

    def _cfg(self, section: str, key: str, default=None):
        """优先读取分组配置 self.config[section][key]，兼容旧版扁平配置 self.config[key]。"""
        sec = self.config.get(section)
        if isinstance(sec, Mapping) and key in sec:
            return sec[key]
        return self.config.get(key, default)

    def _weekly_multipliers(self, section: str, key: str, identity: str) -> QuotaMultipliers | None:
        try:
            return QuotaMultipliers(str(self._cfg(section, key, "") or ""), identity)
        except (ValueError, OverflowError):
            logger.warning(f"[{section}] {key} 格式无效，周额度继续使用原始百分比")
            return None

    def _has_explicit_prefix(self, event: AstrMessageEvent) -> bool:
        """这次唤醒是不是「带指令前缀」或「@/引用」，而不是私聊里光秃秃一句裸词。"""
        try:
            msgs = event.get_messages() or []
        except Exception:
            return True
        for m in msgs:
            if type(m).__name__ in ("At", "AtAll", "Reply"):
                return True
        for m in msgs:
            if type(m).__name__ == "Plain":
                text = str(getattr(m, "text", "") or "").lstrip()
                return text[:1] in ("/", "／", "!")
        return False

    def _sender_ctx(self, event: AstrMessageEvent) -> tuple[str, bool]:
        try:
            sid = event.get_sender_id()
        except Exception:
            sid = ""
        try:
            is_private = not bool(event.get_group_id())
        except Exception:
            is_private = False
        return sid, is_private

    def _check_access(self, event: AstrMessageEvent) -> tuple[bool, str]:
        sid, is_private = self._sender_ctx(event)
        try:
            is_bot_admin = bool(event.is_admin())
        except Exception:
            is_bot_admin = False
        return check_permission(
            sid,
            is_private=is_private,
            source=str(self._cfg("access", "whitelist_source", "inherit") or "inherit"),
            data_path=self.data_path,
            whitelist_file=str(self._cfg("access", "whitelist_file", "") or ""),
            admin_ids=self._cfg("access", "admin_ids", []) or [],
            gate_enabled=bool(self._cfg("access", "gate_enabled", True)),
            is_bot_admin=is_bot_admin,
        )

    async def _deny(self, event: AstrMessageEvent, tag: str, reason: str) -> None:
        """白名单外：默认静默不回，并 stop_event 挡住后面的 LLM。"""
        event.stop_event()
        deny = str(self._cfg("access", "deny_message", "") or "")
        if deny:
            try:
                await event.send(event.plain_result(deny))
            except Exception as e:
                logger.warning(f"[{tag}] 拒绝提示发送失败: {e}")

    async def _notify_disabled_once(self, event: AstrMessageEvent, tag: str, msg: str) -> None:
        """模块未启用时仅首次提醒，后续静默忽略并 stop_event。"""
        event.stop_event()
        if tag in self._disabled_notified:
            return
        self._disabled_notified.add(tag)
        try:
            await event.send(event.plain_result(msg))
        except Exception as e:
            logger.warning(f"[{tag}] 未启用提示发送失败: {e}")

    # ------------------------------------------------------------ 千问 /qwen

    def _qwen_settings(self) -> dict:
        return {
            "estimate_cache_hit": self._cfg("qwen", "estimate_cache_hit", 0.93),
            "estimate_output_ratio": self._cfg("qwen", "estimate_output_ratio", 0.008),
            "estimate_model": self._cfg("qwen", "estimate_model", "qwen4-max"),
        }

    async def _qwen_result(self, force: bool = False) -> dict:
        ttl = max(0.0, float(self._cfg("qwen", "cache_seconds", 120) or 0))
        if not force and self._cache and time.time() - self._cache[0] < ttl:
            return self._cache[1]
        async with self._lock:
            if not force and self._cache and time.time() - self._cache[0] < ttl:
                return self._cache[1]
            configured = str(self._cfg("qwen", "qianwen_command", "") or "")
            cli = qwen_collectors.resolve_cli(configured)
            if not cli:
                logger.warning("[qwen] 没有找到 qianwen CLI，返回安装/登录指引")
                result = qwen_collectors.missing_cli_result(configured)
            else:
                try:
                    result = await qwen_collectors.collect(
                        cli,
                        timeout=float(self._cfg("qwen", "cli_timeout", 60) or 60),
                        period=str(self._cfg("qwen", "period", "month") or "month"),
                        node_dir=str(self._cfg("qwen", "node_dir", "") or ""),
                        model_id=str(self._cfg("qwen", "estimate_model", "qwen4-max") or "qwen4-max"),
                    )
                except Exception as e:
                    logger.error(f"[qwen] 采集异常: {e}")
                    result = qwen_collectors.missing_cli_result(configured)
                    result["missing_cli"] = False
                    result["errors"] = [f"查询失败：{qwen_collectors.scrub(str(e))}"]
            if result.get("ok"):
                self._cache = (time.time(), result)
            self._record_qwen_sample(result)
            return result

    def _record_qwen_sample(self, result: dict) -> None:
        try:
            sample = qwen_collectors.quota_sample(result)
            if not sample:
                return
            self.store.add([sample])
            self.store.prune(
                float(self._cfg("qwen", "qwen_retention_days", 45) or 45),
                providers=("qwen",),
            )
        except Exception as e:
            logger.warning(f"[qwen] 采样入库失败（不影响查询）: {e}")

    async def _qwen_collect_once(self, min_gap: float = 300) -> bool:
        if min_gap and time.time() - self.store.last_ts("qwen") < min_gap:
            logger.info("[qwen] 后台采集跳过：刚刚已经采过（去重）")
            return False

        configured = str(self._cfg("qwen", "qianwen_command", "") or "")
        if not qwen_collectors.resolve_cli(configured):
            if not self._qwen_no_cli_logged:
                logger.warning("[qwen] 后台采集暂停：没找到 qianwen CLI（装好并登录后自动恢复）")
                self._qwen_no_cli_logged = True
            return False
        self._qwen_no_cli_logged = False

        result = await self._qwen_result(force=True)
        ok = bool(result.get("ok") and result.get("plan"))
        if ok:
            if self._qwen_last_error:
                logger.info("[qwen] 后台采集恢复正常")
                self._qwen_last_error = ""
            series = self._qwen_series(time.time())
            logger.info(f"[qwen] 后台采样完成，本周期已有 {len(series)} 个点")
        else:
            reason = "；".join(result.get("errors") or []) or "没有拿到 Token Plan 数据"
            reason = qwen_collectors.scrub(reason)[:200]
            if reason != self._qwen_last_error:
                logger.warning(f"[qwen] 后台采集没成功（下轮按间隔自动重试）: {reason}")
                self._qwen_last_error = reason
        return ok

    async def _qwen_loop(self):
        await asyncio.sleep(25)
        while True:
            interval = max(5.0, float(self._cfg("qwen", "qwen_interval_minutes", 60) or 60))
            try:
                await self._qwen_collect_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"[qwen] 定时采集异常（下轮继续）: {e}")
            await asyncio.sleep(interval * 60)

    def _qwen_series(self, now: float) -> list:
        try:
            stored = self.store.since(0, providers=("qwen",))
        except Exception as e:
            logger.warning(f"[qwen] 读采样库失败，曲线先不画: {e}")
            return []
        return stored.get(("qwen", qwen_collectors.QWEN_WINDOW), [])

    @filter.command("qwen", alias={"qw", "qwen额度"}, priority=100)
    async def qwen(self, event: AstrMessageEvent):
        """查询千问 Token Plan 额度（白名单外静默忽略）"""
        if bool(self._cfg("general", "require_command_prefix", True)) and not self._has_explicit_prefix(event):
            try:
                logger.info(
                    "[qwen] 裸触发已忽略（无指令前缀，按普通消息处理）msg=%r sender=%s"
                    % (str(event.message_str or "")[:40], event.get_sender_id())
                )
            except Exception:
                pass
            return

        sid, is_private = self._sender_ctx(event)
        logger.info(
            "[qwen] 命中 msg=%r sender=%s private=%s"
            % (str(event.message_str or "")[:40], sid, is_private)
        )

        allowed, reason = self._check_access(event)
        if not allowed:
            logger.info(f"[qwen] /qwen 被忽略：sender={norm_qq(sid) or '?'} reason={reason}")
            await self._deny(event, "qwen", reason)
            return

        if not bool(self._cfg("qwen", "qwen_enable", False)):
            await self._notify_disabled_once(
                event, "qwen", "千问额度查询未启用（请在配置中开启 qwen_enable）。"
            )
            return
        self._disabled_notified.discard("qwen")

        arg = ""
        try:
            arg = str(event.message_str or "")
        except Exception:
            arg = ""
        force = any(k in arg.lower() for k in ("刷新", "refresh", "reload"))
        tz_name = str(self._cfg("general", "timezone", "Asia/Shanghai") or "Asia/Shanghai")

        result = await self._qwen_result(force=force)
        settings = self._qwen_settings()
        now = time.time()
        series = self._qwen_series(now) if result.get("plan") else []

        img_path = ""
        if bool(self._cfg("general", "enable_image_card", True)) and result.get("plan"):
            try:
                img_path = (
                    await asyncio.to_thread(
                        qwen_report.render_card,
                        result,
                        now,
                        tz_name,
                        str(self.data_dir / "qwen_card.png"),
                        settings,
                        series,
                    )
                    or ""
                )
            except Exception as e:
                logger.error(f"[qwen] 出图失败，只发文本: {e}")

        sent = False
        if img_path:
            compact_text = qwen_report.render(
                result, now, tz_name=tz_name, settings=settings, series=series, compact=True
            )
            try:
                await event.send(
                    event.chain_result([Comp.Plain(compact_text), Comp.Image.fromFileSystem(img_path)])
                )
                sent = True
            except Exception as e:
                logger.error(f"[qwen] 图文发送失败，退回纯文本: {e}")
        if not sent:
            text = qwen_report.render(
                result, now, tz_name=tz_name, settings=settings, series=series, compact=False
            )
            try:
                await event.send(event.plain_result(text))
            except Exception as e:
                logger.error(f"[qwen] 发送失败: {e}")
        event.stop_event()

    # ------------------------------------------------------------ 反重力 + Claude Code /agy

    def _agy_sources(self):
        if bool(self._cfg("antigravity", "agy_enable", False)):
            yield "antigravity", lambda: agy_collectors.collect_antigravity(
                self._cfg("antigravity", "agy_command", "agy -p /usage --output-format json"),
                float(self._cfg("antigravity", "agy_timeout", 90) or 90),
                str(self.data_dir),
                raw_log_dir=str(self.data_dir / "raw") if bool(self._cfg("antigravity", "keep_raw_log", True)) else None,
                raw_log_days=int(self._cfg("antigravity", "raw_log_days", 30) or 30),
            )
        if bool(self._cfg("claude", "enable_claude", False)):
            yield "claude", lambda: agy_collectors.collect_claude(
                str(self._cfg("claude", "claude_credentials_path", "~/.claude/.credentials.json") or "~/.claude/.credentials.json")
            )

    async def _agy_collect_all(self, min_gap: float = 0):
        async with self._agy_lock:
            now = time.time()
            for name, fn in self._agy_sources():
                try:
                    needs_account_sample = (
                        name == "antigravity" and self._agy_weekly_suffix and not self._agy_weekly_collected
                    )
                    if min_gap and not needs_account_sample and now - self.store.last_ts(name) < min_gap:
                        continue
                    samples = await fn()
                    if name == "antigravity" and self._agy_weekly_suffix:
                        samples = self._agy_weekly_samples(samples)
                    self.store.add(samples)
                    if name == "antigravity":
                        self._agy_weekly_collected = True
                    self._agy_errors.pop(name, None)
                    self._agy_skipped.pop(name, None)
                except agy_collectors.SourceUnavailable as e:
                    if name not in self._agy_skipped:
                        logger.info(f"[agy] 跳过 {name}: {e}")
                    self._agy_skipped[name] = str(e)
                    self._agy_errors.pop(name, None)
                except Exception as e:
                    self._agy_errors[name] = str(e)[:200]
                    logger.warning(f"[agy] {name} 采集失败: {e}")
            self.store.prune(
                float(self._cfg("antigravity", "agy_retention_days", 30) or 30),
                providers=("antigravity", "claude"),
            )

    def _agy_weekly_samples(self, samples: list[agy_collectors.Sample]) -> list[agy_collectors.Sample]:
        # 多个 Gemini 周额度桶无法确定是同一个共享池，保留原百分比。
        shared_pool = sum(s.window == "gemini:weekly" for s in samples) == 1
        out = []
        for sample in samples:
            if sample.window.endswith(":weekly"):
                multiplier = None
                if sample.window == "gemini:weekly" and shared_pool and self._agy_multipliers:
                    multiplier = self._agy_multipliers.at(self._agy_account, sample.ts)
                sample = replace(sample, window=sample.window + self._agy_weekly_suffix,
                                 quota_multiplier=multiplier)
            out.append(sample)
        return out

    def _agy_series(self) -> dict[tuple[str, str], list[agy_collectors.Sample]]:
        stored = self.store.since(0, providers=("antigravity", "claude"))
        out = {}
        for (provider, window), series in stored.items():
            base, sep, _ = window.partition("@")
            if provider == "antigravity" and base.endswith(":weekly"):
                if window != base + self._agy_weekly_suffix:
                    continue
                out[provider, base] = [replace(s, window=base) for s in series] if sep else series
            else:
                out[provider, window] = series
        return out

    async def _agy_loop(self):
        await asyncio.sleep(8)
        while True:
            interval = max(5.0, float(self._cfg("antigravity", "agy_interval_minutes", 30) or 30))
            try:
                await self._agy_collect_all()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"[agy] 定时采集异常: {e}")
            await asyncio.sleep(interval * 60)

    @filter.command("agy", priority=100)
    async def agy(self, event: AstrMessageEvent):
        """用 /agy 查询反重力额度（开启 enable_claude 时同时展示 Claude Code 摘要）。"""
        if bool(self._cfg("general", "require_command_prefix", True)) and not self._has_explicit_prefix(event):
            try:
                logger.info(
                    "[agy] 裸触发已忽略（无指令前缀，按普通消息处理）msg=%r sender=%s"
                    % (str(event.message_str or "")[:40], event.get_sender_id())
                )
            except Exception:
                pass
            return

        sid, is_private = self._sender_ctx(event)
        logger.info(
            "[agy] 命中 msg=%r sender=%s private=%s"
            % (str(event.message_str or "")[:40], sid, is_private)
        )

        allowed, reason = self._check_access(event)
        if not allowed:
            logger.info(f"[agy] /agy 被忽略：sender={norm_qq(sid) or '?'} reason={reason}")
            await self._deny(event, "agy", reason)
            return

        if not bool(self._cfg("antigravity", "agy_enable", False)) and not bool(self._cfg("claude", "enable_claude", False)):
            await self._notify_disabled_once(event, "agy", "反重力与 Claude Code 额度采集均未启用")
            return
        self._disabled_notified.discard("agy")

        await self._agy_collect_all(min_gap=180)
        now = time.time()
        tz = qwen_report._tz(str(self._cfg("general", "timezone", "Asia/Shanghai") or "Asia/Shanghai"))
        lookback = float(self._cfg("antigravity", "agy_rate_lookback_hours", 24) or 24)
        series = self._agy_series()
        analyses = agy_report.build_analyses(series, now, lookback)

        img_path = ""
        if bool(self._cfg("general", "enable_image_card", True)):
            try:
                img_path = (
                    await asyncio.to_thread(
                        agy_report.render_chart,
                        series,
                        now,
                        tz,
                        str(self.data_dir / "agy_card.png"),
                        lookback,
                    )
                    or ""
                )
            except Exception as e:
                logger.error(f"[agy] 出图失败，只发文本: {e}")

        sent = False
        if img_path:
            compact_text = agy_report.summary_text(
                analyses, self._agy_errors, now, tz, self._agy_skipped, compact=True
            )
            try:
                await event.send(
                    event.chain_result([Comp.Plain(compact_text), Comp.Image.fromFileSystem(img_path)])
                )
                sent = True
            except Exception as e:
                logger.error(f"[agy] 发送失败，退回纯文本: {e}")
        if not sent:
            full_text = agy_report.summary_text(
                analyses, self._agy_errors, now, tz, self._agy_skipped, compact=False
            )
            try:
                await event.send(event.plain_result(full_text))
            except Exception as e2:
                logger.error(f"[agy] 纯文本也发不出去: {e2}")
        event.stop_event()

    # ------------------------------------------------------------ Codex /codex

    def _codex_days(self) -> float:
        return max(1.0, float(self._cfg("codex", "codex_retention_days", 30) or 30))

    async def _codex_collect_once(self, force: bool = False) -> CodexSnapshot:
        async with self._codex_lock:
            snapshot = await self._codex.collect(force=force)
            samples = [sample for sample in snapshot.to_samples()
                       if sample.ts > self.store.last_ts(sample.provider, sample.window)]
            if samples:
                self.store.add(samples)
            self.store.prune(self._codex_days(), providers=("codex",))
            return snapshot

    async def _codex_loop(self):
        await asyncio.sleep(15)
        while True:
            interval = max(1.0, float(self._cfg("codex", "codex_interval_minutes", 30) or 30)) * 60
            try:
                await self._codex_collect_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[codex] 定时采集异常: {type(e).__name__}")
            await asyncio.sleep(interval)

    @filter.command("codex", alias={"cx", "codex额度"}, priority=100)
    async def codex(self, event: AstrMessageEvent):
        """查询 Codex 额度及生图窗口（在线查询不可用时自动回退本地会话日志）。"""
        if bool(self._cfg("general", "require_command_prefix", True)) and not self._has_explicit_prefix(event):
            return

        text = "Codex 额度暂时无法查询，请稍后发送 /codex 刷新。"
        try:
            sid, is_private = self._sender_ctx(event)
            force = any(arg in {"刷新", "refresh"} for arg in str(event.message_str or "").lower().split()[1:])
            logger.info(f"[codex] 命中 refresh={force} private={is_private}")
            allowed, reason = self._check_access(event)
            if not allowed:
                logger.info(f"[codex] 访问结果：{reason}")
                await self._deny(event, "codex", reason)
                return
            if not bool(self._cfg("codex", "codex_enable", False)):
                await self._notify_disabled_once(event, "codex", "Codex 额度采集未启用（codex_enable）。")
                return
            self._disabled_notified.discard("codex")
            snapshot = await self._codex_collect_once(force=force)
            now = time.time()
            tz = qwen_report._tz(str(self._cfg("general", "timezone", "Asia/Shanghai") or "Asia/Shanghai"))
            lookback = float(self._cfg("codex", "codex_rate_lookback_hours", 24) or 24)
            series = self.store.since(0, providers=("codex",))
            text = codex_report.summary_text(snapshot, series, now, tz, lookback, compact=False)
            if bool(self._cfg("general", "enable_image_card", True)):
                async with self._codex_card_lock:
                    try:
                        path = await asyncio.to_thread(
                            codex_report.render_chart, snapshot, series, now, tz,
                            self.data_dir / "codex_card.png", lookback,
                        )
                        if path:
                            compact_text = codex_report.summary_text(
                                snapshot, series, now, tz, lookback, compact=True
                            )
                            await event.send(event.chain_result([Comp.Plain(compact_text), Comp.Image.fromFileSystem(path)]))
                            return
                    except Exception as e:
                        logger.warning(f"[codex] 图卡生成或发送异常: {type(e).__name__}")
            await event.send(event.plain_result(text))
        except Exception as e:
            logger.warning(f"[codex] 命令处理异常: {type(e).__name__}")
            if text:
                try:
                    await event.send(event.plain_result(text))
                except Exception as send_exc:
                    logger.error(f"[codex] 文本发送异常: {type(send_exc).__name__}")
        finally:
            event.stop_event()

    async def terminate(self):
        for task in (self._agy_task, self._qwen_task, self._codex_task):
            if not task:
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.warning(f"[usage] 后台任务退出时异常（忽略）: {e}")
