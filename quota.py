"""按采样时间选择已知的周额度倍率。"""
from __future__ import annotations

import json
import math
from datetime import datetime


def _read_rules(config: str, identity_field: str) -> list:
    if config.lstrip().startswith("["):
        return json.loads(config)
    rules = []
    for line in config.splitlines():
        if not line.strip():
            continue
        name, start, multiplier = (part.strip() for part in line.split("|"))
        rules.append({identity_field: name, "from": start, "multiplier": float(multiplier)})
    return rules


class QuotaMultipliers:
    def __init__(self, config: str, identity_field: str):
        self.rules: dict[str, list[tuple[float, float]]] = {}
        rows = _read_rules(config, identity_field)
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("倍率规则必须为 JSON 对象")
            identity = row.get(identity_field)
            start = row.get("from")
            multiplier = row.get("multiplier")
            if not isinstance(identity, str) or not identity.strip():
                raise ValueError(f"倍率规则缺少 {identity_field}")
            if not isinstance(start, str):
                raise ValueError("倍率规则缺少生效时间 from")
            dt = datetime.fromisoformat(start.replace("Z", "+00:00"))
            if dt.utcoffset() is None:
                raise ValueError("倍率生效时间必须带时区")
            if type(multiplier) not in (int, float) or not math.isfinite(multiplier) or multiplier <= 0:
                raise ValueError("倍率必须为有限的正数")
            self.rules.setdefault(identity.strip(), []).append((dt.timestamp(), multiplier))
        for rules in self.rules.values():
            rules.sort(key=lambda rule: rule[0], reverse=True)
            if len({start for start, _ in rules}) != len(rules):
                raise ValueError("同一套餐或账户的倍率生效时间不能重复")

    def at(self, identity: str, ts: float) -> float | None:
        return next((multiplier for start, multiplier in self.rules.get(identity, ()) if start <= ts), None)
