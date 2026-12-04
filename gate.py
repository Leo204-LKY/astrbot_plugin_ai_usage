"""白名单门禁。

默认走 own 模式：**独立白名单（请在配置 admin_ids 或白名单文件中填入管理员 QQ）**，私聊群聊只认管理员
能用，不再复用反重力那一批人。判定顺序：

  1) 闸门关闭（whitelist_source=off 或 own+gate_enabled=false） -> 放行（gate_disabled）
  2) sender 在 admins              -> 放行（admin）
  3) 私聊里非 admin                -> 拦（private_not_admin）
  4) sender 在 members             -> 放行（whitelist；own 模式下 members 默认为空）
  5) 其余                          -> 拦（not_whitelisted）

antigravity 模式仍保留（复用反重力干活白名单，语义与 astrbot_plugin_ai_usage 一致），
切回去只要把 whitelist_source 改成 antigravity。每次调用都重新读盘，改了不用重启插件。
本模块不依赖 AstrBot，方便单独跑自检。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

AGY_PLUGIN_NAME = "astrbot_plugin_antigravity"
# 反重力在配置缺失时使用的兜底管理员（与其 _DEFAULT_WORK_ADMIN_IDS 一致）
_DEFAULT_WORK_ADMIN_IDS = ()
# own 模式的兜底管理员（默认留空，由配置 admin_ids 指定）
_OWN_DEFAULT_ADMIN_IDS = ()


def norm_qq(raw) -> str:
    """把任意输入规整成纯数字 QQ 号（5~11 位，其余视为无效），与反重力 _norm_qq 同规则。"""
    s = re.sub(r"\D", "", str(raw if raw is not None else ""))
    if not s or len(s) < 5 or len(s) > 11:
        return ""
    return s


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


def agy_config_path(data_path: str | Path) -> Path:
    return Path(data_path) / "config" / f"{AGY_PLUGIN_NAME}_config.json"


def agy_whitelist_path(data_path: str | Path, agy_cfg: dict) -> Path:
    """反重力白名单文件：优先配置里的 work_whitelist_file，其次插件默认 data_dir。"""
    candidates = []
    raw = str(agy_cfg.get("work_whitelist_file", "") or "").strip()
    if raw:
        p = Path(raw).expanduser()
        candidates.append(p if p.is_absolute() else Path.cwd() / p)
    candidates.append(Path(data_path) / "plugin_data" / AGY_PLUGIN_NAME / "work_whitelist.json")
    for c in candidates:
        try:
            if c.exists():
                return c
        except Exception:
            continue
    return candidates[0]


def _sets_from_whitelist(wl_file: Path, extra_admin_ids=(), default_admins=_DEFAULT_WORK_ADMIN_IDS) -> tuple[set, set]:
    """返回 (admins, members)；members 已剔除 admins。"""
    admins: set[str] = set()
    members: set[str] = set()
    data = _read_json(Path(wl_file))
    for x in data.get("admins") or []:
        n = norm_qq(x)
        if n:
            admins.add(n)
    for item in data.get("members") or []:
        if isinstance(item, dict):
            mid = norm_qq(item.get("id") or item.get("qq"))
        else:
            mid = norm_qq(item)
        if mid:
            members.add(mid)
    if isinstance(extra_admin_ids, (list, tuple, set)):
        parts = [str(x) for x in extra_admin_ids]
    else:
        parts = re.split(r"[,，;；\s]+", str(extra_admin_ids or ""))
    for p in parts:
        n = norm_qq(p)
        if n:
            admins.add(n)
    if not admins:
        admins = set(default_admins)
    members -= admins
    return admins, members


def check_permission(
    sender_id,
    is_private: bool = False,
    *,
    source: str = "own",
    data_path: str | Path,
    whitelist_file: str = "",
    admin_ids=(),
    gate_enabled: bool = True,
) -> tuple[bool, str]:
    """返回 (能不能用 /qwen, 原因)。

    原因取值：admin / whitelist / not_whitelisted / private_not_admin /
    gate_disabled / unknown_sender。
    """
    source = str(source or "own").strip().lower()

    if source == "off":
        return True, "gate_disabled"

    if source == "antigravity":
        agy_cfg = _read_json(agy_config_path(data_path))
        if not bool(agy_cfg.get("work_gate_enabled", True)):
            return True, "gate_disabled"
        sid = norm_qq(sender_id)
        if not sid:
            return False, "unknown_sender"
        admins, members = _sets_from_whitelist(
            agy_whitelist_path(data_path, agy_cfg), agy_cfg.get("work_admin_ids", "")
        )
        if sid in admins:
            return True, "admin"
        if is_private:
            return False, "private_not_admin"
        if sid in members:
            return True, "whitelist"
        return False, "not_whitelisted"

    # own：用本插件自己的白名单（文件格式与反重力一致）
    if not gate_enabled:
        return True, "gate_disabled"
    sid = norm_qq(sender_id)
    if not sid:
        return False, "unknown_sender"
    raw = str(whitelist_file or "").strip()
    if raw:
        p = Path(raw).expanduser()
        p = p if p.is_absolute() else Path.cwd() / p
    else:
        p = Path(data_path) / "plugin_data" / "astrbot_plugin_ai_usage" / "work_whitelist.json"
    admins, members = _sets_from_whitelist(p, admin_ids, _OWN_DEFAULT_ADMIN_IDS)
    if sid in admins:
        return True, "admin"
    if is_private:
        return False, "private_not_admin"
    if sid in members:
        return True, "whitelist"
    return False, "not_whitelisted"
