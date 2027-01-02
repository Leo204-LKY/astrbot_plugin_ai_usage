"""隔离的配置迁移、功能组合与提醒状态回归测试。"""
import copy
import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from test_usage import agy, load_plugin, qw, qwen_report, Store
from astrbot_plugin_ai_usage import agy_report, claude_report
from astrbot_plugin_ai_usage.codex_collectors import CodexAccount, CodexCollector, CodexSnapshot
from astrbot_plugin_ai_usage.codex_reset_collectors import Reset, parse_agy_resets, parse_claude_resets, parse_resets
from astrbot_plugin_ai_usage.quota import QuotaMultipliers
from astrbot_plugin_ai_usage.settings import PROVIDERS, get_setting, migrate_config


TARGET = "test:GroupMessage:42"


def schema_defaults():
    schema = json.loads((Path(__file__).resolve().parents[1] / "_conf_schema.json").read_text())

    def expand(items):
        return {k: expand(v["items"]) if v["type"] == "object" else v["default"] for k, v in items.items()}

    return expand(schema)


def all_platforms(mode, reminders):
    config = schema_defaults()
    for section, (prefix, enabled, _) in PROVIDERS.items():
        group = config[section]
        group[enabled] = True
        group["record_mode"] = mode
        if reminders:
            group[prefix + "_reset_targets"] = [TARGET]
            if prefix == "qwen":
                group["qwen_monthly_reset_push"] = True
            else:
                group["reset_windows"] = ["weekly"]
    return config


class ConfigTests(unittest.TestCase):
    def test_plain_multiplier_rules_and_legacy_json(self):
        stamp = "2026-12-01T00:00:00+08:00"
        old = QuotaMultipliers(json.dumps([{"plan": "plus", "from": stamp, "multiplier": 5}]), "plan")
        new = QuotaMultipliers(f"\nplus | {stamp} | 5\n", "plan")
        self.assertEqual(new.rules, old.rules)
        for value in ["plus | 5", f"plus | {stamp} | -1", f"plus | {stamp} | nan"]:
            with self.assertRaises(ValueError):
                QuotaMultipliers(value, "plan")

    def test_log_redaction_and_cleanup(self):
        with tempfile.TemporaryDirectory() as raw:
            now = time.time()
            agy.save_raw_log(raw, json.dumps({"email": "noname@example.com", "accessToken": "private",
                                             "info": "Bearer private", "remaining_fraction": 0.4}), now)
            path, = Path(raw).glob("*.jsonl")
            data = path.read_text()
            self.assertNotIn("private", data)
            self.assertNotIn("noname", data)
            self.assertEqual(json.loads(json.loads(data)["raw"])["remaining_fraction"], 0.4)
            agy.clean_raw_logs(raw, now + 32 * 86400, 30)
            self.assertFalse(path.exists())

    def test_default_settings_do_not_enable_work(self):
        config = schema_defaults()
        migrate_config(config)
        for section, (_, key, _) in PROVIDERS.items():
            self.assertFalse(config[section][key])
        self.assertEqual(config["codex"]["announcements"], "off")
        self.assertFalse(get_setting(config, "antigravity", "keep_raw_log"))

    def test_grouped_migration_after_framework_defaults(self):
        config = schema_defaults()
        config["access"].update(gate_enabled=False, whitelist_source="custom")
        config["codex"].update(codex_enable=True, codex_reset_monitor=True, codex_reset_sources=[],
                               codex_reset_push=True, codex_auto_collect=False, codex_5h_reset_push=True,
                               codex_auth_dir="/fake", codex_reset_targets=[TARGET], codex_cache_seconds=0)
        config["antigravity"].update(keep_raw_log=True, agy_weekly_account="account-a")
        config["qwen"].update(estimate_cache_hit=0, estimate_output_ratio=0.012, qwen_auto_collect=False)
        migrate_config(config)
        self.assertEqual(config["access"]["whitelist_source"], "off")
        self.assertEqual(config["codex"]["announcements"], "off")
        self.assertEqual(config["codex"]["reset_windows"], ["5h"])
        self.assertEqual(config["codex"]["record_mode"], "manual")
        self.assertEqual(get_setting(config, "codex", "codex_auth_dir"), "/fake")
        self.assertEqual(get_setting(config, "codex", "codex_cache_seconds"), 0)
        self.assertEqual(get_setting(config, "antigravity", "agy_weekly_account"), "account-a")
        self.assertTrue(get_setting(config, "antigravity", "keep_raw_log"))
        self.assertEqual(config["qwen"]["record_mode"], "manual")
        self.assertEqual(get_setting(config, "qwen", "estimate_cache_hit_percent"), 0)
        self.assertEqual(get_setting(config, "qwen", "estimate_output_ratio_percent"), 1.2)
        config["codex"]["reset_windows"] = []
        config["codex"]["advanced"]["codex_auth_dir"] = ""
        migrate_config(config)
        self.assertEqual(config["codex"]["codex_auth_dir"], "")
        self.assertFalse(config["codex"]["codex_5h_reset_push"])
        self.assertEqual(config["codex"]["reset_windows"], [])
        snapshot = copy.deepcopy(config)
        migrate_config(config)
        self.assertEqual(config, snapshot)

    def test_old_flat_codex_prerequisites(self):
        for enabled, monitor, push, expected in [(True, True, True, "push"), (True, True, False, "collect"),
                                                  (False, True, True, "off"), (True, False, True, "off")]:
            cfg = dict(codex_enable=enabled, codex_reset_monitor=monitor,
                       codex_reset_push=push, codex_weekly_reset_push=True)
            migrate_config(cfg)
            self.assertEqual(cfg["codex"].get("announcements", "off"), expected)
            self.assertEqual(cfg["codex"].get("reset_windows", []), ["weekly"] if expected == "push" else [])

    def test_no_deadline_rows_are_pruned(self):
        db = Store(":memory:")
        self.addCleanup(db.db.close)
        now = time.time()
        db.add([agy.Sample("claude", "weekly", "", 0, None, agy.WEEK, now - i * 86400) for i in range(75)])
        db.prune(30, now=now)
        self.assertEqual(len(db.since(0)["claude", "weekly"]), 31)


class ModeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.plugin = load_plugin(self.root)
        self.now = int(time.time())
        self.target = Mock(is_admin=Mock(return_value=True), unified_msg_origin=TARGET,
                           send=AsyncMock(), message_str="/usage_status")
        self.target.plain_result.side_effect = lambda text: text

    def make_bot(self, cfg):
        cfg.setdefault("general", {})["require_command_prefix"] = False
        cfg["general"]["enable_image_card"] = False
        cfg.setdefault("codex", {}).setdefault("advanced", {}).update(
            codex_auth_dir=str(self.root / "auth"), codex_home=str(self.root))
        with patch(self.plugin.__module__ + ".get_astrbot_data_path", return_value=self.root), \
                patch("time.time", return_value=self.now - 200), \
                patch.object(self.plugin, "_reset_loop", new_callable=AsyncMock), \
                patch.object(self.plugin, "_announcement_loop", new_callable=AsyncMock):
            bot = self.plugin(None, cfg)
        bot.context = Mock(send_message=AsyncMock(return_value=True))
        self.addCleanup(bot.store.db.close)
        self.addAsyncCleanup(bot.terminate)
        return bot

    async def collect(self, bot):
        now = self.now
        deadline = now + 60
        payload = {"command": {"data": {"groups": [{"name": "Gemini", "buckets": [
            {"id": "shared", "window": "weekly", "remaining_fraction": .66, "reset_time": deadline}]}]}}}
        claude = [agy.Sample("claude", "weekly", "Claude", 32, deadline, agy.WEEK, now)]
        account = CodexAccount("acct", "plus", {"weekly": {"used_percent": 34, "reset_at": deadline}}, now)
        with patch.object(agy, "run_agy", return_value=json.dumps(payload)), \
                patch.object(bot, "_collect_claude", return_value=claude), \
                patch.object(bot._codex, "collect", return_value=CodexSnapshot((account,), {})):
            await bot._collect_quota("antigravity", "agy")
            await bot._collect_quota("claude", "claude")
            await bot._codex_collect_once(force=True, background=True)
            bot._record_qwen_sample({"plan": {"used_pct": 32,
                                     "reset_date": datetime.fromtimestamp(deadline, timezone.utc).isoformat()},
                                     "monthly_reset_at": deadline})

    async def test_reminders_without_history(self):
        cfg = all_platforms("off", True)
        cfg["antigravity"]["advanced"]["keep_raw_log"] = True
        bot = self.make_bot(cfg)
        for prefix, _, _ in PROVIDERS.values():
            self.assertIsNotNone(getattr(bot, f"_{prefix}_task"))
        self.assertIsNone(bot._announcement_task)
        bot._codex.configured_accounts = Mock(return_value={"acct"})
        await self.collect(bot)
        await self.collect(bot)
        self.assertEqual(bot.store.since(0), {})
        self.assertFalse((bot.data_dir / "raw").exists())
        self.assertEqual(bot.store.db.execute("SELECT COUNT(*) FROM quota_deadlines").fetchone()[0], 4)
        for provider in PROVIDERS:
            bot._queue_due(provider, *bot._route(provider), self.now + 90)
        await bot._push_resets()
        await bot._push_resets()
        self.assertEqual(bot.context.send_message.await_count, 4)

    async def test_history_without_reminders(self):
        bot = self.make_bot(all_platforms("scheduled", False))
        self.assertIsNone(bot._reset_task)
        self.assertIsNone(bot._announcement_task)
        await self.collect(bot)
        self.assertEqual(len(bot.store.since(0)), 4)
        self.assertEqual(bot.store.db.execute("SELECT COUNT(*) FROM quota_deadlines").fetchone()[0], 0)

    async def test_manual_and_query_only(self):
        for mode in ("manual", "off"):
            bot = self.make_bot(all_platforms(mode, False))
            for prefix, _, _ in PROVIDERS.values():
                self.assertIsNone(getattr(bot, f"_{prefix}_task"))
            with patch.object(bot, "_collect_claude", return_value=[
                agy.Sample("claude", "weekly", "Claude", 30, self.now + 3600, agy.WEEK, self.now)
            ]) as collect:
                await bot.claude(self.target)
                await bot.claude(self.target)
                self.assertIn("剩 70%", self.target.send.call_args.args[0])
                self.assertEqual(collect.await_count, 1)
                self.target.message_str = "/claude 刷新"
                await bot.claude(self.target)
                self.assertEqual(collect.await_count, 2)
                self.target.message_str = "/claude"
            self.assertEqual(bot.store.db.execute("SELECT COUNT(*) FROM samples").fetchone()[0], 2)

    async def test_no_query_allowed(self):
        cfg = all_platforms("scheduled", False)
        for provider in PROVIDERS:
            cfg[provider]["query_enabled"] = False
        bot = self.make_bot(cfg)
        for prefix, _, _ in PROVIDERS.values():
            await getattr(bot, prefix)(self.target)
            self.assertIn("未启用", self.target.send.call_args.args[0])
        self.assertEqual(bot.store.since(0), {})

    async def test_public_only_no_credential_lookup(self):
        with patch.object(CodexCollector, "configured_accounts") as lookup, \
                patch.object(CodexCollector, "_fetch_accounts") as collect:
            bot = self.make_bot({"codex": {"announcements": "push", "codex_reset_targets": [TARGET]}})
            self.assertIsNone(bot._codex_task)
            self.assertIsNotNone(bot._announcement_task)
            self.assertIsNotNone(bot._reset_task)
            self.assertFalse(bot._reset_windows)
            lookup.assert_not_called()
            collect.assert_not_called()
        event = Reset("x:12", self.now - 10, "regular", "", "codex-resets.com")
        bot.store.record_events([event], {TARGET}, self.now)
        await bot._push_resets()
        bot.context.send_message.assert_awaited_once()
        self.assertEqual(bot.store.since(0), {})

    async def test_public_platform_routes_and_posts(self):
        other = "test:GroupMessage:88"
        bot = self.make_bot({
            "claude": {"announcements": "push", "claude_reset_targets": [TARGET], "announcement_post": "en"},
            "antigravity": {"announcements": "push", "agy_reset_targets": [TARGET],
                            "advanced": {"announcement_targets": [other]}},
        })
        self.assertIsNone(bot._claude_task)
        self.assertIsNone(bot._agy_task)
        date = datetime.fromtimestamp(self.now - 10, timezone.utc).isoformat()
        url = "https://x.com/example/status/12"
        row = {"kind": "reset", "date": date, "url": url, "scope": "Max", "note": "Summary",
               "resetType": "banked", "usableUntil": "2027-03-01T12:00:00Z"}
        claude = parse_claude_resets({"providers": {"claude": {"events": [
            None, dict(row, date="invalid"), dict(row, date=None),
            row, dict(row, kind="policy"), dict(row, id="13"), dict(row, url="https://example.org"),
        ]}, "codex": {"events": [row]}}, "meta": {"provisionalEventIds": ["13"]}})
        self.assertEqual(len(claude), 1)
        with self.assertRaises(ValueError):
            parse_agy_resets({"resets": [{"url": url, "type": "regular"}]})
        agy_events = parse_agy_resets({"resets": [{"url": url, "timestamp": date, "type": "regular",
                                                   "models": ["Gemini"], "quoteText": "Post"}]})
        sources = {events[0].source: AsyncMock(return_value=events) for events in (claude, agy_events)}
        module = self.plugin.__module__
        with patch.dict(module + ".SOURCES", sources), patch(module + ".fetch_status") as status, \
                patch("asyncio.sleep", new=AsyncMock(side_effect=StopAsyncIteration)), \
                patch(module + ".MessageChain") as chain:
            chain.return_value.message.side_effect = lambda text: text
            for _ in range(2):
                with self.assertRaises(StopAsyncIteration):
                    await bot._announcement_loop(set(sources))
                await bot._push_resets()
            status.assert_not_called()
        self.assertEqual(bot.context.send_message.await_count, 2)
        messages = dict(call.args for call in bot.context.send_message.await_args_list)
        self.assertIn("站点摘要（英文原文）：Summary", messages[TARGET])
        self.assertIn("使用截止", messages[TARGET])
        self.assertNotIn("额度已重置", messages[TARGET])
        self.assertIn("Gemini", messages[other])
        self.assertNotIn("Post", messages[other])
        self.assertNotIn("查询余额", messages[other])
        self.assertEqual(bot.store.reset_events(0), [])
        self.assertIn("/agy 刷新", agy_events[0].notification(timezone.utc))

    async def test_public_subscription_starts_and_summary(self):
        cfg = {"claude": {"announcements": "collect", "show_announcement": True,
                          "enable_claude": True, "record_mode": "manual", "claude_reset_targets": [TARGET]},
               "antigravity": {"announcements": "push", "agy_reset_targets": [TARGET]}}
        bot = self.make_bot(cfg)
        source = "claude-resets.com"
        old = Reset("claude:x:1", self.now - 300, "regular", "", source, plan="Max")
        bot.store.record_events([old], set(), self.now)
        with patch.object(bot, "_collect_claude", return_value=[
            agy.Sample("claude", "weekly", "Claude", 30, self.now + 3600, agy.WEEK, self.now)
        ]):
            await bot.claude(self.target)
        self.assertIn("Claude Code 重置公告", self.target.send.call_args.args[0])
        cfg["claude"]["announcements"] = "push"
        self.now += 100
        bot = self.make_bot(cfg)
        missed = Reset("claude:x:2", self.now - 250, "regular", "", source)
        new = Reset("claude:x:3", self.now - 150, "regular", "", source)
        bot.store.record_events([old, missed, new], {TARGET}, self.now)
        self.assertEqual(bot.store.pending_resets(), [(TARGET, new)])

    async def test_announcement_post_modes(self):
        targets = {TARGET, "test:GroupMessage:88"}
        bot = self.make_bot({"codex": {"announcements": "push", "codex_reset_targets": list(targets)}})
        bot.context.get_using_provider.return_value.meta.return_value.id = "default-model"
        bot.context.llm_generate = AsyncMock(side_effect=[
            Mock(completion_text="已重置\n祝好运"), Mock(completion_text="Reset"), TimeoutError(),
        ])
        with patch(self.plugin.__module__ + ".MessageChain") as chain:
            chain.return_value.message.side_effect = lambda text: text
            for i, (mode, expected) in enumerate([
                ("off", ""), ("en", "Reset"), ("zh", "已重置\n祝好运"),
                ("zh", "Reset"), ("zh", "Reset"), ("zh", ""),
            ], 1):
                bot.config["codex"]["announcement_post"] = mode
                row = {"reset_type": "regular", "text": "Reset",
                       "announced_at": datetime.fromtimestamp(self.now - 10, timezone.utc).isoformat(),
                       "source": {"type": "observed" if i == 6 else "x_post",
                                  "url": f"https://x.com/example/status/{i}"}}
                bot.store.record_events(parse_resets({"data": [row]}), targets, self.now)
                await bot._push_resets()
                self.assertEqual(bot.context.send_message.await_count, i * 2)
                for call in bot.context.send_message.await_args_list[-2:]:
                    text = call.args[1]
                    self.assertIn(row["source"]["url"], text)
                    self.assertEqual("Reset" in text, expected == "Reset")
                    self.assertEqual("已重置\n祝好运" in text, expected.startswith("已重置"))
                    self.assertEqual("X 推文" in text, bool(expected))
                    self.assertEqual("AI 翻译" in text, expected.startswith("已重置"))
            self.assertEqual(bot.context.llm_generate.await_count, 3)
            for call in bot.context.llm_generate.await_args_list:
                self.assertEqual(call.kwargs["chat_provider_id"], "default-model")
                self.assertEqual(call.kwargs["prompt"], "Reset")

    async def test_announcement_translation_prompt(self):
        custom = "翻译成简体中文。\n保留时间和链接。"
        bot = self.make_bot({"general": {"advanced": {"announcement_translation_prompt": custom}}})
        bot.context.get_using_provider.return_value.meta.return_value.id = "default-model"
        bot.context.llm_generate = AsyncMock(return_value=Mock(completion_text="已重置"))
        default = schema_defaults()["general"]["advanced"]["announcement_translation_prompt"]
        for value, expected in [(custom, custom), ("  ", default), ("", default)]:
            bot.config["general"]["advanced"]["announcement_translation_prompt"] = value
            await bot._translate_announcement("Reset")
            args = bot.context.llm_generate.await_args.kwargs
            self.assertEqual(args["system_prompt"], expected)
            self.assertEqual(args["prompt"], "Reset")

    async def test_announcement_translation_provider(self):
        bot = self.make_bot({"general": {"announcement_translation_provider": "chosen"}})
        bot.context.llm_generate = AsyncMock(return_value=Mock(completion_text=" 已重置 "))
        self.assertEqual(await bot._translate_announcement("Reset"), "已重置")
        self.assertEqual(bot.context.llm_generate.await_args.kwargs["chat_provider_id"], "chosen")
        bot.context.get_using_provider.assert_not_called()
        bot.config["general"]["announcement_translation_provider"] = ""
        bot.context.get_using_provider.side_effect = ValueError("No provider")
        self.assertEqual(await bot._translate_announcement("Reset"), "")
        bot.context.llm_generate.assert_awaited_once()

    async def test_separate_announcement_targets(self):
        cfg = all_platforms("off", True)
        public = "test:GroupMessage:88"
        cfg["codex"]["announcements"] = "push"
        cfg["codex"]["advanced"]["announcement_targets"] = [public]
        bot = self.make_bot(cfg)
        bot._codex.configured_accounts = Mock(return_value={"acct"})
        event = Reset("x:42", self.now - 10, "regular", "", "codex-resets.com")
        bot.store.record_events([event], bot._announcement_routes["codex-resets.com"], self.now)
        bot._save("codex", [agy.Sample("codex", "acct:weekly", "", 40, self.now - 20, agy.WEEK, self.now - 60)])
        self.assertEqual([(target, item.source) for target, item in bot.store.pending_resets()],
                         [(TARGET, "weekly"), (public, event.source)])
        await bot._push_resets()
        self.assertCountEqual([call.args[0] for call in bot.context.send_message.await_args_list], [TARGET, public])
        cfg["codex"]["advanced"]["announcement_targets"] = ["bad"]
        self.assertEqual(self.make_bot(cfg)._announcement_routes["codex-resets.com"], set())

    async def test_cache_expires_at_reset(self):
        bot = self.make_bot(all_platforms("off", False))
        first = CodexAccount("local-session", "", {"weekly": {"used_percent": 10,
                            "reset_at": self.now + 2}}, self.now)
        with patch.object(bot._codex, "_fetch_accounts", side_effect=[(first,), ()]), \
                patch("time.monotonic", return_value=100) as clock, patch("time.time", return_value=self.now):
            self.assertTrue((await bot._codex.collect()).accounts)
            clock.return_value += 3
            self.assertFalse((await bot._codex.collect()).accounts)
        bot._cache = (self.now - 10, {"monthly_reset_at": self.now - 1})
        with patch.object(qw, "resolve_cli", return_value="cli"), patch.object(qw, "collect", return_value={}) as fetch:
            await bot._qwen_result()
            fetch.assert_awaited_once()

    async def test_deadline_survives_rollover_and_queue_failure(self):
        bot = self.make_bot(all_platforms("scheduled", True))
        with patch.object(bot.store, "queue_due_resets", side_effect=RuntimeError):
            await self.collect(bot)
            self.assertEqual(len(bot.store.since(0)), 4)
            bot._save("claude", [agy.Sample("claude", "weekly", "", 1, self.now + agy.WEEK,
                                           agy.WEEK, self.now + 90)])
        self.assertEqual(len(bot.store.since(0)["claude", "weekly"]), 2)
        restored = self.make_bot(all_platforms("scheduled", True))
        restored._queue_due("claude", *restored._route("claude"), self.now + 91)
        self.assertEqual(len(restored.store.pending_resets()), 1)
        self.assertEqual(restored.store.next_deadline("claude:weekly", self.now + 91), self.now + agy.WEEK)
        await restored._push_resets()
        await restored._push_resets()
        restored.context.send_message.assert_awaited_once()

    async def test_codex_merge_no_percentage_and_retry(self):
        bot = self.make_bot(all_platforms("off", True))
        accounts = tuple(CodexAccount(k, "plus", {"weekly": {"used_percent": None,
                                      "reset_at": self.now - 10}}, self.now - 90) for k in ["a", "b", "old"])
        with patch.object(bot._codex, "collect", return_value=CodexSnapshot(accounts, {})):
            await bot._codex_collect_once()
        bot._codex.inventory_complete = True
        bot._codex.configured_accounts = Mock(return_value={"a", "b"})
        bot.context.send_message.side_effect = [False, True]
        with patch(self.plugin.__module__ + ".MessageChain") as chain:
            chain.return_value.message.side_effect = lambda t: t
            await bot._push_resets()
            await bot._push_resets()
            bot.context.send_message.assert_awaited_once()
            text = bot.context.send_message.await_args.args[1]
            self.assertIn("2 个账号", text)
            self.assertIn("预计重置时间", text)
            key, = bot._retries
            self.assertEqual(key[0], TARGET)
            bot._retries[key] = (1, 0)
            await bot._push_resets()
        self.assertEqual(bot.store.pending_resets(), [])

    async def test_status_and_test_admin_only(self):
        bot = self.make_bot({"claude": {"enable_claude": True, "reset_windows": ["weekly"],
                                      "record_mode": "off", "claude_reset_targets": ["::", "42"]}})
        self.assertIsNone(bot._claude_task)
        self.target.is_admin.return_value = False
        await bot.usage_test(self.target)
        await bot.usage_status(self.target)
        self.target.send.assert_not_called()
        bot.context.send_message.assert_not_called()
        self.target.is_admin.return_value = True
        await bot.usage_status(self.target)
        text = self.target.send.await_args.args[0]
        self.assertIn(TARGET, text)
        self.assertIn("格式错误", text)
        await bot.usage_test(self.target)
        self.assertEqual(bot.context.send_message.await_args.args[0], TARGET)

    async def test_qwen_monthly_tier_matches_text_and_chart(self):
        deadline = self.now + 86400
        status = {"individual": {"status": "active", "monthlyCredits": {"usedPct": 32},
                                 "tiers": [{"windowType": kind, "resetAt": datetime.fromtimestamp(
                                     ts, timezone.utc).isoformat()}
                                           for kind, ts in [("weekly", self.now + 3600), ("monthly", deadline)]]}}
        with patch.object(qw, "fetch_json", return_value=status) as fetch:
            result = await qw.collect("fake", reminder_only=True)
            self.assertEqual(fetch.await_count, 1)
        self.assertEqual(result["monthly_reset_at"], deadline)
        self.assertEqual(qw.quota_sample(result, self.now).resets_at, deadline)
        self.assertIn("剩余 68%", qwen_report.render(result))
        self.assertIsNone(qw.quota_sample(result, deadline))
        self.assertIsNone(qw.quota_sample(result, self.now - 40 * 86400))
        planlist = {"sections": [{"edition": "individual", "currentPlanDetails": {
            "quotaWindowType": "weekly", "usedPct": 90}}]}
        with patch.object(qw, "fetch_json", side_effect=[{}, status, planlist, {}]):
            result = await qw.collect("fake")
        self.assertEqual(qw.quota_sample(result, self.now).used_pct, 32)

    async def test_unknown_chat_is_restricted(self):
        bot = self.make_bot({})
        path = bot.data_dir / "work_whitelist.json"
        path.write_text(json.dumps({"members": ["telegram:12345"]}))
        self.target.is_admin.return_value = False
        self.target.get_sender_id.return_value = "12345"
        self.target.get_platform_name.return_value = "telegram"
        self.target.get_group_id.side_effect = RuntimeError
        self.assertEqual(bot._check_access(self.target), (False, "private_not_admin"))

    async def test_announcement_collect_does_not_send_to_personal_targets(self):
        cfg = all_platforms("manual", True)
        cfg["codex"]["announcements"] = "collect"
        bot = self.make_bot(cfg)
        event = Reset("x:99", self.now - 60, "regular", "", "codex-resets.com")
        with patch(self.plugin.__module__ + ".fetch_status", return_value=[]), \
                patch.dict(self.plugin.__module__ + ".SOURCES", {"codex-resets.com": AsyncMock(return_value=[event])}), \
                patch("asyncio.sleep", new=AsyncMock(side_effect=StopAsyncIteration)):
            with self.assertRaises(StopAsyncIteration):
                await bot._announcement_loop({"codex-resets.com"})
        self.assertEqual(bot.store.reset_events(0), [event])
        self.assertEqual(bot.store.pending_resets(), [])
        await bot._push_resets()
        bot.context.send_message.assert_not_awaited()

    async def test_aging_and_render_fallback(self):
        for report, provider, window in [(agy_report, "antigravity", "gemini:weekly"),
                                          (claude_report, "claude", "weekly")]:
            for stamp, deadline in [(self.now - 7 * 3600, self.now + 3600), (self.now - 200, self.now - 1)]:
                points = {(provider, window): [agy.Sample(provider, window, "", 25, deadline, agy.WEEK, stamp)]}
                self.assertEqual(report.build_analyses(points, self.now, 24), [])
                self.assertIsNone(report.render_chart(points, self.now, timezone.utc, str(self.root / "card.png")))

    async def test_account_switch_and_multiple_gemini_buckets(self):
        cfg = all_platforms("manual", True)
        adv = cfg["antigravity"]["advanced"]
        adv["agy_weekly_account"] = "a"
        adv["agy_weekly_multipliers"] = json.dumps([{
            "account": "a", "from": "2020-01-01T00:00:00Z", "multiplier": 5
        }])
        bot = self.make_bot(cfg)
        buckets = [{"id": key, "window": window, "remaining_fraction": 0.9, "reset_time": self.now + 3600}
                   for key, window in [("a", "weekly"), ("b", "weekly"), ("c", "5h")]]
        payload = {"command": {"data": {"groups": [{"name": "Gemini", "buckets": buckets}]}}}
        with patch.object(agy, "run_agy", return_value=json.dumps(payload)):
            await bot._collect_quota("antigravity", "agy")
        self.assertEqual(len(bot._agy_series()), 2)
        self.assertIsNone(bot._agy_series()["antigravity", "gemini:weekly"][-1].quota_multiplier)
        cfg = copy.deepcopy(cfg)
        cfg["antigravity"]["advanced"]["agy_weekly_account"] = "b"
        other = self.make_bot(cfg)
        self.assertEqual(other._agy_series(), {})

    async def test_codex_background_bypasses_cache(self):
        bot = self.make_bot(all_platforms("scheduled", False))
        with patch.object(bot._codex, "_fetch_accounts", return_value=()) as fetch:
            await bot._codex_collect_once()
            await bot._codex_collect_once()
            self.assertEqual(fetch.await_count, 1)
            with patch("asyncio.sleep", new=AsyncMock(side_effect=[None, StopAsyncIteration])):
                with self.assertRaises(StopAsyncIteration):
                    await bot._codex_loop()
            self.assertEqual(fetch.await_count, 2)

    async def test_cost_cache_is_per_model(self):
        cache = {}
        price = {"pricing": {"tiers": [{"input": 1, "output": 2}]}}
        with patch.object(qw, "fetch_json", return_value=price) as fetch:
            await qw.collect("fake", pricing_cache=cache)
            await qw.collect("fake", pricing_cache=cache)
            self.assertEqual(fetch.await_count, 7)
            await qw.collect("fake", model_id="other", pricing_cache=cache)
            self.assertEqual(fetch.await_count, 11)

    async def test_history_failure_does_not_cancel_schedule(self):
        bot = self.make_bot(all_platforms("scheduled", True))
        bot.store.db.execute("CREATE TRIGGER fail_history BEFORE INSERT ON samples "
                             "BEGIN SELECT RAISE(ABORT, 'test'); END")
        await self.collect(bot)
        self.assertEqual(bot.store.since(0), {})
        self.assertEqual(bot._quota_series("claude")["claude", "weekly"][0].used_pct, 32)
        self.assertEqual(bot.store.db.execute("SELECT COUNT(*) FROM quota_deadlines").fetchone()[0], 4)

    async def test_legacy_deadline_import_only_once(self):
        db = Store(self.root / "legacy.db")
        self.addCleanup(db.db.close)
        db.add([agy.Sample("claude", "weekly", "", 15, self.now + 1, agy.WEEK, self.now - 100)])
        names = {"source:claude:weekly", "target:claude:" + TARGET}
        db.configure_watch(names, self.now - 1)
        self.assertEqual(db.next_deadline("claude:weekly", self.now), self.now + 1)
        db.queue_due_resets({"weekly"}, {TARGET}, self.now + 5, provider="claude")
        db.configure_watch(names, self.now)
        self.assertIsNone(db.next_deadline("claude:weekly", self.now))
        self.assertEqual(len(db.pending_resets()), 1)

    async def test_upgrade_preserves_pending_codex_personal_event(self):
        db = Store(self.root / "legacy.db")
        self.addCleanup(db.db.close)
        with db.db:
            db.db.executemany("INSERT INTO codex_watch VALUES (?,?)",
                              [(TARGET, self.now - 100), ("source:weekly", self.now - 100)])
            db.db.execute("INSERT INTO codex_events(id,announced,kind,url,source,effective,window,plan) "
                          "VALUES (?,?,?,?,?,?,?,?)",
                          ("weekly:acct:weekly:123", self.now - 30, "weekly", "", "weekly", None, "weekly", ""))
            db.db.execute("INSERT INTO codex_delivery VALUES (?, ?, NULL)", ("weekly:acct:weekly:123", TARGET))
        db.configure_watch({"source:weekly", "target:codex:" + TARGET}, self.now, public_push=False)
        self.assertEqual(len(db.pending_resets()), 1)
        db.configure_watch({"source:weekly", TARGET}, self.now + 5)
        self.assertEqual(db.pending_resets(), [])
