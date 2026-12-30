"""交叉审核的回归用例。所有凭据、账号和发送接口使用临时替身。"""
import copy
import json
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from test_modes import TARGET, schema_defaults, all_platforms
from test_usage import agy, load_plugin, qw, qwen_report, Store
from astrbot_plugin_ai_usage import claude_collectors, codex_collectors, pace
from astrbot_plugin_ai_usage.codex_collectors import CodexAccount, CodexSnapshot
from astrbot_plugin_ai_usage.codex_reset_collectors import Reset
from astrbot_plugin_ai_usage.settings import migrate_config, get_setting
from astrbot_plugin_ai_usage.tools.backup_usage import backup, PLUGIN


def frame(*buckets):
    return json.dumps({"command": {"data": {"groups": [{"name": "Gemini", "buckets": buckets}]}}})


def hashed(value):
    return sha256(value.encode()).hexdigest()[:24]


class UpgradeTests(unittest.TestCase):
    def test_flat_config_after_astrbot_normalization(self):
        cfg = schema_defaults()
        cfg.update(agy_command="/synthetic/agy", codex_auth_dir="/synthetic/auth", codex_enable=True,
                   codex_auto_collect=False, codex_cache_seconds=0, whitelist_source="own",
                   admin_ids=["123456"], estimate_cache_hit=0, period="month", qwen_auto_collect=False)
        migrate_config(cfg)
        self.assertEqual(cfg["access"]["admin_ids"], ["123456"])
        self.assertEqual(cfg["access"]["whitelist_source"], "custom")
        self.assertEqual(get_setting(cfg, "antigravity", "agy_command"), "/synthetic/agy")
        self.assertEqual(get_setting(cfg, "codex", "codex_auth_dir"), "/synthetic/auth")
        self.assertEqual(cfg["codex"]["codex_cache_seconds"], 0)
        self.assertEqual(cfg["qwen"]["advanced"]["estimate_cache_hit_percent"], 0)
        self.assertTrue(cfg["qwen"]["qwen_enable"])
        self.assertTrue(cfg["codex"]["codex_enable"])
        for section in ("codex", "qwen"):
            self.assertEqual(cfg[section]["record_mode"], "manual")
        self.assertFalse(cfg["codex_enable"])

    def test_original_offline_format(self):
        cfg = schema_defaults()
        cfg.update(interval_minutes=17, enable_codex=True, allowed_users=["12345"])
        migrate_config(cfg)
        self.assertTrue(cfg["codex"]["advanced"]["offline_only"])
        self.assertEqual(cfg["codex"]["codex_interval_minutes"], 17)
        self.assertFalse(cfg["qwen"]["qwen_enable"])
        self.assertEqual(cfg["access"]["admin_ids"], ["12345"])

    def test_partial_restore_cannot_reopen_push_or_permission(self):
        cfg = schema_defaults()
        cfg["codex"].update(codex_enable=True, codex_auto_collect=False, codex_reset_monitor=True,
                            codex_reset_push=True, codex_weekly_reset_push=True, codex_proxy_url="http://proxy.invalid")
        migrate_config(cfg)
        self.assertEqual(cfg["codex"]["announcements"], "push")
        cfg["codex"].update(record_mode="scheduled", reset_windows=[], announcements="off")
        cfg["general"] = schema_defaults()["general"]
        cfg["access"] = {"gate_enabled": False, "whitelist_source": "custom"}
        migrate_config(cfg)
        self.assertTrue(cfg["access"]["gate_enabled"])
        self.assertEqual(cfg["access"]["whitelist_source"], "custom")
        self.assertEqual(cfg["codex"]["announcements"], "off")
        self.assertEqual(cfg["codex"]["reset_windows"], [])
        self.assertEqual(cfg["codex"]["record_mode"], "scheduled")
        self.assertEqual(cfg["codex"]["codex_proxy_url"], "http://proxy.invalid")
        self.assertFalse(cfg["codex"]["codex_reset_monitor"])

    def test_invalid_legacy_sources(self):
        for sources in ["codex-resets.com", "disabled-codex-resets.com.nope", {}, 1, []]:
            cfg = schema_defaults()
            cfg["codex"].update(codex_enable=True, codex_reset_monitor=True,
                                codex_reset_push=True, codex_reset_sources=sources)
            migrate_config(cfg)
            self.assertEqual(cfg["codex"]["announcements"], "off")

    def test_split_permissions_and_unified_gate(self):
        for kind, expected in [("off", "custom"), ("inherit", "off"), ("custom", "off")]:
            cfg = schema_defaults()
            cfg["antigravity"]["agy_command"] = "agy"
            cfg["access"].update(whitelist_source=kind, gate_enabled=False)
            migrate_config(cfg)
            self.assertEqual(cfg["access"]["whitelist_source"], expected)

    def test_split_access_with_empty_agy_command(self):
        cfg = schema_defaults()
        cfg["access"].update(whitelist_source="off", gate_enabled=True)
        cfg["antigravity"].update(agy_enable=False, agy_command="", agy_timeout=90)
        cfg["qwen"]["cli_timeout"] = 60
        cfg["codex"]["codex_enable"] = True
        migrate_config(cfg)
        self.assertEqual(cfg["access"]["whitelist_source"], "custom")
        self.assertTrue(cfg["access"]["gate_enabled"])

    def test_restored_provider_settings_without_hidden_subscriptions(self):
        for version in (2, 3):
            cfg = schema_defaults()
            if version == 3:
                migrate_config(cfg)
            cfg["general"]["schema_version"] = version
            cfg["codex"] = schema_defaults()["codex"]
            cfg["codex"].update(codex_enable=True, codex_auto_collect=False, codex_auth_dir="/fake",
                                codex_reset_monitor=True, codex_reset_push=True, codex_weekly_reset_push=True)
            cfg["qwen"] = schema_defaults()["qwen"]
            cfg["qwen"].update(qianwen_command="/fake/bin", qwen_auto_collect=False, qwen_monthly_reset_push=True)
            cfg["access"] = {"gate_enabled": False, "whitelist_source": "off" if version == 3 else "custom"}
            migrate_config(cfg)
            self.assertEqual(cfg["access"]["whitelist_source"], "custom")
            self.assertEqual(get_setting(cfg, "codex", "codex_auth_dir"), "/fake")
            self.assertEqual(get_setting(cfg, "qwen", "qianwen_command"), "/fake/bin")
            self.assertFalse(cfg["qwen"]["qwen_monthly_reset_push"])
            self.assertEqual(cfg["codex"]["announcements"], "off")
            self.assertEqual(cfg["codex"]["reset_windows"], [])
            for provider in ("codex", "qwen"):
                self.assertEqual(cfg[provider]["record_mode"], "manual")
            before = copy.deepcopy(cfg)
            migrate_config(cfg)
            self.assertEqual(cfg, before)

    def test_v2_with_replaced_general_preserves_visible_choices(self):
        cfg = schema_defaults()
        cfg["antigravity"]["agy_timeout"] = 0
        cfg["qwen"]["cli_timeout"] = 0
        cfg["codex"].update(codex_enable=True, codex_auto_collect=False, codex_reset_monitor=True,
                            codex_reset_push=True, codex_weekly_reset_push=True)
        cfg["codex"]["advanced"]["codex_auth_dir"] = "/v2"
        migrate_config(cfg)
        self.assertEqual(cfg["codex"]["record_mode"], "scheduled")
        self.assertEqual(cfg["codex"]["reset_windows"], [])
        self.assertEqual(cfg["codex"]["announcements"], "off")
        self.assertEqual(get_setting(cfg, "codex", "codex_auth_dir"), "/v2")

    def test_offline_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            config = Path("config") / f"{PLUGIN}_config.json"
            db = Path("plugin_data") / PLUGIN / "usage.db"
            (data / config).parent.mkdir(parents=True)
            (data / config).write_text('{"codex_enable": true}')
            store = Store(data / db)
            store.add([agy.Sample("claude", "weekly", "", 15, None, agy.WEEK, 1)])
            store.db.close()
            dst = root / "snapshot"
            backup(data, dst)
            self.assertEqual((dst / config).read_bytes(), (data / config).read_bytes())
            copy = Store(dst / db)
            self.assertEqual(copy.last_ts("claude"), 1)
            copy.db.close()
            with self.assertRaises(FileExistsError):
                backup(data, dst)

    def test_bucket_count_is_across_entire_response(self):
        a = dict(id="A", window="weekly", remaining_fraction=.5)
        b = dict(a, id="B")
        for raw in (frame(a, dict(b, remaining_fraction=None)), frame(a) + "\n" + frame(b)):
            self.assertFalse(agy.parse_agy_output(raw)[0].single_bucket)


class FailureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = int(time.time())
        self.auth = self.root / "auth"
        self.auth.mkdir()
        self.file = self.auth / "codex-demo-plus.json"
        self.file.write_text(json.dumps({"account_id": "demo", "access_token": "placeholder"}))
        self.account = "account-" + hashed("demo")
        self.old = hashed(self.file.name)
        self.plugin = load_plugin(self.root)

    def bot(self, config):
        with patch.object(self.plugin, "_announcement_loop", new_callable=AsyncMock), \
                patch.object(self.plugin, "_reset_loop", new_callable=AsyncMock), \
                patch(self.plugin.__module__ + ".get_astrbot_data_path", return_value=self.root), \
                patch("time.time", return_value=self.now - 100):
            advanced = config.setdefault("codex", {}).setdefault("advanced", {})
            if not advanced.get("codex_auth_dir"):
                advanced["codex_auth_dir"] = str(self.auth)
            advanced["codex_home"] = str(self.root / "local")
            bot = self.plugin(None, config)
        bot.context = Mock(send_message=AsyncMock(return_value=True))
        self.addAsyncCleanup(bot.terminate)
        return bot

    def legacy(self, *, paired=True, delivered=False):
        db = Store(self.root / "plugin_data" / PLUGIN / "usage.db")
        key = self.old + ":5h"
        pending = f"5h:{key}:{self.now - 200}"
        with db.db:
            db.db.executemany("INSERT INTO codex_watch VALUES (?,?)",
                              [(TARGET, self.now - 800), ("source:5h", self.now - 800)])
            db.db.execute("INSERT INTO codex_events(id,announced,kind,url,source,effective,window,plan) "
                          "VALUES (?,?,?,?,?,?,?,?)",
                          (pending, self.now - 200, "5h", "", "5h", None, "5h", ""))
            db.db.execute("INSERT INTO codex_delivery VALUES (?,?,?)",
                          (pending, TARGET, self.now - 150 if delivered else None))
        for ts, deadline in [(self.now - 500, self.now - 200), (self.now - 150, self.now + 30)]:
            db.add([agy.Sample("codex", key, "", 20, deadline, agy.H5, ts)])
            if paired:
                db.add([agy.Sample("codex", self.account + ":weekly", "", 30, self.now + 300, agy.WEEK, ts)])
        db.db.close()
        return self.bot({"codex": {"codex_enable": True, "codex_auto_collect": False, "codex_reset_monitor": True,
                                   "codex_reset_push": True, "codex_reset_sources": [], "codex_5h_reset_push": True,
                                   "codex_reset_targets": [TARGET]}})

    async def test_old_codex_pending_and_future(self):
        b = self.legacy()
        self.assertEqual(b.store.next_deadline("5h", self.now), self.now + 30)
        self.assertEqual(len(b.store.pending_resets()), 1)
        self.assertIn(self.account, b.store.pending_resets()[0][1].key)
        await b._push_resets()
        b._queue_due("codex", *b._route("codex"), self.now + 40)
        await b._push_resets()
        await b._push_resets()
        self.assertEqual(b.context.send_message.await_count, 2)

    async def test_old_codex_sent_receipt_not_replayed(self):
        b = self.legacy(delivered=True)
        await b._push_resets()
        b.context.send_message.assert_not_awaited()
        key, sent = b.store.db.execute("SELECT event_id, sent FROM codex_delivery").fetchone()
        self.assertIn(self.account, key)
        self.assertIsNotNone(sent)

    async def test_unverified_old_codex_waits_for_live_confirmation(self):
        b = self.legacy(paired=False)
        self.assertTrue(b._codex_unresolved)
        await b._push_resets()
        b.context.send_message.assert_not_awaited()
        self.assertIsNone(b.store.next_deadline("5h", self.now))
        snapshot = CodexSnapshot((CodexAccount(self.old, "plus", {"5h": {"reset_at": self.now+30}},
                                               self.now, weekly_account_key=self.account),), {})
        b._clean_codex_reminders(snapshot)
        self.assertEqual(b.store.next_deadline("5h", self.now), self.now + 30)

    async def test_removed_account_and_directory_outage(self):
        b = self.legacy()
        self.auth.rename(self.root / "missing")
        await b._push_resets()
        self.assertEqual(len(b.store.pending_resets()), 1)
        self.auth.mkdir()
        await b._push_resets()
        self.assertEqual(b.store.pending_resets(), [])
        b.context.send_message.assert_not_awaited()

    async def test_read_error_does_not_block_deadline(self):
        b = self.bot(all_platforms("scheduled", True))
        a = CodexAccount(self.old, "plus", {"weekly": {"used_percent": 12, "reset_at": self.now + 60}},
                         self.now, weekly_account_key=self.account)
        with patch.object(b._codex, "collect", return_value=CodexSnapshot((a,), {})), \
                patch.object(b.store, "last_ts", side_effect=sqlite3.OperationalError):
            await b._codex_collect_once(force=True)
        self.assertEqual(b.store.next_deadline("weekly", self.now), self.now + 60)

    async def test_failure_is_per_batch(self):
        cfg = all_platforms("off", True)
        cfg["codex"]["announcements"] = "push"
        b = self.bot(cfg)
        b.store.record_events([Reset("x:99", self.now - 60, "regular", "", "codex-resets.com")],
                              {TARGET}, self.now)
        b._save("claude", [agy.Sample("claude", "weekly", "", 10, self.now - 20, agy.WEEK, self.now - 80)])
        b.context.send_message.side_effect = [False, True]
        await b._push_resets()
        await b._push_resets()
        self.assertEqual(b.context.send_message.await_count, 2)
        self.assertEqual([e.source for _, e in b.store.pending_resets()], ["codex-resets.com"])

    async def test_receipt_retry_does_not_resend(self):
        b = self.bot(all_platforms("off", True))
        b._save("claude", [agy.Sample("claude", "weekly", "", 10, self.now - 20, agy.WEEK, self.now - 80)])
        with patch.object(b.store, "mark_resets_sent", side_effect=sqlite3.OperationalError):
            await b._push_resets()
        b._retries.clear()
        await b._push_resets()
        self.assertEqual(b.store.pending_resets(), [])
        b.context.send_message.assert_awaited_once()

    async def test_no_unverified_scheduled_notice(self):
        b = self.bot({"codex": {"announcements": "push", "codex_reset_targets": [TARGET]}})
        source = "codex-resets.com"
        plan = Reset("scheduled:x:99", self.now - 120, "regular", "", source, self.now + 3600)
        b.store.record_events([plan], {TARGET}, self.now, status_source=source)
        await b._push_resets()
        b.store.record_events([], {TARGET}, self.now, status_source=source)
        b._verified_sources.add(source)
        await b._push_resets()
        b.context.send_message.assert_not_awaited()
        self.assertFalse(b.store.pending_resets())

    async def test_bad_target_and_dormant_codex_path(self):
        cfg = schema_defaults()
        cfg["codex"]["advanced"]["codex_auth_dir"] = "~missing-user-123456/test"
        cfg["codex"]["announcements"] = "collect"
        cfg["claude"].update(enable_claude=True, reset_windows=["weekly"], record_mode="off",
                             claude_reset_targets=["test:WrongType:42"])
        b = self.bot(cfg)
        self.assertIsNone(b._codex_client)
        self.assertIsNone(b._claude_task)
        self.assertIsNotNone(b._announcement_task)
        self.assertTrue(b._issues)

    async def test_unsupported_platform(self):
        b = self.bot(all_platforms("off", True))
        b._save("claude", [agy.Sample("claude", "weekly", "", 10, self.now - 20, agy.WEEK, self.now - 80)])
        b.context.send_message.side_effect = NotImplementedError
        await b._push_resets()
        await b._push_resets()
        b.context.send_message.assert_awaited_once()
        self.assertIn(TARGET, b._unsupported_targets)

    async def test_claude_deadline_without_usage(self):
        b = self.bot(all_platforms("scheduled", True))
        raw = json.dumps({"seven_day": {"utilization": None, "resets_at": self.now+45}}).encode()
        with patch.object(claude_collectors, "_claude_token", return_value="fake"), \
                patch.object(claude_collectors.urllib.request, "urlopen", return_value=BytesIO(raw)):
            await b._collect_quota("claude", "claude")
        self.assertEqual(b.store.next_deadline("claude:weekly", self.now), self.now+45)
        self.assertEqual(b.store.since(0), {})

    async def test_partial_agy_and_cache(self):
        b = self.bot(all_platforms("off", True))
        partial = dict(id="same", window="weekly")
        good = dict(partial, reset_time=self.now+50)
        with patch.object(agy, "run_agy", side_effect=[frame(good), frame(partial),
                          frame(dict(good, remaining_fraction=.5))]) as fetch:
            for _ in range(3):
                await b._collect_quota("antigravity", "agy", min_gap=180)
                self.assertEqual(b.store.next_deadline("antigravity:weekly:", self.now), self.now+50)
            self.assertEqual(fetch.await_count, 3)
        self.assertTrue(b._live_samples["antigravity"])

    async def test_idle_never_creates_due_notice(self):
        cfg = all_platforms("manual", True)
        cfg["antigravity"]["reset_windows"] = ["5h"]
        b = self.bot(cfg)
        raw = frame(dict(id="a", window="5h", remaining_fraction=1, reset_time=self.now+agy.H5))
        with patch.object(agy, "run_agy", return_value=raw):
            await b._collect_quota("antigravity", "agy")
        self.assertTrue(pace.is_idle(b._agy_series()["antigravity", "gemini:5h"], self.now))
        b._queue_due("antigravity", *b._route("antigravity"), self.now+agy.H5+10)
        self.assertFalse(b.store.pending_resets())

    async def test_expired_codex_is_unknown_and_throttled(self):
        b = self.bot(all_platforms("manual", False))
        a = CodexAccount("a", "plus", {"5h": {"reset_at": self.now-1, "used_percent": 100}}, self.now)
        with patch.object(b._codex, "_fetch_accounts", return_value=(a,)) as fetch:
            for _ in range(2):
                snapshot = await b._codex.collect()
                self.assertFalse(snapshot.accounts[0].windows)
                self.assertIn("未知", snapshot.accounts[0].message)
            fetch.assert_awaited_once()

    async def test_nonrenewing_expiry(self):
        end = datetime.fromtimestamp(self.now+86400, timezone.utc).isoformat().replace("+00:00", ".000Z")
        status = {"individual": {"status": "active", "autoRenew": {"enabled": False}, "period": {"end": end},
                                 "monthlyCredits": {"usedPct": 22, "resetTime": end}}}
        with patch.object(qw, "fetch_json", side_effect=[{}, status, {}, {}]):
            r = await qw.collect("fake")
        self.assertIsNone(r["monthly_reset_at"])
        self.assertIn("订阅到期", qwen_report.render(r, self.now))
        self.assertNotIn("月度重置", qwen_report.render(r, self.now))
        spec = qwen_report._curve_spec(r, [qw.quota_sample(r, self.now)], self.now, timezone.utc)
        self.assertIn("到期", spec.subtitle[1])


    async def test_bad_file_does_not_block_known_account(self):
        b = self.legacy()
        (self.auth / "codex-bad.json").write_text("{")
        await b._push_resets()
        self.assertFalse(b._codex.inventory_complete)
        b.context.send_message.assert_awaited_once()

    async def test_same_filename_replaced_account_invalidates_cache(self):
        b = self.bot(all_platforms("manual", True))
        a = CodexAccount(self.old, "plus", {"5h": {"used_percent": 9, "reset_at": self.now+60}},
                         self.now, weekly_account_key=self.account)
        with patch.object(b._codex, "_fetch_accounts", side_effect=[(a,), ()]) as fetch:
            await b._codex.collect()
            self.file.write_text(json.dumps({"account_id": "other", "access_token": "placeholder"}))
            self.assertEqual((await b._codex.collect()).accounts, ())
            self.assertEqual(fetch.await_count, 2)

    async def test_renamed_auth_only_newest_deadline_survives_v2_repair(self):
        db = Store(self.root / "plugin_data" / PLUGIN / "usage.db")
        with db.db:
            db.db.execute("INSERT INTO quota_migrations VALUES ('deadlines')")
            db.db.execute("INSERT INTO codex_watch VALUES ('source:5h',?)", (self.now-500,))
        for key, ts, delay in [(hashed("old.json"), self.now-90, 35), (self.old, self.now-60, 240)]:
            db.add([agy.Sample("codex", key + ":5h", "", 30, self.now+delay, agy.H5, ts),
                    agy.Sample("codex", self.account + ":weekly", "", 35, self.now+300, agy.WEEK, ts)])
        db.db.close()
        cfg = all_platforms("manual", True)
        cfg["codex"]["reset_windows"] = ["5h"]
        b = self.bot(cfg)
        self.assertEqual(b.store.next_deadline("5h", self.now), self.now+240)

    async def test_v2_does_not_restore_superseded_deadline_over_live_plan(self):
        db = Store(self.root / "plugin_data" / PLUGIN / "usage.db")
        with db.db:
            db.db.execute("INSERT INTO quota_migrations VALUES ('deadlines')")
            db.db.execute("INSERT INTO codex_watch VALUES ('source:5h',?)", (self.now-500,))
            db.db.execute("INSERT INTO quota_deadlines VALUES ('5h',?,?,'')",
                          (self.account + ":5h", self.now+180))
        db.add([agy.Sample("codex", self.old + ":5h", "", 30, self.now+20, agy.H5, self.now-60),
                agy.Sample("codex", self.account + ":weekly", "", 35, self.now+300, agy.WEEK, self.now-60)])
        db.db.close()
        cfg = all_platforms("manual", True)
        cfg["codex"]["reset_windows"] = ["5h"]
        b = self.bot(cfg)
        self.assertEqual(b.store.next_deadline("5h", self.now), self.now+180)

    async def test_expired_online_does_not_shadow_fallback_or_second_file(self):
        b = self.bot(all_platforms("manual", True))
        expired = CodexAccount(self.old, "plus", {"weekly": {"used_percent": 99, "reset_at": self.now-60}},
                               self.now, weekly_account_key=self.account)
        valid = CodexAccount("new", "plus", {"weekly": {"used_percent": 5, "reset_at": self.now+60}},
                             self.now-1, weekly_account_key=self.account)
        local = CodexAccount("local-session", "", valid.windows, self.now-1)
        with patch.object(b._codex, "_fetch_one", side_effect=[expired, expired, valid]), \
                patch.object(b._codex, "_collect_offline_fallback", return_value=local) as fallback:
            self.assertEqual((await b._codex.collect()).accounts, (local,))
            self.assertLessEqual(b._codex._cache[0] - time.monotonic(), 30)
            (self.auth / "codex-other.json").write_bytes(self.file.read_bytes())
            self.assertEqual((await b._codex.collect(force=True)).accounts, (valid,))
            fallback.assert_awaited_once()

    async def test_codex_milliseconds_and_invalid_old_status_time(self):
        raw = {"reset_at": (self.now+90)*1000, "used_percent": False}
        windows = codex_collectors._usage_windows({"rate_limit": {"secondary_window": raw}}, self.now)
        self.assertEqual(windows["weekly"]["reset_at"], self.now+90)
        self.assertIsNone(windows["weekly"]["used_percent"])
        b = self.bot(all_platforms("manual", True))
        event = Mock(message_str="/usage_status", unified_msg_origin=TARGET, send=AsyncMock())
        event.get_messages.return_value = [type("Plain", (), {"text": "/usage_status"})()]
        event.plain_result.side_effect = lambda x: x
        with patch.object(b.store, "next_deadline", side_effect=[1e14, None, None, None]):
            await b.usage_status(event)
        text = event.send.await_args.args[0]
        self.assertIn("截止时间异常", text)
        self.assertIn("Codex", text)

    async def test_partial_quota_does_not_display_another_windows_old_balance(self):
        b = self.bot(all_platforms("scheduled", True))
        b._save("claude", [agy.Sample("claude", "weekly", "", 10, self.now+900, agy.WEEK, self.now-600)])
        live = agy.Sample("claude", "5h", "", 20, self.now+3600, agy.H5, self.now)
        date = agy.Sample("claude-reset", "weekly", "", 0, self.now+7200, agy.WEEK, self.now)
        with patch.object(b, "_collect_claude", return_value=[live, date]):
            await b._collect_quota("claude", "claude")
        self.assertEqual(list(b._quota_series("claude")), [("claude", "5h")])
        self.assertEqual(b.store.next_deadline("claude:weekly", self.now), self.now+7200)
        week = agy.Sample("claude", "weekly", "", 0, self.now+agy.WEEK, agy.WEEK, self.now)
        self.assertFalse(pace.is_idle([week], self.now))

    async def test_qwen_conflicting_parts_and_bad_price(self):
        status = {"individual": {"status": "active", "monthlyCredits": {
            "remainingPct": 75, "resetTime": self.now+60}}}
        plans = {"sections": [{"edition": "individual", "currentPlan": "pro", "currentPlanDetails": {"usedPct": 80},
                  "plans": [{"tier": "pro", "quotaWindows": [{"windowType": "monthly", "totalCredits": 1000}]}]}]}
        for tiers in [{"price": {}}, [{"unit": "USD/1K tokens", "input": 1, "output": 2}]]:
            with patch.object(qw, "fetch_json", side_effect=[{}, status, plans, {"pricing": {"tiers": tiers}}]):
                result = await qw.collect("fake")
            self.assertEqual(result["monthly_reset_at"], self.now+60)
            self.assertIsNone(result["pricing"])
            self.assertEqual(result["plan"]["used_pct"], 80)
            self.assertEqual(result["plan"]["remaining"], 200)
        with patch.object(qw, "fetch_json", side_effect=[{}, qw.CliError("失败"), plans, {}]):
            result = await qw.collect("fake")
        self.assertEqual(result["plan"]["used_pct"], 80)
        self.assertFalse(result.get("monthly_reset_at"))

    async def test_qwen_date_only_does_not_hide_date_or_skip_refresh(self):
        b = self.bot(all_platforms("off", True))
        status = {"individual": {"status": "active", "monthlyCredits": {"resetTime": self.now+60}}}
        with patch.object(qw, "resolve_cli", return_value="fake"), patch.object(
                qw, "fetch_json", side_effect=[{}, {"individual": {"status": "active",
                "monthlyCredits": {"usedPct": 10}}}, {}, {}, status]):
            await b._qwen_result()
            with patch.object(b.store, "next_deadline", side_effect=sqlite3.OperationalError):
                self.assertTrue(await b._qwen_collect_once())
            self.assertIsNone(b._cache)
            self.assertEqual(b.store.next_deadline("qwen:monthly", self.now), self.now+60)
        with patch.object(qw, "fetch_json", return_value=status):
            result = await qw.collect("fake", reminder_only=True)
        self.assertIn("月度重置", qwen_report.render(result))

    async def test_qwen_expiry_and_cancellation_invalidate_cache(self):
        b = self.bot(all_platforms("off", True))
        status = {"individual": {"status": "active", "monthlyCredits": {"usedPct": 50, "resetTime": self.now+60}}}
        cancelled = {"individual": {"status": "expired"}}
        with patch.object(qw, "resolve_cli", return_value="fake"), patch.object(
                qw, "fetch_json", side_effect=[{}, status, {}, {}, cancelled]):
            await b._qwen_result()
            self.assertIsNotNone(b._cache)
            await b._qwen_result(force=True, background=True)
            self.assertIsNone(b._cache)
            self.assertIsNone(b.store.next_deadline("qwen:monthly", self.now))
        status["individual"].update(autoRenew={"enabled": False}, period={"end": self.now+60})
        with patch.object(qw, "resolve_cli", return_value="fake"), patch.object(
                qw, "fetch_json", side_effect=[{}, status, {}, {}, {}, cancelled, {}, {}]) as fetch:
            await b._qwen_result()
            with patch("time.time", return_value=self.now+65):
                await b._qwen_result()
            self.assertEqual(fetch.await_count, 8)
