"""AstrBot 在插件启动前按 schema 补齐并裁剪配置，旧根字段须保留到完成迁移。"""
from __future__ import annotations

import copy
import json
import logging
from collections.abc import Mapping
from pathlib import Path

PROVIDERS = {
    "antigravity": ("agy", "agy_enable", "Antigravity"),
    "claude": ("claude", "enable_claude", "Claude Code"),
    "qwen": ("qwen", "qwen_enable", "千问"),
    "codex": ("codex", "codex_enable", "Codex"),
}
_VERSION = 3
_SECTIONS = ("general", "access", *PROVIDERS)
_DOMAIN = "codex-resets.com"


def get_setting(config, section, key, default=None):
    group = config.get(section)
    if isinstance(group, Mapping):
        advanced = group.get("advanced")
        if isinstance(advanced, Mapping) and key in advanced:
            return advanced[key]
        if key in group:
            return group[key]
    return config.get(key, default)


def _import_flat(config):
    """识别实际存在的历史格式。新装时隐藏字段的默认值不能开启任何平台。"""
    oldest = bool(config.get("interval_minutes") or config.get("enable_antigravity")
                  or config.get("enable_codex") or config.get("allowed_users"))
    classic = bool(config.get("period") or config.get("estimate_model"))
    if not (oldest or classic or config.get("agy_command") or config.get("codex_enable")
            or config.get("agy_enable") or config.get("enable_claude") or config.get("admin_ids")
            or config.get("gate_enabled") is False or config.get("qianwen_command")):
        return
    schema = json.loads(Path(__file__).with_name("_conf_schema.json").read_text(encoding="utf-8"))
    flat = {k: config[k] for k in schema if k not in _SECTIONS and k in config}
    for section in _SECTIONS:
        group = config[section]
        for key, field in schema[section]["items"].items():
            if key in flat and (key not in group or group[key] == field.get("default")):
                group[key] = flat[key]
    if oldest and not classic:
        access = config["access"]
        ids = flat.get("allowed_users") or []
        access.update(admin_ids=ids, whitelist_source="custom" if ids else "off")
        config["antigravity"]["agy_enable"] = bool(flat.get("enable_antigravity"))
        config["codex"]["codex_enable"] = bool(flat.get("enable_codex"))
        # 最早版本仅读取本地会话，升级不能意外启动在线查询。
        config["codex"].setdefault("advanced", {})["offline_only"] = True
        for provider in ("antigravity", "claude", "codex"):
            prefix = PROVIDERS[provider][0]
            for key in ("interval_minutes", "rate_lookback_hours", "retention_days"):
                if flat.get(key):
                    config[provider][prefix + "_" + key] = flat[key]
    elif classic:
        # 0.4 至 1.0.0 的千问没有独立开关，查询一直可用，自动更新另行控制。
        config["qwen"]["qwen_enable"] = True
        for suffix in ("interval_minutes", "rate_lookback_hours", "retention_days"):
            if flat.get("agy_" + suffix):
                config["claude"]["claude_" + suffix] = flat["agy_" + suffix]
    for key in flat:
        config[key] = copy.deepcopy(schema[key]["default"])


def _upgrade_provider(config, section, prefix, *, import_subscriptions=True):
    group = config[section]

    def old(key, default=None):
        return group.get(key, config.get(key, default))

    if not old(prefix + "_auto_collect", True) and group.get("record_mode", "scheduled") == "scheduled":
        group["record_mode"] = "manual"

    push = import_subscriptions
    if section == "codex" and import_subscriptions:
        monitor = old("codex_enable") is True and old("codex_reset_monitor") is True
        push = monitor and old("codex_reset_push") is True
        sources = old("codex_reset_sources", [_DOMAIN])
        if monitor and not isinstance(sources, list):
            logging.getLogger("astrbot").warning("旧版 Codex 公告来源格式异常，未订阅公告")
        if monitor and isinstance(sources, list) and _DOMAIN in sources:
            if group.get("announcements", "off") == "off":
                group["announcements"] = "push" if push else "collect"
    if section != "qwen" and push and not group.get("reset_windows"):
        windows = [w for w in ("5h", "weekly") if old(f"{prefix}_{w}_reset_push") is True]
        if windows:
            group["reset_windows"] = windows

    advanced = group.get("advanced", {})
    for key in advanced:
        if group.get(key) and group[key] != -1:
            advanced[key] = group[key]
    if section == "qwen":
        for key, default in (("estimate_cache_hit", 0.93), ("estimate_output_ratio", 0.008)):
            try:
                value = float(old(key, default))
            except (ValueError, TypeError, OverflowError):
                continue
            if value != default and 0 <= value <= 1:
                group.setdefault("advanced", {})[key + "_percent"] = round(value * 100, 8)


def _legacy_projection(section, group, prefix):
    """只向旧版能够表达的字段写回。新版运行时不读取这些影子开关。"""
    advanced = group.get("advanced", {})
    for key in advanced.keys() & group.keys():
        group[key] = advanced[key]
    if section in ("codex", "qwen"):
        group[prefix + "_auto_collect"] = group.get("record_mode", "scheduled") == "scheduled"
    if section == "qwen":
        for key in ("estimate_cache_hit", "estimate_output_ratio"):
            if key + "_percent" in advanced:
                try:
                    value = float(advanced[key + "_percent"])
                    if 0 <= value <= 100:
                        group[key] = round(value / 100, 10)
                except (TypeError, ValueError, OverflowError):
                    pass
        return
    # 旧版不能表示分开的收件人和只提醒模式。消费后关闭旧订阅入口，
    # 避免恢复单个分组或临时降级时重放已经关闭的推送。
    for window in ("5h", "weekly"):
        group[f"{prefix}_{window}_reset_push"] = False
    if section == "codex":
        group["codex_reset_sources"] = []
        group["codex_reset_monitor"] = False
        group["codex_reset_push"] = False


def migrate_config(config):
    """任一分组已迁移时，恢复旧分组不得重新解释旧开关或扩大权限。"""
    before = copy.deepcopy(dict(config))
    for section in _SECTIONS:
        config.setdefault(section, {})
    versions = [config[section].get("schema_version") for section in _SECTIONS]
    # V2 只给 general 写版本。替换了 general 后，通过迁走的隐藏字段识别 V2。
    # V3 缺失时填 -1 来区分 V2 已消费的 0，不能把刚补齐的默认值当成迁移证据。
    has_version = any(isinstance(v, int) and v >= _VERSION for v in versions)
    v2 = versions[0] == 2 or (config["antigravity"].get("agy_timeout") == 0
                             and config["qwen"].get("cli_timeout") == 0
                             and config["codex"].get("codex_home") == ""
                             and config["antigravity"].get("agy_command") == "")
    migrated = v2 or has_version
    access = config["access"]
    if not migrated:
        # 早期各指令权限不同，off 只开放千问，不能顺带公开其余平台。
        old_group = (config["antigravity"].get("agy_timeout", -1) != -1
                     or config["qwen"].get("cli_timeout", -1) != -1
                     or bool(config["antigravity"].get("agy_command")))
        split_access = (bool(config.get("period") or config.get("estimate_model")) or (
            old_group and config["claude"].get("claude_rate_lookback_hours") == 0
            and access.get("whitelist_source") not in ("inherit", "custom")))
        _import_flat(config)
        if not get_setting(config, "access", "gate_enabled", True) and not split_access:
            access["whitelist_source"] = "off"
        elif split_access and access.get("whitelist_source") in ("off", "antigravity"):
            access["whitelist_source"] = "custom"
            logging.getLogger("astrbot").warning("旧版各指令权限不同，已限制为插件白名单，请核对查询权限")
    elif has_version and not access.get("schema_version") and access.get("whitelist_source") == "off":
        access["whitelist_source"] = "custom"
        logging.getLogger("astrbot").warning("仅恢复了旧权限分组，已限制为插件白名单，请核对查询权限")
    if config["claude"].get("claude_rate_lookback_hours") == 0:
        config["claude"]["claude_rate_lookback_hours"] = 24
    for section, (prefix, _, _) in PROVIDERS.items():
        group = config[section]
        # V2 迁走的路径、超时等字段已清空。仍有值说明单独恢复了旧分组。
        old_fields = any(group.get(k) and group[k] != -1 for k in group.get("advanced", {}))
        if not migrated:
            _upgrade_provider(config, section, prefix)
        elif not group.get("schema_version") and (has_version or old_fields):
            # 只恢复了旧账号分组时，保留连接参数和手动采集选择，避免重新启用隐藏推送。
            _upgrade_provider(config, section, prefix, import_subscriptions=False)
            if section == "qwen" and group.get("qwen_monthly_reset_push"):
                group["qwen_monthly_reset_push"] = False
                logging.getLogger("astrbot").warning("仅恢复了旧千问分组，请核对是否需要重新订阅月度提醒")
    access["gate_enabled"] = True
    source = access.get("whitelist_source")
    if source in ("own", "antigravity"):
        access["whitelist_source"] = "custom" if source == "own" else "inherit"
    for section, (prefix, _, _) in PROVIDERS.items():
        _legacy_projection(section, config[section], prefix)
    for section in _SECTIONS:
        config[section]["schema_version"] = _VERSION
    save = getattr(config, "save_config", None)
    if callable(save) and before != config:
        try:
            save()
        except OSError:
            logging.getLogger("astrbot").warning("额度监控配置暂时无法写回，本次已在内存中完成迁移")
