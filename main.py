"""AI 额度监控与查询插件。

/agy    反重力额度，带图卡。
/claude Claude Code 额度，带图卡。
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

from . import (
    agy_collectors,
    agy_family,
    agy_report,
    claude_collectors,
    claude_report,
    codex_report,
    qwen_collectors,
    qwen_report,
)
from .codex_collectors import CACHE_SECONDS, CodexCollector, CodexSnapshot
from .gate import check_permission, norm_qq
from .quota import QuotaMultipliers
from .store import Store

PLUGIN_NAME = "astrbot_plugin_ai_usage"


@register(
    PLUGIN_NAME,
    "likey",
    "AI 额度监控与查询：/agy（支持家庭共享池）、/claude、/qwen、/codex",
    "1.3.0",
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

        # Antigravity 和 Claude Code 各自采集并记录状态。
        self._quota_errors: dict[str, str] = {}
        self._quota_skipped: dict[str, str] = {}
        self._quota_locks = {"antigravity": asyncio.Lock(), "claude": asyncio.Lock()}
        self._quota_card_lock = asyncio.Lock()
        self._agy_account = str(self._cfg("antigravity", "agy_weekly_account", "") or "").strip()
        self._agy_weekly_suffix = (
            "@" + sha256(self._agy_account.encode()).hexdigest()[:24] if self._agy_account else ""
        )
        self._agy_multipliers = self._weekly_multipliers("antigravity", "agy_weekly_multipliers", "account")
        self._agy_weekly_collected = False
        self._agy_family_cfg, family_warnings = agy_family.FamilyConfig.from_raw(
            enabled=bool(self._cfg("antigravity", "agy_family_enable", False)),
            relay_url=str(self._cfg("antigravity", "agy_family_relay_url", "") or ""),
            relay_key=str(self._cfg("antigravity", "agy_family_relay_key", "") or ""),
            proxy_url=str(self._cfg("antigravity", "agy_family_relay_proxy", "") or ""),
            aliases_json=str(self._cfg("antigravity", "agy_family_aliases", "") or ""),
            colors_json=str(self._cfg("antigravity", "agy_family_colors", "") or ""),
            token_weights_json=str(self._cfg("antigravity", "agy_family_token_weights", "") or ""),
            sync_lag_minutes=float(self._cfg("antigravity", "agy_family_sync_lag_minutes", 45) or 45),
        )
        for w in family_warnings:
            logger.warning(f"[agy] {w}")
        if self._agy_family_cfg.enabled and not self._agy_family_cfg.is_active:
            logger.warning("[agy] 已开启 agy_family_enable，但 agy_family_relay_url 或 agy_family_relay_key 为空")
        self._agy_relay = agy_family.RelayClient(self._agy_family_cfg)
        self._agy_task: asyncio.Task | None = None
        if bool(self._cfg("antigravity", "agy_enable", False)):
            self._agy_task = asyncio.create_task(self._quota_loop("antigravity", "agy"))
        self._claude_task: asyncio.Task | None = None
        if bool(self._cfg("claude", "enable_claude", False)):
            self._claude_task = asyncio.create_task(self._quota_loop("claude", "claude"))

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

    # ------------------------------------------------------------ Antigravity /agy 与 Claude Code /claude

    async def _collect_agy(self) -> list[agy_collectors.Sample]:
        samples = await agy_collectors.collect_antigravity(
            self._cfg("antigravity", "agy_command", "agy -p /usage --output-format json"),
            float(self._cfg("antigravity", "agy_timeout", 90) or 90),
            str(self.data_dir),
            raw_log_dir=str(self.data_dir / "raw") if bool(self._cfg("antigravity", "keep_raw_log", True)) else None,
            raw_log_days=int(self._cfg("antigravity", "raw_log_days", 30) or 30),
        )
        return self._agy_weekly_samples(samples) if self._agy_weekly_suffix else samples

    async def _collect_claude(self) -> list[agy_collectors.Sample]:
        default = "~/.claude/.credentials.json"
        path = str(self._cfg("claude", "claude_credentials_path", default) or default)
        return await claude_collectors.collect_claude(path)

    async def _collect_quota(self, provider: str, command: str, min_gap: float = 0):
        async with self._quota_locks[provider]:
            is_agy = provider == "antigravity"
            needs_account_sample = is_agy and self._agy_weekly_suffix and not self._agy_weekly_collected
            if min_gap and not needs_account_sample and time.time() - self.store.last_ts(provider) < min_gap:
                return
            try:
                collect = self._collect_agy if is_agy else self._collect_claude
                self.store.add(await collect())
                if is_agy:
                    self._agy_weekly_collected = True
                self._quota_errors.pop(provider, None)
                self._quota_skipped.pop(provider, None)
            except agy_collectors.SourceUnavailable as e:
                if provider not in self._quota_skipped:
                    logger.info(f"[{command}] 跳过采集: {e}")
                self._quota_skipped[provider] = str(e)
                self._quota_errors.pop(provider, None)
            except Exception as e:
                self._quota_errors[provider] = str(e)[:200]
                self._quota_skipped.pop(provider, None)
                logger.warning(f"[{command}] 采集失败: {e}")
            self.store.prune(
                float(self._cfg(provider, f"{command}_retention_days", 30) or 30),
                providers=(provider,),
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
        stored = self.store.since(0, providers=("antigravity",))
        out = {}
        for (provider, window), series in stored.items():
            base, sep, _ = window.partition("@")
            if base.endswith(":weekly"):
                if window != base + self._agy_weekly_suffix:
                    continue
                out[provider, base] = [replace(s, window=base) for s in series] if sep else series
            else:
                out[provider, window] = series
        return out

    async def _quota_loop(self, provider: str, command: str):
        await asyncio.sleep(8)
        while True:
            interval = max(5.0, float(self._cfg(provider, f"{command}_interval_minutes", 30) or 30))
            try:
                await self._collect_quota(provider, command)
                if provider == "antigravity" and self._agy_family_cfg.is_active:
                    sync_res = await self._agy_relay.sync_to_store(self.store, min_gap=0)
                    if not sync_res.ok and sync_res.error:
                        logger.warning(f"[agy] 家庭中转定时同步异常: {sync_res.error}")
                    self.store.prune_family_events(
                        float(self._cfg("antigravity", "agy_retention_days", 30) or 30)
                    )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"[{command}] 定时采集异常: {e}")
            await asyncio.sleep(interval * 60)

    @filter.command("agy", priority=100)
    async def agy(self, event: AstrMessageEvent):
        """查询 Antigravity 额度（支持 `/agy 刷新` 与家庭模式 `/agy 成员`）。"""
        parts = [p.lower() for p in str(event.message_str or "").strip().split()[1:]]
        force = any(p in ("刷新", "refresh", "reload") for p in parts)
        members_view = any(p in ("成员", "members", "detail", "明细", "榜单") for p in parts)
        if members_view:
            await self._agy_members_command(event, force=force)
            return
        await self._quota_command(event, "agy", "antigravity", "agy_enable", "Antigravity", force=force)

    async def _agy_members_command(self, event: AstrMessageEvent, *, force: bool = False):
        if bool(self._cfg("general", "require_command_prefix", True)) and not self._has_explicit_prefix(event):
            return
        allowed, reason = self._check_access(event)
        if not allowed:
            await self._deny(event, "agy", reason)
            return
        if not bool(self._cfg("antigravity", "agy_enable", False)):
            await self._notify_disabled_once(event, "agy", "Antigravity 额度采集未启用（agy_enable）。")
            return
        self._disabled_notified.discard("agy")

        try:
            if not self._agy_family_cfg.enabled:
                await event.send(
                    event.plain_result(
                        "家庭共享池模式未启用。请在 WebUI 的 antigravity 分组中开启 agy_family_enable 并配置中转地址与密钥。"
                    )
                )
                return
            if not self._agy_family_cfg.is_active:
                await event.send(
                    event.plain_result(
                        "家庭共享池配置不完整，请检查 antigravity 分组中的 agy_family_relay_url 与 agy_family_relay_key。"
                    )
                )
                return

            await self._collect_quota("antigravity", "agy", min_gap=0 if force else 180)
            sync_res = await self._agy_relay.sync_to_store(self.store, min_gap=0 if force else 15)
            now = time.time()
            tz = qwen_report._tz(str(self._cfg("general", "timezone", "Asia/Shanghai") or "Asia/Shanghai"))
            series = self._agy_series()
            breakdowns = agy_family.build_family_breakdowns(self.store, series, self._agy_family_cfg, now)
            activity = agy_family.aggregate_member_activity(self.store, self._agy_family_cfg, now - 14 * 86400)
            text = agy_report.members_detail_text(
                breakdowns,
                activity,
                relay_error=sync_res.error if not sync_res.ok else "",
                last_sync_ts=sync_res.synced_at or self._agy_relay.last_sync_ts,
                now=now,
                tz=tz,
            )
            await event.send(event.plain_result(text))
        except Exception as e:
            logger.error(f"[agy] 成员明细查询失败: {e}")
        finally:
            event.stop_event()

    @filter.command("claude", priority=100)
    async def claude(self, event: AstrMessageEvent):
        """查询 Claude Code 额度。"""
        await self._quota_command(event, "claude", "claude", "enable_claude", "Claude Code")

    async def _quota_command(self, event: AstrMessageEvent, command: str, provider: str,
                             enable_key: str, name: str, *, force: bool = False):
        if bool(self._cfg("general", "require_command_prefix", True)) and not self._has_explicit_prefix(event):
            return
        allowed, reason = self._check_access(event)
        if not allowed:
            await self._deny(event, command, reason)
            return
        if not bool(self._cfg(provider, enable_key, False)):
            await self._notify_disabled_once(event, command, f"{name} 额度采集未启用（{enable_key}）。")
            return
        self._disabled_notified.discard(command)

        await self._collect_quota(provider, command, min_gap=0 if force else 180)
        now = time.time()
        tz = qwen_report._tz(str(self._cfg("general", "timezone", "Asia/Shanghai") or "Asia/Shanghai"))
        lookback = float(self._cfg(provider, f"{command}_rate_lookback_hours", 24) or 24)
        family_breakdowns = None
        relay_warning = ""
        if provider == "antigravity":
            report, series = agy_report, self._agy_series()
            if self._agy_family_cfg.is_active:
                sync_res = await self._agy_relay.sync_to_store(self.store, min_gap=0 if force else 15)
                if not sync_res.ok and sync_res.error:
                    relay_warning = sync_res.error
                family_breakdowns = agy_family.build_family_breakdowns(
                    self.store, series, self._agy_family_cfg, now
                )
        else:
            report, series = claude_report, self.store.since(0, providers=(provider,))
        analyses = report.build_analyses(series, now, lookback)
        error = self._quota_errors.get(provider, "")
        skipped = self._quota_skipped.get(provider, "")

        try:
            if bool(self._cfg("general", "enable_image_card", True)):
                async with self._quota_card_lock:
                    try:
                        if provider == "antigravity":
                            path = await asyncio.to_thread(
                                agy_report.render_chart, series, now, tz,
                                str(self.data_dir / f"{command}_card.png"), lookback,
                                family_breakdowns=family_breakdowns,
                            )
                        else:
                            path = await asyncio.to_thread(
                                report.render_chart, series, now, tz,
                                str(self.data_dir / f"{command}_card.png"), lookback,
                            )
                        if path:
                            if provider == "antigravity":
                                text = agy_report.summary_text(
                                    analyses, error, now, tz, skipped, compact=True,
                                    family_breakdowns=family_breakdowns, relay_warning=relay_warning,
                                )
                            else:
                                text = report.summary_text(analyses, error, now, tz, skipped, compact=True)
                            await event.send(event.chain_result([Comp.Plain(text), Comp.Image.fromFileSystem(path)]))
                            return
                    except Exception as e:
                        logger.warning(f"[{command}] 图卡生成或发送失败，退回纯文本: {e}")
            if provider == "antigravity":
                text = agy_report.summary_text(
                    analyses, error, now, tz, skipped,
                    family_breakdowns=family_breakdowns, relay_warning=relay_warning,
                )
            else:
                text = report.summary_text(analyses, error, now, tz, skipped)
            await event.send(event.plain_result(text))
        except Exception as e:
            logger.error(f"[{command}] 文本发送失败: {e}")
        finally:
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
        for task in (self._agy_task, self._claude_task, self._qwen_task, self._codex_task):
            if not task:
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.warning(f"[usage] 后台任务退出时异常（忽略）: {e}")
