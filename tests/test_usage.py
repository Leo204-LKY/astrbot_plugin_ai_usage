"""Run with python -m unittest discover -s tests from the repository root."""
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from astrbot_plugin_ai_usage import agy_collectors as agy, gate, pace, qwen_collectors as qw, qwen_report
from astrbot_plugin_ai_usage.store import Store
from astrbot_plugin_ai_usage.codex_reset_collectors import parse_resets, parse_status


class CollectorTests(unittest.TestCase):
    def test_duration(self):
        for text, seconds in [("1天11小时", 126000), ("3小时20分钟后重置", 12000),
                              ("3h20m", 12000), ("2 days 4 hours", 187200),
                              ("3h 20m", 12000), ("32MB", None)]:
            self.assertEqual(agy.parse_duration(text), seconds, text)
        self.assertIsNone(agy.parse_time(True))
        self.assertIsNone(agy.parse_time({"seconds": "bad"}))

    def test_agy_mixed_buckets(self):
        buckets = [{"remaining_fraction": v, "window": "weekly", "reset_time": "1天11小时"}
                   for v in (None, True, "bad", "nan", 0.1, 0.7)]
        buckets.extend([None, {"remaining_fraction": "1", "window": "5h"}])
        data = {"groups": [{"name": "Gemini", "buckets": buckets}]}
        text = json.dumps({"command": {"data": data}})
        for raw in [text, "log\n" + text + "\n{}"]:
            samples = agy.parse_agy_output(raw, 100)
            self.assertEqual([(s.window, s.used_pct) for s in samples],
                             [("gemini:weekly", 90), ("gemini:5h", 0)])
            self.assertEqual(samples[0].resets_at, 126100)
        self.assertEqual(agy.parse_antigravity_text("Gemini 150%")[0].used_pct, 0)
        self.assertEqual(agy.parse_agy_output('{"model":"Gemini","remainingFraction":0.5}')[0].used_pct, 50)

    def test_low_usage_and_rolling_idle(self):
        def sample(ts, reset, used=0.2, multiplier=None):
            return agy.Sample("codex", "weekly", "", used, reset, agy.WEEK, ts, multiplier)
        week = agy.WEEK
        self.assertFalse(pace.same_window(sample(500, week), sample(week+500, 2*week)))
        self.assertTrue(pace.same_window(sample(500, week), sample(800, week)))
        self.assertTrue(pace.same_window(sample(500, week+500), sample(900, week+900)))
        self.assertTrue(pace.same_window(sample(500, week, 20), sample(900, week, 18)))
        self.assertTrue(pace.same_window(sample(500, week, 20, 1), sample(900, week, 10, 2)))

    def test_retention(self):
        db = Store(":memory:")
        self.addCleanup(db.db.close)
        week = agy.WEEK
        db.add([agy.Sample("codex", "x:weekly", "", used, end, week, end-delta)
                for end in (week, 2*week, 3*week)
                for delta, used in [(200000, 10), (100000, 40)]])
        db.prune(1, now=3*week-500)
        kept = db.since(0)["codex", "x:weekly"]
        self.assertEqual([s.resets_at for s in kept], [2*week]*2 + [3*week]*2)

    def test_codex_legacy_and_partial_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            sessions = Path(tmp) / "sessions"
            sessions.mkdir()
            stamp = int(time.time()) - 60
            row = {"rate_limits": {"primary": {"used_percent": 0, "resets_in_seconds": 120}},
                   "padding": "长" * 30000}
            path = sessions / "legacy.jsonl"
            path.write_text(json.dumps(row, ensure_ascii=False) + '\n{"rate_limits":', encoding="utf-8")
            os.utime(path, (stamp, stamp))
            older = sessions / "touched.jsonl"
            older.write_text(json.dumps(dict(row, timestamp=stamp - 500)))
            for _ in range(2):
                sample, = agy._fetch_codex(tmp)
                self.assertEqual((sample.ts, sample.resets_at, sample.used_pct), (stamp, stamp+120, 0))

    def test_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "users.json"
            path.write_text(json.dumps({"admins": ["lark:ou_Abc"], "members": [
                {"qq": 98765}, {"id": "discord:123456789012345678"}]}))

            def allowed(uid, platform="aiocqhttp", private=False, source="custom", admin=False):
                return gate.check_permission(uid, private, data_path=tmp, whitelist_file=str(path),
                                             source=source, admin_ids="12345, 54321", platform=platform,
                                             is_bot_admin=admin)[0]

            self.assertTrue(allowed(12345, private=True))
            self.assertFalse(allowed("abc12345"))
            self.assertFalse(allowed("12345", "telegram"))
            self.assertFalse(allowed("12345", ""))
            self.assertTrue(allowed("ou_Abc", "lark", True))
            self.assertFalse(allowed("ou_abc", "lark"))
            self.assertTrue(allowed("123456789012345678", "discord"))
            self.assertTrue(allowed("98765"))
            self.assertFalse(allowed("98765", private=True))
            self.assertFalse(allowed("other", admin=True))
            self.assertTrue(allowed("other", source="inherit", admin=True))
            self.assertTrue(allowed("", source="off"))


def load_plugin(root):
    # Only replace AstrBot's registration and event interfaces. Use real plugin code and SQLite.
    modules = {name: ModuleType(name) for name in (
        "astrbot", "astrbot.api", "astrbot.api.event", "astrbot.api.message_components",
        "astrbot.api.star", "astrbot.core", "astrbot.core.utils", "astrbot.core.utils.astrbot_path")}
    api = modules["astrbot.api"]
    api.logger = Mock()
    api.AstrBotConfig = dict
    star = modules["astrbot.api.star"]
    star.Star = type("Star", (), {"__init__": lambda self, ctx: None})
    star.Context = object
    star.register = lambda *args: lambda cls: cls
    event = modules["astrbot.api.event"]
    event.AstrMessageEvent = object
    event.MessageChain = Mock
    event.filter = Mock()
    event.filter.command.return_value = lambda fn: fn
    modules["astrbot.core.utils.astrbot_path"].get_astrbot_data_path = lambda: root
    with patch.dict(sys.modules, modules):
        from astrbot_plugin_ai_usage.main import UsagePlugin
        return UsagePlugin


class CommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        plugin = load_plugin(self.root)
        self.bot = plugin(None, {"admin_ids": ["12345"], "general": {
            "enable_image_card": False, "require_command_prefix": False},
            "codex_home": tmp.name, "codex_auth_dir": str(self.root / "empty")})
        self.addCleanup(self.bot.store.db.close)
        self.bot.config.update(agy_enable=True, enable_claude=True, codex_enable=True,
                               qwen={"qwen_enable": True, "estimate_cache_hit": 0})
        self.event = Mock(message_str="/qwen", send=AsyncMock())
        self.event.get_sender_id.return_value = "12345"
        self.event.get_platform_name.return_value = "aiocqhttp"
        self.event.is_admin.return_value = False
        self.event.plain_result.side_effect = lambda text: text

    async def test_qwen_cache_and_refresh(self):
        async def fetch(cmd, args, *rest, **kwargs):
            if "status" in args:
                return {"individual": {"status": "active", "period": {"remainingDays": 0},
                                       "remainingDays": 10, "monthlyCredits": {"usedPct": 0}}}
            return {}
        with patch.object(qw, "resolve_cli", return_value="cli"), patch.object(qw, "fetch_json") as get:
            get.side_effect = [RuntimeError("/secret/path")]*3 + [{"model": "only-price"}]
            await self.bot.qwen(self.event)
            self.assertIsNone(self.bot._cache)
            self.assertNotIn("/secret", self.event.send.call_args.args[0])
            get.side_effect = fetch
            await self.bot.qwen(self.event)
            await self.bot.qwen(self.event)
            self.assertEqual(get.await_count, 8)
            self.event.message_str = "/qwen 刷新"
            await self.bot.qwen(self.event)
            self.assertEqual(get.await_count, 12)
            plan = self.bot._cache[1]["plan"]
            self.assertEqual(plan["period"]["remaining_days"], 0)
            self.assertEqual(plan["used_pct"], 0)
            self.assertEqual(qwen_report._settings(self.bot._qwen_settings())["cache_hit"], 0)

    async def test_qwen_monthly_reset_delivery(self):
        plugin = type(self.bot)
        group = "aiocqhttp:GroupMessage:42"
        private = "aiocqhttp:FriendMessage:23"
        now = int(time.time())
        with (
            patch(f"{plugin.__module__}.get_astrbot_data_path", return_value=self.root / "qwen-reset"),
            patch(f"{plugin.__module__}.time.time", return_value=now - 150),
            patch.object(plugin, "_reset_loop", new_callable=AsyncMock),
        ):
            bot = plugin(None, {"general": {"timezone": "Asia/Shanghai"}, "qwen": {
                "qwen_enable": True, "qwen_auto_collect": False, "qwen_monthly_reset_push": True,
                "qwen_reset_targets": [group, private, group],
            }})
        self.addCleanup(bot.store.db.close)
        self.addAsyncCleanup(bot.terminate)
        self.assertIsNotNone(bot._reset_task)
        bot.context = Mock(send_message=AsyncMock(return_value=True))

        deadline = datetime.fromtimestamp(now - 60, timezone.utc).isoformat()
        individual = {
            "status": "active", "period": {"end": deadline}, "monthlyCredits": {"usedPct": 30},
            "tiers": [{"windowType": "weekly", "resetAt": deadline}],
        }

        async def collect_at(stamp, status):
            async def fetch(_cmd, args, *rest, **kwargs):
                return status if "status" in args else {}

            with (
                patch(f"{plugin.__module__}.time.time", return_value=stamp),
                patch.object(qw, "resolve_cli", return_value="cli"),
                patch.object(qw, "fetch_json", side_effect=fetch),
            ):
                return await bot._qwen_result(force=True)

        result = await collect_at(now - 120, {"individual": individual})
        self.assertIsNone(result["monthly_reset_at"])
        self.assertIsNone(qw.cycle_window(result)[1])
        result = await collect_at(now - 100, {"individual": {
            **individual, "tiers": individual["tiers"] + [{"windowType": "MONTHLY", "resetAt": deadline}],
        }})
        self.assertEqual(result["monthly_reset_at"], now - 60)

        next_deadline = datetime.fromtimestamp(now + 60, timezone.utc).isoformat()
        result = await collect_at(now, {"individual": {
            **individual, "monthlyCredits": {"resetTime": next_deadline},
        }})
        self.assertEqual(result["monthly_reset_at"], now + 60)
        with patch(f"{plugin.__module__}.MessageChain") as chain:
            chain.return_value.message.side_effect = lambda message: message
            await bot._push_resets()
            await bot._push_resets()

        calls = bot.context.send_message.await_args_list
        self.assertCountEqual([call.args[0] for call in calls], [group, private])
        for call in calls:
            self.assertIn("千问 Token Plan · 月度额度已到重置时间", call.args[1])
            self.assertIn("UTC+8", call.args[1])
        self.assertEqual(bot.store.reset_events(0), [])

        team = {"team": {"status": "active", "monthlyCredits": {"resetTime": next_deadline}}}
        result = await collect_at(now + 10, team)
        self.assertIsNone(result["monthly_reset_at"])
        bot.store.queue_due_resets({"monthly"}, {group, private}, now + 90, provider="qwen")
        self.assertEqual(bot.store.pending_resets(), [])

    async def test_no_raw_errors(self):
        secret = "/secret/path eyJabc.def.ghi"
        with patch.object(qw, "run", return_value=(2, secret, secret)):
            result = await qw.collect("cli")
            text = qwen_report.render(result)
            self.assertIn("未登录", text)
            self.assertNotIn("/secret", text)
        self.assertNotIn("/secret", qwen_report.render({"missing_cli": True, "configured": secret}))
        self.assertNotIn("eyJ", qw.scrub(secret))
        for command in ("agy", "claude"):
            setattr(self.bot, "_collect_" + command, AsyncMock(side_effect=RuntimeError(secret)))
            await getattr(self.bot, command)(self.event)
            text = self.event.send.call_args.args[0]
            self.assertIn("采集失败", text)
            self.assertNotIn("/secret", text)

    async def test_denied(self):
        self.event.get_platform_name.return_value = "telegram"
        for command in ("qwen", "agy", "claude", "codex"):
            await getattr(self.bot, command)(self.event)
        self.event.send.assert_not_awaited()
        self.assertEqual(self.event.stop_event.call_count, 4)

    async def test_codex_offline(self):
        observed = int(time.time()) - 300
        row = {"timestamp": datetime.fromtimestamp(observed, timezone.utc).isoformat(),
               "payload": {"rate_limits": {"primary": {"used_percent": 5, "resets_in_seconds": 600},
                                           "secondary": {"used_percent": 50, "resets_in_seconds": 10}}}}
        sessions = self.root / "sessions"
        sessions.mkdir()
        (sessions / "test.jsonl").write_text(json.dumps(row) + "\n")
        self.event.message_str = "/codex 刷新"
        await self.bot.codex(self.event)
        await self.bot.codex(self.event)
        self.assertIn("本地会话", self.event.send.call_args.args[0])
        db = self.bot.store
        samples = db.since(0)
        one, = samples["codex", "local-session:5h"]
        self.assertEqual((one.ts, one.resets_at), (observed, observed+600))
        self.assertNotIn(("codex", "local-session:weekly"), samples)
        self.assertIn("当前额度未知", self.event.send.call_args.args[0])
        db.configure_watch({"source:5h", "target:codex:test"}, observed)
        db.queue_due_resets({"5h"}, {"test"}, observed+700)
        self.assertEqual(db.pending_resets(), [])

        db.add([agy.Sample("codex", "online:5h", "", 20, observed+600, agy.H5, observed)])
        db.queue_due_resets({"5h"}, {"test"}, observed+700)
        self.bot.context = Mock(send_message=AsyncMock(return_value=True))
        self.bot._reset_targets = {"test"}
        self.bot._reset_windows = {"5h"}
        self.bot._codex.configured_accounts = Mock(return_value={"online"})
        await self.bot._push_resets()
        await self.bot._push_resets()
        self.bot.context.send_message.assert_awaited_once()
        self.assertEqual(db.pending_resets(), [])

    async def test_old_summary_only(self):
        with patch.object(qw, "fetch_json", side_effect=[
            {"token_plan": {"totalCredits": 100, "remainingCredits": 0}},
            RuntimeError(), RuntimeError(), RuntimeError(),
        ]):
            result = await qw.collect("cli")
        self.assertTrue(result["ok"])
        self.assertEqual(result["plan"]["used_pct"], 100)

    async def test_codex_scheduled_then_confirmed(self):
        bot = self.bot
        module = type(bot).__module__
        source = "codex-resets.com"
        bot._announcements = "push"
        bot._announcement_targets = {"chat"}
        now = datetime(2026, 12, 26, tzinfo=timezone.utc).timestamp()
        bot.store.configure_watch({"source:" + source, "chat"}, now)
        previous = {"reset_type": "regular", "announced_at": "2026-12-25T22:49:48Z",
                    "source": {"type": "x_post", "url": "https://x.com/example/status/123"}}
        plan = dict(previous, status="scheduled", scheduled_for="2026-12-27T00:00:00Z")
        status = parse_status({"data": {"latest_reset": previous, "scheduled_reset": plan}})
        observed = dict(previous, announced_at="2026-12-27T00:05:00Z",
                        source=dict(previous["source"], type="observed"))
        confirmed = parse_status({"data": {"latest_reset": observed, "scheduled_reset": None}})
        self.assertEqual(confirmed, parse_resets({"data": [observed]}))
        bot.context = Mock(send_message=AsyncMock(return_value=True))
        with (
            patch(f"{module}.MessageChain") as chain,
            patch(f"{module}.time.time", return_value=now) as clock,
            patch(f"{module}.fetch_status", new=AsyncMock(side_effect=[status, status, status, confirmed, confirmed])),
            patch.dict(f"{module}.SOURCES", {source: AsyncMock(side_effect=[
                [status[0]], [status[0]], [status[0]], confirmed, confirmed,
            ])}),
            patch(f"{module}.asyncio.sleep", new=AsyncMock(side_effect=StopAsyncIteration)),
        ):
            chain.return_value.message.side_effect = lambda text: text
            for offset, count in [(0, 1), (60, 1), (86400, 1), (86800, 2), (86900, 2)]:
                clock.return_value = now + offset
                with self.assertRaises(StopAsyncIteration):
                    await bot._announcement_loop({source})
                await bot._push_resets()
                self.assertEqual(bot.context.send_message.await_count, count)
        preview, confirmation = [call.args[1] for call in bot.context.send_message.await_args_list]
        self.assertIn("计划重置预告", preview)
        self.assertIn("2026-12-27 08:00 UTC+8", preview)
        self.assertIn("额度已重置", confirmation)
        self.assertEqual(bot.store.reset_events(now), confirmed)
        self.assertEqual(len(bot.store.reset_events(0)), 2)

    async def test_codex_pending_plan_cancelled_or_expired(self):
        db = self.bot.store
        source = "codex-resets.com"
        now = time.time()
        db.configure_watch({"source:" + source, "chat"}, now - 10)
        plan = {"status": "scheduled", "reset_type": "regular",
                "announced_at": datetime.fromtimestamp(now - 5, timezone.utc).isoformat(),
                "scheduled_for": datetime.fromtimestamp(now + 600, timezone.utc).isoformat(),
                "source": {"type": "x_post", "url": "https://x.com/example/status/456"}}
        events = parse_status({"data": {"scheduled_reset": plan}})
        db.record_events(events, {"chat"}, now, status_source=source)
        self.bot._announcements = "push"
        self.bot._announcement_targets = {"chat"}
        self.bot.context = Mock(send_message=AsyncMock(return_value=False))
        await self.bot._push_resets()
        self.bot.context.send_message.assert_not_awaited()
        self.bot._verified_sources.add(source)
        await self.bot._push_resets()
        self.bot.context.send_message.assert_awaited_once()
        db.record_events(events, {"chat"}, now, status_source=source)
        self.assertEqual(db.pending_resets(), [("chat", events[0])])
        with patch("time.time", return_value=now + 601):
            self.assertEqual(db.pending_resets(), [])
        db.record_events([], {"chat"}, now, status_source=source)
        self.assertEqual(db.pending_resets(), [])
        self.assertEqual(db.reset_events(0), [])

    async def test_antigravity_reset_buckets(self):
        plugin = type(self.bot)
        target = "aiocqhttp:GroupMessage:42"
        now = int(time.time())
        with (
            patch(f"{plugin.__module__}.get_astrbot_data_path", return_value=self.root / "agy-reset"),
            patch(f"{plugin.__module__}.time.time", return_value=now - 120),
            patch.object(plugin, "_quota_loop", new_callable=AsyncMock),
            patch.object(plugin, "_reset_loop", new_callable=AsyncMock),
        ):
            bot = plugin(None, {"antigravity": {
                "agy_enable": True, "agy_weekly_reset_push": True, "agy_reset_targets": [target],
                "agy_weekly_account": "personal", "keep_raw_log": False,
            }})
        self.addCleanup(bot.store.db.close)
        self.addAsyncCleanup(bot.terminate)

        def bucket(identifier, deadline, window="weekly"):
            return {"id": identifier, "reset_time": deadline, "window": window, "remaining_fraction": 0.6}

        payload = json.dumps({"command": {"data": {"groups": [
            {"name": "Gemini", "buckets": [
                bucket("shared", now - 60), bucket("separate", now - 30),
                bucket("short", now - 50, "5h"), bucket("relative", "2h"),
            ]},
            {"name": "Claude+GPT", "buckets": [bucket("shared", now - 60)]},
        ]}}})
        with (
            patch.object(agy, "run_agy", new=AsyncMock(return_value=payload)),
            patch(f"{plugin.__module__}.time.time", return_value=now - 100),
        ):
            await bot._collect_quota("antigravity", "agy")

        chart = bot._agy_series()
        self.assertEqual(len(chart), 3)
        self.assertFalse(any(provider == "antigravity-reset" for provider, _ in chart))
        bot.store.queue_due_resets({"weekly"}, {target}, now, provider="antigravity", account=bot._agy_weekly_suffix)
        self.assertEqual(len(bot.store.pending_resets()), 3)
        self.assertEqual(bot.store.reset_events(0), [])

        bot.context = Mock(send_message=AsyncMock(return_value=True))
        with patch(f"{plugin.__module__}.MessageChain") as chain:
            chain.return_value.message.side_effect = lambda text: text
            await bot._push_resets()
            bot.store.queue_due_resets({"weekly"}, {target}, now, provider="antigravity",
                                       account=bot._agy_weekly_suffix)
            await bot._push_resets()
        combined, separate = [call.args for call in bot.context.send_message.await_args_list]
        self.assertEqual((combined[0], separate[0]), (target, target))
        self.assertIn("Claude+GPT、Gemini", combined[1])
        self.assertIn("Antigravity · 每周额度", separate[1])
        self.assertIn("Gemini", separate[1])
        self.assertNotIn("Claude+GPT", separate[1])

    async def test_claude_reset_delivery(self):
        plugin = type(self.bot)
        group = "aiocqhttp:GroupMessage:42"
        private = "aiocqhttp:FriendMessage:23"
        codex_target = "aiocqhttp:GroupMessage:99"
        now = int(time.time())
        with (
            patch(f"{plugin.__module__}.get_astrbot_data_path", return_value=self.root / "reset"),
            patch(f"{plugin.__module__}.time.time", return_value=now - 120),
            patch.object(plugin, "_quota_loop", new_callable=AsyncMock),
            patch.object(plugin, "_reset_loop", new_callable=AsyncMock),
        ):
            bot = plugin(None, {
                "general": {"timezone": "Asia/Shanghai"},
                "claude": {
                    "enable_claude": True, "claude_5h_reset_push": True, "claude_weekly_reset_push": True,
                    "claude_reset_targets": [group, private, group],
                },
                "codex": {
                    "codex_enable": True, "codex_auto_collect": False, "codex_reset_monitor": True,
                    "codex_reset_push": True, "codex_reset_sources": [], "codex_weekly_reset_push": True,
                    "codex_reset_targets": [codex_target],
                },
            })
        self.addAsyncCleanup(bot.terminate)
        self.addCleanup(bot.store.db.close)
        self.assertIsNotNone(bot._reset_task)
        bot._codex.configured_accounts = Mock(return_value={"account"})

        bot.store.add([
            agy.Sample("claude", "5h", "", 30, now - 60, agy.H5, now - 100),
            agy.Sample("claude", "weekly", "", 50, now - 50, agy.WEEK, now - 100),
            agy.Sample("claude", "weekly-sonnet", "", 10, now - 45, agy.WEEK, now - 100),
            agy.Sample("codex", "account:weekly", "", 30, now - 40, agy.WEEK, now - 100),
        ])
        with patch.object(bot, "_collect_claude", new=AsyncMock(return_value=[
            agy.Sample("claude", "5h", "", 0, now + agy.H5, agy.H5, now),
        ])):
            await bot._collect_quota("claude", "claude")

        bot.context = Mock(send_message=AsyncMock(return_value=True))
        with (
            patch(f"{plugin.__module__}.MessageChain") as chain,
            patch(f"{plugin.__module__}.asyncio.sleep", new=AsyncMock(side_effect=StopAsyncIteration)),
        ):
            chain.return_value.message.side_effect = lambda text: text
            for _ in range(2):
                with self.assertRaises(StopAsyncIteration):
                    await bot._reset_loop()
        calls = bot.context.send_message.await_args_list
        self.assertCountEqual([call.args[0] for call in calls], [group, private, group, private, codex_target])
        for call in calls:
            target, message = call.args
            if target == codex_target:
                self.assertIn("Codex 每周额度已到预计重置时间", message)
            else:
                self.assertIn("Claude Code", message)
                self.assertIn("UTC+8", message)
        for target in (group, private):
            messages = [call.args[1] for call in calls if call.args[0] == target]
            self.assertIn("5 小时额度已到重置时间", messages[0])
            self.assertIn("7 天额度已到重置时间", messages[1])
        self.assertEqual(bot.store.reset_events(0), [])

    async def test_grouped_access_and_disabled_gate(self):
        self.event.get_platform_name.return_value = "telegram"
        self.bot.config["access"] = {"admin_ids": ["telegram:12345"], "whitelist_source": "own"}
        self.assertEqual(self.bot._check_access(self.event), (True, "admin"))
        self.event.get_platform_name.return_value = "aiocqhttp"
        self.assertFalse(self.bot._check_access(self.event)[0])
        self.bot.config["access"]["gate_enabled"] = False
        self.assertFalse(self.bot._check_access(self.event)[0])
        self.bot.config["access"]["whitelist_source"] = "off"
        self.assertEqual(self.bot._check_access(self.event), (True, "gate_disabled"))
