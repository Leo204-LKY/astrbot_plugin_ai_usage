from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from .agy_collectors import Sample


class Store:
    """采样库（antigravity / claude / qwen / codex 共用一张表，用 provider 字段区分来源）。"""

    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS samples(
                ts REAL, provider TEXT, window TEXT, label TEXT,
                used REAL, resets_at REAL, window_sec INTEGER)"""
        )
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_ts ON samples(provider, window, ts)")
        self.db.commit()

    def add(self, samples: list[Sample]):
        self.db.executemany(
            "INSERT INTO samples VALUES (?,?,?,?,?,?,?)",
            [(s.ts, s.provider, s.window, s.label, s.used_pct, s.resets_at, s.window_sec) for s in samples],
        )
        self.db.commit()

    def since(self, t0: float, providers: tuple[str, ...] | None = None) -> dict[tuple[str, str], list[Sample]]:
        """取 t0 之后的采样；providers 给定时只取这些来源，免得两边串味。"""
        sql = ("SELECT ts, provider, window, label, used, resets_at, window_sec FROM samples "
               "WHERE ts >= ?")
        args: list = [t0]
        if providers:
            sql += " AND provider IN (%s)" % ",".join("?" * len(providers))
            args += list(providers)
        sql += " ORDER BY ts"
        rows = self.db.execute(sql, args).fetchall()
        out: dict[tuple[str, str], list[Sample]] = {}
        for ts, p, w, l, u, r, ws in rows:
            out.setdefault((p, w), []).append(Sample(p, w, l, u, r, ws, ts))
        return out

    def last_ts(self, provider: str) -> float:
        r = self.db.execute("SELECT MAX(ts) FROM samples WHERE provider=?", (provider,)).fetchone()
        return r[0] or 0.0

    def prune(self, keep_days: float, providers: tuple[str, ...] | None = None):
        sql = "DELETE FROM samples WHERE ts < ?"
        args: list = [time.time() - keep_days * 86400]
        if providers:
            sql += " AND provider IN (%s)" % ",".join("?" * len(providers))
            args += list(providers)
        self.db.execute(sql, args)
        self.db.commit()
