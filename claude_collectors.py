"""Claude Code 的本地凭据读取与额度采集。"""
from __future__ import annotations

import asyncio
import json
import os
import platform
import subprocess
import time
import urllib.request

from .agy_collectors import H5, WEEK, WIN_NAMES, PublicError, Sample, SourceUnavailable, parse_time


def _claude_token(cred_path: str) -> str:
    p = os.path.expanduser(cred_path)
    data = None
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
    elif platform.system() == "Darwin":
        out = subprocess.run(["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
                             capture_output=True, text=True, timeout=10)
        if out.returncode == 0:
            data = json.loads(out.stdout)
    if not data:
        raise SourceUnavailable(f"未找到 Claude Code 凭据：{p}")
    oauth = data.get("claudeAiOauth") or {}
    tok = oauth.get("accessToken")
    if not tok:
        raise PublicError("凭据里没有 accessToken")
    exp = oauth.get("expiresAt")
    if exp and exp / 1000 < time.time():
        raise PublicError("Claude Code token 已过期，在服务器上运行一次 claude 刷新")
    return tok


def _fetch_claude(cred_path: str) -> list[Sample]:
    req = urllib.request.Request(
        "https://api.anthropic.com/api/oauth/usage",
        headers={
            "Authorization": f"Bearer {_claude_token(cred_path)}",
            "anthropic-beta": "oauth-2025-04-20",
            "Content-Type": "application/json",
            "User-Agent": "astrbot-usage-plugin",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.load(r)
    now = time.time()
    out = []
    names = {"five_hour": ("5h", H5), "seven_day": ("weekly", WEEK)}
    for k, v in data.items():
        if not isinstance(v, dict) or v.get("utilization") is None:
            continue
        if k in names:
            wk, ws = names[k]
            label = f"Claude · {WIN_NAMES[wk]}"
        elif k.startswith("seven_day_"):
            wk, ws = k.replace("seven_day_", "weekly-"), WEEK
            label = f"Claude · {wk}"
        else:
            continue
        out.append(Sample("claude", wk, label, float(v["utilization"]), parse_time(v.get("resets_at"), now), ws, now))
    return out


async def collect_claude(cred_path: str) -> list[Sample]:
    return await asyncio.to_thread(_fetch_claude, cred_path)
