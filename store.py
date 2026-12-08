from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from .agy_collectors import Sample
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
        self.db.commit()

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
