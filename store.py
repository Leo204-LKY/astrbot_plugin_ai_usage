from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sqlite3
import threading
import time

from .agy_collectors import Sample
from .pace import find_prev_cycle, segments


@dataclass(frozen=True)
class FamilyEvent:
    """单条脱敏后的家庭成员模型调用事件（从中转服务端同步而来）。"""

    member: str
    device_id: str
    conv_hash: str
    step_index: int
    ts: float
    model: str
    model_group: str
    input_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    device_name: str = ""
    relay_id: int | None = None
    received_at: float = 0.0


class Store:
    """采样库（antigravity / claude / qwen / codex 共用 samples 表，家庭事件存在 family_events 表）。"""

    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        with self._lock:
            self.db.execute("PRAGMA busy_timeout=5000")
            self.db.execute(
                """CREATE TABLE IF NOT EXISTS samples(
                    ts REAL, provider TEXT, window TEXT, label TEXT,
                    used REAL, resets_at REAL, window_sec INTEGER, quota_multiplier REAL)"""
            )
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(samples)")}
            if "quota_multiplier" not in columns:
                self.db.execute("ALTER TABLE samples ADD COLUMN quota_multiplier REAL")
            self.db.execute("CREATE INDEX IF NOT EXISTS idx_ts ON samples(provider, window, ts)")

            self.db.execute(
                """CREATE TABLE IF NOT EXISTS family_events(
                    relay_id INTEGER,
                    member TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    device_name TEXT NOT NULL DEFAULT '',
                    conv_hash TEXT NOT NULL,
                    step_index INTEGER NOT NULL,
                    ts REAL NOT NULL,
                    model TEXT NOT NULL DEFAULT '',
                    model_group TEXT NOT NULL,
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    received_at REAL NOT NULL,
                    UNIQUE(conv_hash, step_index)
                )"""
            )
            self.db.execute(
                "CREATE INDEX IF NOT EXISTS idx_family_group_ts ON family_events(model_group, ts)"
            )
            self.db.execute("CREATE INDEX IF NOT EXISTS idx_family_ts ON family_events(ts)")

            self.db.execute(
                """CREATE TABLE IF NOT EXISTS sync_state(
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )"""
            )
            self.db.commit()

    def close(self) -> None:
        with self._lock:
            self.db.close()

    def add(self, samples: list[Sample]):
        with self._lock:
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
        with self._lock:
            rows = self.db.execute(sql, args).fetchall()
        out: dict[tuple[str, str], list[Sample]] = {}
        for ts, p, w, l, u, r, ws, multiplier in rows:
            out.setdefault((p, w), []).append(Sample(p, w, l, u, r, ws, ts, multiplier))
        return out

    def last_ts(self, provider: str, window: str | None = None) -> float:
        sql, args = "SELECT MAX(ts) FROM samples WHERE provider=?", (provider,)
        if window is not None:
            sql += " AND window=?"
            args += (window,)
        with self._lock:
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
        with self._lock:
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

    # ------------------------------------------------------------ 家庭成员事件与同步游标

    def add_family_events(self, events: list[FamilyEvent]) -> int:
        if not events:
            return 0
        inserted = 0
        with self._lock:
            cur = self.db.cursor()
            for ev in events:
                cur.execute(
                    """INSERT OR IGNORE INTO family_events(
                           relay_id, member, device_id, device_name, conv_hash, step_index,
                           ts, model, model_group,
                           input_tokens, cache_read_tokens, output_tokens, received_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        ev.relay_id,
                        ev.member,
                        ev.device_id,
                        ev.device_name,
                        ev.conv_hash,
                        ev.step_index,
                        ev.ts,
                        ev.model,
                        ev.model_group,
                        ev.input_tokens,
                        ev.cache_read_tokens,
                        ev.output_tokens,
                        ev.received_at or ev.ts,
                    ),
                )
                if cur.rowcount == 1:
                    inserted += 1
            self.db.commit()
        return inserted

    def family_events_between(
        self,
        model_group: str | None,
        t0: float,
        t1: float,
    ) -> list[FamilyEvent]:
        sql = (
            "SELECT relay_id, member, device_id, device_name, conv_hash, step_index, "
            "ts, model, model_group, input_tokens, cache_read_tokens, output_tokens, received_at "
            "FROM family_events WHERE ts >= ? AND ts <= ?"
        )
        args: list = [t0, t1]
        if model_group is not None:
            sql += " AND model_group = ?"
            args.append(model_group)
        sql += " ORDER BY ts ASC, step_index ASC"
        with self._lock:
            rows = self.db.execute(sql, args).fetchall()
        return [
            FamilyEvent(
                relay_id=r[0],
                member=r[1],
                device_id=r[2],
                device_name=r[3],
                conv_hash=r[4],
                step_index=int(r[5]),
                ts=float(r[6]),
                model=r[7],
                model_group=r[8],
                input_tokens=int(r[9]),
                cache_read_tokens=int(r[10]),
                output_tokens=int(r[11]),
                received_at=float(r[12]),
            )
            for r in rows
        ]

    def family_device_activity(self, since_ts: float) -> list[dict]:
        """返回按 (member, device_id) 聚合的近期活跃信息，便于别名合并后精确统计设备数。"""
        with self._lock:
            rows = self.db.execute(
                """SELECT member, device_id, MAX(device_name), COUNT(*),
                          MAX(ts), MAX(received_at),
                          SUM(input_tokens), SUM(cache_read_tokens), SUM(output_tokens)
                   FROM family_events
                   WHERE ts >= ?
                   GROUP BY member, device_id""",
                (since_ts,),
            ).fetchall()
        return [
            {
                "member": r[0],
                "device_id": r[1],
                "device_name": r[2] or "",
                "events_count": int(r[3] or 0),
                "last_event_ts": float(r[4]) if r[4] is not None else 0.0,
                "last_sync_ts": float(r[5]) if r[5] is not None else 0.0,
                "input_tokens": int(r[6] or 0),
                "cache_read_tokens": int(r[7] or 0),
                "output_tokens": int(r[8] or 0),
            }
            for r in rows
        ]

    def prune_family_events(self, keep_days: float, now: float | None = None) -> int:
        now_ts = time.time() if now is None else now
        cutoff = now_ts - max(14.0, keep_days) * 86400.0
        with self._lock:
            cur = self.db.execute(
                "DELETE FROM family_events WHERE ts < ? AND received_at < ?",
                (cutoff, cutoff),
            )
            deleted = cur.rowcount or 0
            self.db.commit()
        return int(deleted)

    def get_sync_state(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self.db.execute("SELECT value FROM sync_state WHERE key = ?", (key,)).fetchone()
        return str(row[0]) if row is not None else default

    def set_sync_state(self, key: str, value: str) -> None:
        with self._lock:
            self.db.execute(
                "INSERT INTO sync_state(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )
            self.db.commit()
