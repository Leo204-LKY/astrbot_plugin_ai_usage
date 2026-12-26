from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from .agy_collectors import Sample
from .codex_reset_collectors import Reset, quota_reset_source
from .pace import find_prev_cycle, segments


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
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS codex_events(
                id TEXT PRIMARY KEY, announced REAL, kind TEXT, url TEXT, source TEXT,
                effective REAL, window TEXT, plan TEXT);
            CREATE TABLE IF NOT EXISTS codex_delivery(
                event_id TEXT, target TEXT, sent REAL, PRIMARY KEY(event_id, target));
            CREATE TABLE IF NOT EXISTS codex_watch(
                name TEXT PRIMARY KEY, started REAL);
        """)

    def configure_watch(self, names: set[str], now: float):
        with self.db:
            for (name,) in self.db.execute("SELECT name FROM codex_watch").fetchall():
                if name not in names:
                    self.db.execute("DELETE FROM codex_watch WHERE name=?", (name,))
            self.db.executemany("INSERT OR IGNORE INTO codex_watch VALUES (?,?)",
                                [(name, now) for name in names])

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
                    "INSERT OR IGNORE INTO codex_events VALUES (?,?,?,?,?,?,?,?)",
                    (event.key, event.announced, event.kind, event.url, event.source,
                     event.effective, event.window, event.plan),
                )
                if event.scheduled:
                    # An active plan is relevant even to newly subscribed sessions.
                    self.db.execute("UPDATE codex_events SET effective=? WHERE id=?", (event.effective, event.key))
                    self.db.executemany(
                        "INSERT OR IGNORE INTO codex_delivery VALUES (?,?,NULL)",
                        [(event.key, target) for target in targets],
                    )
                elif inserted.rowcount and event.announced > starts["source:" + event.source]:
                    provider, sep, _ = event.source.partition(":")
                    prefix = f"target:{provider}:" if sep else ""
                    self.db.executemany(
                        "INSERT OR IGNORE INTO codex_delivery VALUES (?,?,NULL)",
                        [(event.key, target) for target in targets if event.announced > starts[prefix + target]],
                    )
            self.db.execute("DELETE FROM codex_events WHERE announced < ?", (now - 30 * 86400,))
            self.db.execute("DELETE FROM codex_delivery WHERE event_id NOT IN (SELECT id FROM codex_events)")

    def reset_events(self, since: float) -> list[Reset]:
        return [Reset(*row) for row in self.db.execute(
            "SELECT * FROM codex_events WHERE source NOT IN ('weekly','5h') AND instr(source, ':')=0 "
            "AND id NOT LIKE 'scheduled:%' AND announced >= ? ORDER BY announced DESC", (since,)
        )]

    def pending_resets(self):
        rows = self.db.execute(
            "SELECT d.target, e.* FROM codex_delivery d JOIN codex_events e ON e.id=d.event_id "
            "JOIN codex_watch w ON w.name='source:' || e.source "
            "JOIN codex_watch t ON t.name=(CASE WHEN instr(e.source, ':') > 0 "
            "THEN 'target:' || substr(e.source, 1, instr(e.source, ':')) || d.target ELSE d.target END) "
            "WHERE d.sent IS NULL AND ((e.id LIKE 'scheduled:%' AND e.effective > ?) OR "
            "(e.id NOT LIKE 'scheduled:%' AND e.announced > w.started AND e.announced > t.started)) "
            "ORDER BY e.announced, e.id LIKE 'scheduled:%'", (time.time(),)
        )
        return [(target, Reset(*row)) for target, *row in rows]

    def mark_sent(self, key: str, target: str):
        self.mark_resets_sent([key], target)

    def mark_resets_sent(self, keys: list[str], target: str):
        sent = time.time()
        with self.db:
            self.db.executemany("UPDATE codex_delivery SET sent=? WHERE event_id=? AND target=?",
                                [(sent, key, target) for key in keys])

    def add(self, samples: list[Sample]):
        self.db.executemany(
            "INSERT INTO samples(ts, provider, window, label, used, resets_at, window_sec, quota_multiplier) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [(s.ts, s.provider, s.window, s.label, s.used_pct, s.resets_at, s.window_sec, s.quota_multiplier)
             for s in samples],
        )
        self.db.commit()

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
        for window in windows:
            source = quota_reset_source(provider, window, account)
            if provider in ("claude", "qwen"):
                rows = self.db.execute(
                    "SELECT window, resets_at, ts, '' FROM samples WHERE provider=? AND window=? "
                    "ORDER BY ts DESC, rowid DESC LIMIT 1",
                    ("qwen-reset" if provider == "qwen" else provider, window),
                )
            elif provider == "antigravity":
                rows = self.db.execute(
                    "SELECT window, resets_at, MAX(ts), label FROM samples "
                    "WHERE provider='antigravity-reset' AND window LIKE ? GROUP BY window",
                    (f"{window}:{account}:%",),
                )
            else:
                rows = self.db.execute(
                    "SELECT window, resets_at, MAX(ts), '' FROM samples WHERE provider='codex' "
                    "AND window LIKE ? AND window != ? GROUP BY window",
                    ("%:" + window, "local-session:" + window),
                )
            for key, deadline, observed, label in rows:
                if deadline and observed < deadline <= now:
                    events.append(Reset(f"{source}:{key}:{int(deadline)}", deadline, window, "",
                                        source, window=window, plan=label))
        if events:
            self.record_events(events, targets, now)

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
            if segs:
                keep_from = min(keep_from, segs[-1][0].ts)
            prev = find_prev_cycle(series, series[-1].window_sec, now_ts)
            if prev is not None:
                keep_from = min(keep_from, prev.samples[0].ts)
            self.db.execute(
                "DELETE FROM samples WHERE provider=? AND window=? AND ts < ?",
                (p, w, keep_from),
            )
        self.db.commit()
