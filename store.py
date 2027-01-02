from __future__ import annotations

import re
import sqlite3
import time
from pathlib import Path

from .agy_collectors import Sample
from .codex_reset_collectors import Reset, public_target_prefix, quota_reset_source
from .pace import find_prev_cycle, segments


def _old_codex_key(identity: str) -> bool:
    # 旧 5h 使用文件名散列。仅凭文件名无法确认更换认证文件后还是同一账号。
    return bool(re.fullmatch(r"[0-9a-f]{24}", identity))


class Store:
    """采样库（antigravity / claude / qwen / codex 共用一张表，用 provider 字段区分来源）。"""

    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS samples(
                ts REAL, provider TEXT, window TEXT, label TEXT,
                used REAL, resets_at REAL, window_sec INTEGER, quota_multiplier REAL)"""
        )
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(samples)")}
        if "quota_multiplier" not in columns:
            self.db.execute("ALTER TABLE samples ADD COLUMN quota_multiplier REAL")
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_ts ON samples(provider, window, ts)")
        self._watches = set()
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS quota_migrations(name TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS quota_deadlines(
                source TEXT, item TEXT, deadline REAL, label TEXT,
                PRIMARY KEY(source, item, deadline));
            CREATE TABLE IF NOT EXISTS codex_events(
                id TEXT PRIMARY KEY, announced REAL, kind TEXT, url TEXT, source TEXT,
                effective REAL, window TEXT, plan TEXT, post_text TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS codex_delivery(
                event_id TEXT, target TEXT, sent REAL, PRIMARY KEY(event_id, target));
            CREATE TABLE IF NOT EXISTS codex_watch(
                name TEXT PRIMARY KEY, started REAL);
        """)

        if "post_text" not in {row[1] for row in self.db.execute("PRAGMA table_info(codex_events)")}:
            self.db.execute("ALTER TABLE codex_events ADD COLUMN post_text TEXT NOT NULL DEFAULT ''")

    def configure_watch(self, names: set[str], now: float, *, public_push=True):
        self._watches = names
        with self.db:
            previous_5h = self.db.execute("SELECT 1 FROM codex_watch WHERE name='source:5h'").fetchone()
            migrated = self.db.execute(
                "SELECT 1 FROM quota_migrations WHERE name='deadlines'"
            ).fetchone()
            if not migrated:
                # 旧版的 Codex 个人提醒和公告共用订阅时间，升级时保留原有待发消息。
                prefix = "target:codex:"
                self.db.executemany(
                    "INSERT OR IGNORE INTO codex_watch SELECT ?, started FROM codex_watch WHERE name=?",
                    [(name, name[len(prefix):]) for name in names if name.startswith(prefix)],
                )
            for (name,) in self.db.execute("SELECT name FROM codex_watch").fetchall():
                if name not in names:
                    self.db.execute("DELETE FROM codex_watch WHERE name=?", (name,))
            self.db.executemany("INSERT OR IGNORE INTO codex_watch VALUES (?,?)",
                                [(name, now) for name in names])
            self.db.execute("DELETE FROM quota_deadlines WHERE 'source:' || source NOT IN "
                            "(SELECT name FROM codex_watch)")
            if not public_push:
                self.db.execute(
                    "DELETE FROM codex_delivery WHERE sent IS NULL AND event_id IN "
                    "(SELECT id FROM codex_events WHERE source NOT IN ('weekly','5h') AND instr(source, ':')=0)"
                )
            # 首次升级从旧库恢复已知截止时间。只读最新样本，不再追加提醒专用历史。
            if not migrated:
                rows = self.db.execute(
                    "SELECT provider,window,label,0,resets_at,window_sec,MAX(ts) FROM samples "
                    "WHERE provider IN ('codex','claude','qwen-reset','antigravity-reset') "
                    "GROUP BY provider,window"
                )
                for row in rows.fetchall():
                    self._track_deadline(Sample(*row))
                self.db.execute("INSERT INTO quota_migrations VALUES ('deadlines')")
            repair = self.db.execute(
                "INSERT OR IGNORE INTO quota_migrations VALUES ('codex5h-v3')")
            if repair.rowcount and migrated and previous_5h and "source:5h" in names:
                # V2 曾误删旧文件名对应的提醒。只补回仍有效、尚未到期的最新计划。
                rows = self.db.execute(
                    "SELECT window,resets_at,MAX(ts) FROM samples WHERE provider='codex' "
                    "AND window LIKE '%:5h' GROUP BY window HAVING resets_at>?", (now,))
                for key, deadline, ts in rows.fetchall():
                    if not _old_codex_key(key.partition(":")[0]) or deadline <= ts:
                        continue
                    # V2 只提醒模式可能没有更新历史，已核实的当前计划优先。
                    if self.db.execute(
                        "SELECT 1 FROM samples w JOIN quota_deadlines d ON d.item="
                        "replace(w.window, ':weekly', ':5h') WHERE w.provider='codex' "
                        "AND w.window LIKE 'account-%:weekly' AND w.ts=? AND d.source='5h' AND d.deadline>?",
                        (ts, now),
                    ).fetchone():
                        continue
                    self.db.execute("INSERT OR IGNORE INTO quota_deadlines VALUES ('5h',?,?, '')",
                                    (key, deadline))

    def record_events(self, events: list[Reset], targets: set[str], now: float, *, status_source: str = ""):
        starts = dict(self.db.execute("SELECT name, started FROM codex_watch"))
        with self.db:
            if status_source:
                # Rebuild only unsent forecasts from the current status, including cancellations.
                self.db.execute(
                    "DELETE FROM codex_delivery WHERE sent IS NULL AND event_id IN "
                    "(SELECT id FROM codex_events WHERE source=? AND id LIKE 'scheduled:%')",
                    (status_source,),
                )
            for event in events:
                if not now - 30 * 86400 <= event.announced <= now:
                    continue
                if event.scheduled and (not event.effective or event.effective <= now):
                    continue
                inserted = self.db.execute(
                    "INSERT OR IGNORE INTO codex_events VALUES (?,?,?,?,?,?,?,?,?)",
                    (event.key, event.announced, event.kind, event.url, event.source,
                     event.effective, event.window, event.plan, event.post_text),
                )
                if not inserted.rowcount and event.post_text:
                    self.db.execute("UPDATE codex_events SET post_text=? WHERE id=? AND post_text<>?",
                                    (event.post_text, event.key, event.post_text))
                if event.scheduled:
                    # An active plan is relevant even to newly subscribed sessions.
                    self.db.execute("UPDATE codex_events SET effective=? WHERE id=?", (event.effective, event.key))
                    self.db.executemany(
                        "INSERT OR IGNORE INTO codex_delivery VALUES (?,?,NULL)",
                        [(event.key, target) for target in targets],
                    )
                elif inserted.rowcount and event.announced > starts["source:" + event.source]:
                    provider, sep, _ = event.source.partition(":")
                    prefix = "target:codex:" if event.source in ("weekly", "5h") else (
                        f"target:{provider}:" if sep else public_target_prefix(event.source)
                    )
                    self.db.executemany(
                        "INSERT OR IGNORE INTO codex_delivery VALUES (?,?,NULL)",
                        [(event.key, target) for target in targets if event.announced > starts[prefix + target]],
                    )
            self.db.execute("DELETE FROM codex_events WHERE announced < ?", (now - 30 * 86400,))
            self.db.execute("DELETE FROM codex_delivery WHERE event_id NOT IN (SELECT id FROM codex_events)")

    def reset_events(self, since: float, source: str = "codex-resets.com") -> list[Reset]:
        return [Reset(*row) for row in self.db.execute(
            "SELECT * FROM codex_events WHERE source=? "
            "AND id NOT LIKE 'scheduled:%' AND announced >= ? ORDER BY announced DESC", (source, since)
        )]

    def pending_resets(self):
        rows = self.db.execute(
            "SELECT d.target, e.* FROM codex_delivery d JOIN codex_events e ON e.id=d.event_id "
            "JOIN codex_watch w ON w.name='source:' || e.source "
            "JOIN codex_watch t ON t.name=(CASE WHEN e.source IN ('weekly','5h') THEN 'target:codex:' || d.target "
            "WHEN instr(e.source, ':') > 0 "
            "THEN 'target:' || substr(e.source, 1, instr(e.source, ':')) || d.target "
            "WHEN e.source='codex-resets.com' THEN d.target ELSE 'public:' || e.source || ':' || d.target END) "
            "WHERE d.sent IS NULL AND e.announced >= ? AND ((e.id LIKE 'scheduled:%' AND e.effective > ?) OR "
            "(e.id NOT LIKE 'scheduled:%' AND e.announced > w.started AND e.announced > t.started)) "
            "ORDER BY e.announced, e.id LIKE 'scheduled:%'", (time.time() - 30 * 86400, time.time())
        )
        return [(target, Reset(*row)) for target, *row in rows
                if not (row[4] == "5h" and _old_codex_key(row[0].partition(":")[2].partition(":")[0]))]

    def pending_plan(self, key, target, now, effective):
        return self.db.execute(
            "SELECT 1 FROM codex_delivery d JOIN codex_events e ON d.event_id=e.id "
            "WHERE d.event_id=? AND d.target=? AND d.sent IS NULL AND e.effective>? AND e.effective=?",
            (key, target, now, effective),
        ).fetchone() is not None

    def mark_sent(self, key: str, target: str):
        self.mark_resets_sent([key], target)

    def mark_resets_sent(self, keys: list[str], target: str):
        sent = time.time()
        with self.db:
            self.db.executemany("UPDATE codex_delivery SET sent=? WHERE event_id=? AND target=?",
                                [(sent, key, target) for key in keys])

    def add(self, samples: list[Sample], *, save_history: bool = True):
        """单独提交额度历史。到期后即使暂时无法投递，旧截止时间也会保留。"""
        try:
            if save_history:
                with self.db:
                    self.db.executemany(
                        "INSERT INTO samples(ts,provider,window,label,used,resets_at,window_sec,quota_multiplier) "
                        "VALUES (?,?,?,?,?,?,?,?)",
                        [(s.ts, s.provider, s.window, s.label, s.used_pct, s.resets_at, s.window_sec, s.quota_multiplier)
                         for s in samples if not s.provider.endswith("-reset")
                         and (s.provider != "codex" or s.ts > self.last_ts(s.provider, s.window))],
                    )
        finally:
            if self._watches:
                with self.db:
                    for sample in samples:
                        self._track_deadline(sample)

    def _track_deadline(self, sample: Sample):
        key = sample.window
        label = ""
        if sample.provider in ("codex", "codex-reset"):
            identity, _, source = key.rpartition(":")
            if not identity or identity == "local-session" or source not in ("weekly", "5h"):
                return
        elif sample.provider == "antigravity-reset":
            parts = key.split(":", 2)
            if len(parts) != 3:
                return
            window, account, _ = parts
            source = quota_reset_source("antigravity", window, account)
            label = sample.label
        elif sample.provider in ("claude", "claude-reset", "qwen-reset"):
            window, sep, account = key.partition("@")
            source = quota_reset_source(sample.provider.removesuffix("-reset"), window, sep + account)
        else:
            return
        if "source:" + source not in self._watches:
            return
        if not sample.cancel_deadline and (not sample.resets_at or sample.resets_at <= sample.ts):
            return  # 缺失或无法核实的日期不能撤销最后一个有效日期
        # 仅替换未到期的计划。已经到期的行留给队列，避免跨周期采集覆盖它。
        self.db.execute("DELETE FROM quota_deadlines WHERE source=? AND item=? AND deadline>?",
                        (source, key, sample.ts))
        if not sample.cancel_deadline and sample.resets_at and sample.resets_at > sample.ts:
            self.db.execute("INSERT OR IGNORE INTO quota_deadlines VALUES (?,?,?,?)",
                            (source, key, sample.resets_at, label))

    def migrate_codex_keys(self, active: set[str], confirmed=None) -> bool:
        """用旧库同一采集时刻的周样本确认账号，或用当前同一文件的在线截止时间核实。"""
        confirmed = confirmed or {}
        unresolved = False
        with self.db:
            keys = {row[0].partition(":")[0] for row in self.db.execute(
                "SELECT item FROM quota_deadlines WHERE source='5h'")}
            keys.update(row[0].partition(":")[2].partition(":")[0] for row in self.db.execute(
                "SELECT id FROM codex_events WHERE source='5h'"))
            for old in filter(_old_codex_key, keys):
                item = old + ":5h"
                deadlines = {row[0] for row in self.db.execute(
                    "SELECT deadline FROM quota_deadlines WHERE item=?", (item,))}
                deadlines.update(row[0] for row in self.db.execute(
                    "SELECT announced FROM codex_events WHERE source='5h' AND id LIKE ?",
                    ("5h:" + item + ":%",)))
                for deadline in deadlines:
                    matches = self.db.execute(
                        "SELECT s.ts,w.window FROM samples s JOIN samples w ON w.ts=s.ts "
                        "WHERE s.provider='codex' AND s.window=? AND s.resets_at=? "
                        "AND w.provider='codex' AND w.window LIKE 'account-%:weekly' "
                        "AND NOT EXISTS (SELECT 1 FROM samples x WHERE x.provider='codex' "
                        "AND x.window LIKE '%:5h' AND x.ts=s.ts AND x.window<>s.window)",
                        (item, deadline),
                    ).fetchall()
                    ids = {row[1].partition(":")[0] for row in matches}
                    identity = next(iter(ids)) if len(ids) == 1 else confirmed.get((old, deadline))
                    if identity not in active or (ids and identity not in ids):
                        # 已成功投递的历史事件不应反复触发待确认警告。
                        if self.db.execute(
                            "SELECT 1 FROM quota_deadlines WHERE item=? AND deadline=? UNION ALL "
                            "SELECT 1 FROM codex_delivery WHERE event_id=? AND sent IS NULL",
                            (item, deadline, f"5h:{item}:{int(deadline)}"),
                        ).fetchone():
                            unresolved = True
                        continue
                    new_item = identity + ":5h"
                    observed = max((ts for ts, w in matches if w == identity + ":weekly"), default=None)
                    if observed is not None:
                        # 重命名前后的旧窗口可能属于同一账号。新观察在旧截止前已更新计划时，
                        # 丢弃过时的未来日期，不删跨周期尚未入队或未投递的事件。
                        newer = self.db.execute(
                            "SELECT 1 FROM samples s WHERE s.provider='codex' AND s.window LIKE '%:5h' "
                            "AND s.ts>? AND s.ts<? AND s.resets_at>s.ts AND (s.window=? OR EXISTS "
                            "(SELECT 1 FROM samples w WHERE w.provider='codex' AND w.window=? AND w.ts=s.ts)) "
                            "LIMIT 1", (observed, deadline, new_item, identity + ":weekly")).fetchone()
                        if newer:
                            self.db.execute("DELETE FROM quota_deadlines WHERE source='5h' AND item=? AND deadline=?",
                                            (item, deadline))
                    self.db.execute(
                        "UPDATE OR REPLACE quota_deadlines SET item=? WHERE source='5h' AND item=? AND deadline=?",
                        (new_item, item, deadline))
                    key = f"5h:{item}:{int(deadline)}"
                    new_key = f"5h:{new_item}:{int(deadline)}"
                    # 旧版可能已经删除投递凭据，缺少确证时不能重播。
                    if self.db.execute("SELECT 1 FROM codex_events WHERE id=? AND NOT EXISTS "
                                       "(SELECT 1 FROM codex_delivery WHERE event_id=?)", (key, key)).fetchone():
                        continue
                    self.db.execute(
                        "INSERT OR IGNORE INTO codex_events SELECT ?,announced,kind,url,source,effective,window,plan,post_text "
                        "FROM codex_events WHERE id=?", (new_key, key))
                    self.db.execute(
                        "INSERT INTO codex_delivery SELECT ?,target,sent FROM codex_delivery WHERE event_id=? "
                        "ON CONFLICT(event_id,target) DO UPDATE SET sent=COALESCE(sent,excluded.sent)",
                        (new_key, key))
                    self.db.execute("DELETE FROM codex_delivery WHERE event_id=?", (key,))
                    self.db.execute("DELETE FROM codex_events WHERE id=?", (key,))
        return unresolved

    def remove_missing_accounts(self, active: set[str]):
        """认证文件已移除的账号不再提醒，旧额度记录保留。"""
        with self.db:
            for (key,) in self.db.execute(
                "SELECT DISTINCT item FROM quota_deadlines WHERE source IN ('5h','weekly')"
            ).fetchall():
                identity = key.rpartition(":")[0]
                if not _old_codex_key(identity) and identity not in active:
                    self.db.execute("DELETE FROM quota_deadlines WHERE item=?", (key,))
            for (event,) in self.db.execute(
                "SELECT DISTINCT event_id FROM codex_delivery d JOIN codex_events e ON e.id=d.event_id "
                "WHERE d.sent IS NULL AND e.source IN ('5h','weekly')"
            ).fetchall():
                identity = event.partition(":")[2].partition(":")[0]
                if not _old_codex_key(identity) and identity not in active:
                    self.db.execute("DELETE FROM codex_delivery WHERE event_id=? AND sent IS NULL", (event,))

    def next_deadline(self, source: str, now: float) -> float | None:
        rows = self.db.execute("SELECT item,deadline FROM quota_deadlines WHERE source=? AND deadline>? "
                               "ORDER BY deadline", (source, now))
        return next((ts for key, ts in rows if source != "5h" or not _old_codex_key(key.partition(":")[0])), None)

    def since(self, t0: float, providers: tuple[str, ...] | None = None) -> dict[tuple[str, str], list[Sample]]:
        """取 t0 之后的采样；providers 给定时只取这些来源，免得两边串味。"""
        sql = ("SELECT ts, provider, window, label, used, resets_at, window_sec, quota_multiplier FROM samples "
               "WHERE ts >= ?")
        args: list = [t0]
        if providers:
            sql += " AND provider IN (%s)" % ",".join("?" * len(providers))
            args += list(providers)
        sql += " ORDER BY ts"
        rows = self.db.execute(sql, args).fetchall()
        out: dict[tuple[str, str], list[Sample]] = {}
        for ts, p, w, l, u, r, ws, multiplier in rows:
            out.setdefault((p, w), []).append(Sample(p, w, l, u, r, ws, ts, multiplier))
        return out

    def queue_due_resets(self, windows: set[str], targets: set[str], now: float, *,
                         provider: str = "codex", account: str = ""):
        events = []
        processed = []
        for window in windows:
            source = quota_reset_source(provider, window, account)
            rows = self.db.execute(
                "SELECT item,deadline,label FROM quota_deadlines WHERE source=? AND deadline<=?",
                (source, now),
            )
            for key, deadline, label in rows:
                if source == "5h" and _old_codex_key(key.partition(":")[0]):
                    continue
                processed.append((source, key, deadline))
                events.append(Reset(f"{source}:{key}:{int(deadline)}", deadline, window, "",
                                    source, window=window, plan=label))
        if events:
            self.record_events(events, targets, now)
            with self.db:
                self.db.executemany("DELETE FROM quota_deadlines WHERE source=? AND item=? AND deadline=?",
                                    processed)

    def last_ts(self, provider: str, window: str | None = None) -> float:
        sql, args = "SELECT MAX(ts) FROM samples WHERE provider=?", (provider,)
        if window is not None:
            sql += " AND window=?"
            args += (window,)
        r = self.db.execute(sql, args).fetchone()
        return r[0] or 0.0

    def prune(self, keep_days: float, providers: tuple[str, ...] | None = None, now: float | None = None):
        """清理超过 keep_days 的旧采样，但按 (provider, window) 始终保留当前周期与最近一个有效上周期。"""
        now_ts = time.time() if now is None else now
        cutoff = now_ts - keep_days * 86400
        # 只检查确实存在早于 cutoff 采样的 (provider, window)，无旧数据时直接跳过
        sql = "SELECT DISTINCT provider, window FROM samples WHERE ts < ?"
        args: list = [cutoff]
        if providers:
            sql += " AND provider IN (%s)" % ",".join("?" * len(providers))
            args += list(providers)
        targets = self.db.execute(sql, args).fetchall()
        if not targets:
            return
        for p, w in targets:
            rows = self.db.execute(
                "SELECT ts, provider, window, label, used, resets_at, window_sec, quota_multiplier FROM samples "
                "WHERE provider=? AND window=? ORDER BY ts",
                (p, w),
            ).fetchall()
            if not rows:
                continue
            series = [Sample(p, w, l, u, r, ws, ts, multiplier)
                      for ts, _, _, l, u, r, ws, multiplier in rows]
            keep_from = cutoff
            segs = segments(series)
            if segs and series[-1].resets_at and series[-1].resets_at > now_ts:
                keep_from = min(keep_from, segs[-1][0].ts)
            seconds = series[-1].window_sec
            span = 2 * 3600 if seconds == 5 * 3600 else 12 * 3600
            active = series[-1].ts >= cutoff or (series[-1].resets_at or 0) > now_ts
            prev = find_prev_cycle(series, seconds, now_ts, span) if active else None
            if prev is not None:
                keep_from = min(keep_from, prev.samples[0].ts)
            self.db.execute(
                "DELETE FROM samples WHERE provider=? AND window=? AND ts < ?",
                (p, w, keep_from),
            )
        self.db.commit()
