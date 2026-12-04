from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from .collectors import Sample


class Store:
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

    def since(self, t0: float) -> dict[tuple[str, str], list[Sample]]:
        rows = self.db.execute(
            "SELECT ts, provider, window, label, used, resets_at, window_sec FROM samples "
            "WHERE ts >= ? ORDER BY ts", (t0,)
        ).fetchall()
        out: dict[tuple[str, str], list[Sample]] = {}
        for ts, p, w, l, u, r, ws in rows:
            out.setdefault((p, w), []).append(Sample(p, w, l, u, r, ws, ts))
        return out

    def last_ts(self, provider: str) -> float:
        r = self.db.execute("SELECT MAX(ts) FROM samples WHERE provider=?", (provider,)).fetchone()
        return r[0] or 0.0

    def prune(self, keep_days: float):
        self.db.execute("DELETE FROM samples WHERE ts < ?", (time.time() - keep_days * 86400,))
        self.db.commit()
