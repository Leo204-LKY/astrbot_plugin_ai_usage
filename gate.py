"""白名单门禁。

统一控制 /agy、/claude、/qwen、/codex 的使用权限，仅读取 AstrBot 管理员状态与本插件本地配置，
不依赖其他第三方插件。判定顺序：

  1) 闸门关闭（whitelist_source=off 或 gate_enabled=false） -> 放行（gate_disabled）
  2) inherit 模式下 sender 为 AstrBot 管理员               -> 放行（bot_admin）
  3) sender 在本插件 admins（admin_ids + 白名单文件 admins）-> 放行（admin）
  4) 私聊里非 admin                                         -> 拦（private_not_admin）
  5) sender 在本插件白名单文件 members                       -> 放行（whitelist）
  6) 其余                                                   -> 拦（not_whitelisted）

支持三种模式：
  - inherit（默认；兼容旧值 antigravity）：继承 AstrBot 管理员并叠加本插件白名单
  - custom（兼容旧值 own）：仅使用本插件配置的 admin_ids 和白名单文件，不自动放行 AstrBot 管理员
  - off：关闭限制，所有人可用

每次调用都重新读盘，改了白名单文件不用重启插件。本模块不依赖 AstrBot，方便单独跑自检。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

_DEFAULT_ADMIN_IDS = ()


def _identity(raw, platform: str) -> str:
    """旧版裸 QQ 号仅匹配 OneBot，其他平台必须显式指定。"""
    if isinstance(raw, dict):
        raw = raw.get("id") or raw.get("qq")
    if type(raw) not in (str, int):
        return ""
    value = str(raw).strip()
    if ":" in value:
        prefix, _, uid = value.partition(":")
        return uid.strip() if platform and prefix.strip().lower() == platform else ""
    if platform == "aiocqhttp" and re.fullmatch(r"[0-9]{5,11}", value):
        return value
    return ""


def _read_json(path: Path) -> dict:
    """读 JSON；配置文件可能带 UTF-8 BOM，统一用 utf-8-sig。"""
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                return data
    except Exception:
        # 读不出来就当空配置，交给调用方按 fail-closed 处理
        return {}
    return {}


def _sets_from_whitelist(
    wl_file: Path,
    platform: str,
    extra_admin_ids=(),
    default_admins=_DEFAULT_ADMIN_IDS,
) -> tuple[set[str], set[str]]:
    """返回 (admins, members)；members 已剔除 admins。"""
    admins: set[str] = set()
    members: set[str] = set()
    data = _read_json(Path(wl_file))
    for field, target in (("admins", admins), ("members", members)):
        values = data.get(field)
        if isinstance(values, list):
            target.update(uid for item in values if (uid := _identity(item, platform)))
    if isinstance(extra_admin_ids, (list, tuple, set)):
        parts = [str(x) for x in extra_admin_ids]
    else:
        parts = re.split(r"[,，;；\s]+", str(extra_admin_ids or ""))
    for p in parts:
        n = _identity(p, platform)
        if n:
            admins.add(n)
    if not admins:
        admins = set(default_admins)
    members -= admins
    return admins, members


def _normalize_source(source: str) -> str:
    s = str(source or "inherit").strip().lower()
    if s == "antigravity":
        return "inherit"
    if s == "own":
        return "custom"
    if s in ("inherit", "custom", "off"):
        return s
    return "inherit"


def check_permission(
    sender_id,
    is_private: bool = False,
    *,
    source: str = "inherit",
    data_path: str | Path,
    whitelist_file: str = "",
    admin_ids=(),
    gate_enabled: bool = True,
    is_bot_admin: bool = False,
    platform: str = "aiocqhttp",
) -> tuple[bool, str]:
    """返回 (是否允许使用指令, 原因)。

    原因取值：bot_admin / admin / whitelist / not_whitelisted /
    private_not_admin / gate_disabled / unknown_sender。
    """
    mode = _normalize_source(source)

    if mode == "off" or not gate_enabled:
        return True, "gate_disabled"

    if mode == "inherit" and is_bot_admin:
        return True, "bot_admin"

    platform = str(platform or "").strip().lower()
    sid = str(sender_id).strip() if type(sender_id) in (str, int) else ""
    if not sid or not platform:
        return False, "unknown_sender"

    raw = str(whitelist_file or "").strip()
    if raw:
        p = Path(raw).expanduser()
        p = p if p.is_absolute() else Path.cwd() / p
    else:
        p = Path(data_path) / "plugin_data" / "astrbot_plugin_ai_usage" / "work_whitelist.json"

    admins, members = _sets_from_whitelist(p, platform, admin_ids, _DEFAULT_ADMIN_IDS)
    if sid in admins:
        return True, "admin"
    if is_private:
        return False, "private_not_admin"
    if sid in members:
        return True, "whitelist"
    return False, "not_whitelisted"
