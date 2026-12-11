"""家庭共享 Antigravity 周额度池同步与分账归因引擎（不依赖 AstrBot，可单独测试）。

核心原理：
1. 官方共享总表由 AstrBot 本机采集，先经过 pace.settle_segment() 抹平「多扣后返还」尖峰；
2. 各成员设备的脱敏 Token 调用事件由独立中转服务通过单调递增 after_id 游标增量拉回；
3. 按总表时间片把每个真实净增量 ΔU 归属给该时段活跃成员（单人 100% 精确归属，
   多人并发按加权 Token 拆分，附带官方扣费延迟容忍缓冲，无插件活动则归入「未追踪」）；
4. 每次查询均从原始总表与原始事件动态重算，离线补传与返还到账后自动校正。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from hashlib import sha256
import json
import math
import re
import time
from typing import Any
import urllib.parse
import urllib.request

from .agy_collectors import WEEK, Sample
from .pace import is_idle, segments, settle_segment
from .store import FamilyEvent, Store

UNTRACKED_NAME = "未追踪"
UNTRACKED_COLOR = "#8E8E93"
UNTRACKED_HIDE_THRESHOLD = 0.5  # 未追踪占比低于 0.5% 时在图上自动隐藏
EVENT_CLOCK_SLACK_SEC = 15.0
DEFAULT_SYNC_LAG_SEC = 45 * 60.0
DEFAULT_WEIGHTS = {"input": 1.0, "cache_read": 0.1, "output": 5.0}

# 暗色背景高对比度成员色板（避开 Gemini 蓝 #4285F4、Claude 绿 #10A37F 与重置红 #ff453a）
MEMBER_PALETTE: tuple[str, ...] = (
    "#FFB340",  # 琥珀橙
    "#FF5CA8",  # 亮玫红
    "#40D9FF",  # 天青蓝
    "#BF7FFF",  # 薰衣草紫
    "#A8E84C",  # 青柠绿
    "#FF7A59",  # 珊瑚橘
    "#FFE066",  # 柠檬黄
    "#5CE1B8",  # 薄荷青
    "#FF85C0",  # 樱花粉
    "#70A1FF",  # 矢车菊蓝
)

_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{3})$")


def _parse_json_dict(raw: str) -> tuple[dict[str, Any], str]:
    text = str(raw or "").strip()
    if not text:
        return {}, ""
    try:
        obj = json.loads(text)
    except ValueError as exc:
        return {}, f"JSON 解析失败：{exc}"
    if not isinstance(obj, dict):
        return {}, "配置必须为 JSON 对象"
    return obj, ""


@dataclass(frozen=True)
class FamilyConfig:
    enabled: bool = False
    relay_url: str = ""
    relay_key: str = ""
    proxy_url: str = ""
    aliases: dict[str, str] = field(default_factory=dict)  # lowercase raw -> canonical name
    colors: dict[str, str] = field(default_factory=dict)   # lowercase canonical -> #RRGGBB
    input_weight: float = DEFAULT_WEIGHTS["input"]
    cache_read_weight: float = DEFAULT_WEIGHTS["cache_read"]
    output_weight: float = DEFAULT_WEIGHTS["output"]
    sync_lag_sec: float = DEFAULT_SYNC_LAG_SEC

    @property
    def is_active(self) -> bool:
        return bool(self.enabled and self.relay_url and self.relay_key)

    @property
    def relay_scope(self) -> str:
        """用于隔离不同中转服务/租户缓存事件的单向哈希标识（绝不落盘明文密钥）。"""
        if not self.relay_url:
            return ""
        material = f"{self.relay_url}\n{self.relay_key}".encode("utf-8")
        return sha256(material).hexdigest()[:24]

    @classmethod
    def from_raw(
        cls,
        *,
        enabled: bool = False,
        relay_url: str = "",
        relay_key: str = "",
        proxy_url: str = "",
        aliases_json: str = "",
        colors_json: str = "",
        token_weights_json: str = "",
        sync_lag_minutes: Any = 45.0,
    ) -> tuple["FamilyConfig", list[str]]:
        warnings: list[str] = []

        aliases: dict[str, str] = {}
        raw_aliases, err = _parse_json_dict(aliases_json)
        if err:
            warnings.append(f"agy_family_aliases 无效，已忽略（{err}）")
        else:
            for k, v in raw_aliases.items():
                ks = str(k or "").strip()
                vs = str(v or "").strip()
                if ks and vs:
                    aliases[ks.lower()] = vs

        colors: dict[str, str] = {}
        raw_colors, err = _parse_json_dict(colors_json)
        if err:
            warnings.append(f"agy_family_colors 无效，已忽略（{err}）")
        else:
            for k, v in raw_colors.items():
                ks = str(k or "").strip()
                vs = str(v or "").strip()
                if ks and _HEX_COLOR_RE.match(vs):
                    colors[ks.lower()] = vs

        w_in = DEFAULT_WEIGHTS["input"]
        w_cache = DEFAULT_WEIGHTS["cache_read"]
        w_out = DEFAULT_WEIGHTS["output"]
        raw_weights, err = _parse_json_dict(token_weights_json)
        if err:
            warnings.append(f"agy_family_token_weights 无效，已使用默认权重（{err}）")
        else:
            for key, attr in (("input", "in"), ("cache_read", "cache"), ("output", "out")):
                if key in raw_weights and not isinstance(raw_weights[key], bool):
                    try:
                        val = float(raw_weights[key])
                        if math.isfinite(val) and val >= 0:
                            if attr == "in":
                                w_in = val
                            elif attr == "cache":
                                w_cache = val
                            else:
                                w_out = val
                    except (TypeError, ValueError):
                        pass

        lag_min = 45.0
        if sync_lag_minutes is not None and str(sync_lag_minutes).strip() != "":
            if isinstance(sync_lag_minutes, bool):
                warnings.append("agy_family_sync_lag_minutes 无效，已使用默认值 45 分钟")
            else:
                try:
                    parsed_lag = float(sync_lag_minutes)
                    if math.isfinite(parsed_lag) and parsed_lag >= 1:
                        lag_min = parsed_lag
                    else:
                        warnings.append("agy_family_sync_lag_minutes 必须 >= 1，已使用默认值 45 分钟")
                except (TypeError, ValueError):
                    warnings.append("agy_family_sync_lag_minutes 格式无效，已使用默认值 45 分钟")

        cfg = cls(
            enabled=bool(enabled),
            relay_url=str(relay_url or "").strip().rstrip("/"),
            relay_key=str(relay_key or "").strip(),
            proxy_url=str(proxy_url or "").strip(),
            aliases=aliases,
            colors=colors,
            input_weight=w_in,
            cache_read_weight=w_cache,
            output_weight=w_out,
            sync_lag_sec=lag_min * 60.0,
        )
        return cfg, warnings

    def canonical_member(self, raw_name: str) -> str:
        name = str(raw_name or "").strip()
        if not name:
            return UNTRACKED_NAME
        return self.aliases.get(name.lower(), name)

    def event_weight(self, ev: FamilyEvent) -> float:
        w = (
            max(0, ev.input_tokens) * self.input_weight
            + max(0, ev.cache_read_tokens) * self.cache_read_weight
            + max(0, ev.output_tokens) * self.output_weight
        )
        return w if w > 0 else 100.0


def assign_member_colors(members: list[str], cfg: FamilyConfig) -> dict[str, str]:
    """为规范成员名分配稳定、高对比度的折线颜色（支持自定义色覆盖）。"""
    unique = sorted({m for m in members if m and m != UNTRACKED_NAME})
    out: dict[str, str] = {}
    used: set[str] = set()

    for m in unique:
        custom = cfg.colors.get(m.lower())
        if custom:
            out[m] = custom
            used.add(custom.lower())

    available = [c for c in MEMBER_PALETTE if c.lower() not in used] or list(MEMBER_PALETTE)
    idx = 0
    for m in unique:
        if m in out:
            continue
        out[m] = available[idx % len(available)]
        idx += 1
    out[UNTRACKED_NAME] = UNTRACKED_COLOR
    return out


@dataclass
class MemberCurve:
    name: str
    color: str
    points: list[tuple[float, float]]
    total_pct: float
    share_pct: float
    is_untracked: bool = False
    input_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    event_count: int = 0
    device_count: int = 0
    last_event_ts: float = 0.0


@dataclass
class FamilyBreakdown:
    group: str
    cycle_start: float
    cycle_end: float | None
    total_used_pct: float
    idle: bool
    members: list[MemberCurve]            # 仅真实成员（按 total_pct 降序）
    untracked: MemberCurve | None         # 未追踪曲线（无论大小均保留）

    @property
    def chart_curves(self) -> list[MemberCurve]:
        """图卡上实际绘制的折线（成员线 + >=0.5% 的未追踪灰虚线）。"""
        curves = [m for m in self.members if m.total_pct >= 0.05]
        if self.untracked is not None and self.untracked.total_pct >= UNTRACKED_HIDE_THRESHOLD:
            curves.append(self.untracked)
        return curves


def attribute_weekly_cycle(
    group: str,
    series: list[Sample],
    events: list[FamilyEvent],
    cfg: FamilyConfig,
    now: float,
    color_map: dict[str, str] | None = None,
) -> FamilyBreakdown | None:
    """对单个周额度池的当前周期执行「先逆向结算抹平返还、再按时间片分账」。"""
    if not series:
        return None
    segs = segments(series)
    if not segs:
        return None
    raw_seg = segs[-1]
    settled = settle_segment(raw_seg)
    cur = settled[-1]
    wsec = cur.window_sec or WEEK
    cycle_end = cur.resets_at
    cycle_start = (cycle_end - wsec) if cycle_end else settled[0].ts
    if len(segs) >= 2 and not is_idle(segs[-2], segs[-2][-1].ts):
        # 防止提前重置时把上一周期的成员事件串入新周期
        cycle_start = max(cycle_start, segs[-2][-1].ts)

    if is_idle(raw_seg, now):
        return FamilyBreakdown(
            group=group,
            cycle_start=cycle_start,
            cycle_end=cycle_end,
            total_used_pct=0.0,
            idle=True,
            members=[],
            untracked=None,
        )

    # 归一化事件成员名并过滤至当前周期时间范围
    has_prev_non_idle = len(segs) >= 2 and not is_idle(segs[-2], segs[-2][-1].ts)
    win_start = cycle_start if has_prev_non_idle else (min(cycle_start, settled[0].ts) - cfg.sync_lag_sec)
    win_end = settled[-1].ts + EVENT_CLOCK_SLACK_SEC
    norm_events: list[tuple[float, int, str, FamilyEvent]] = []
    stats_by_member: dict[str, dict[str, Any]] = {}

    for ev in events:
        if ev.ts < win_start or ev.ts > win_end:
            continue
        member = cfg.canonical_member(ev.member)
        norm_events.append((ev.ts, ev.step_index, member, ev))
        if ev.ts >= min(cycle_start, settled[0].ts) - 60.0:
            st = stats_by_member.setdefault(
                member,
                {
                    "input_tokens": 0,
                    "cache_read_tokens": 0,
                    "output_tokens": 0,
                    "event_count": 0,
                    "devices": set(),
                    "last_event_ts": 0.0,
                },
            )
            st["input_tokens"] += max(0, ev.input_tokens)
            st["cache_read_tokens"] += max(0, ev.cache_read_tokens)
            st["output_tokens"] += max(0, ev.output_tokens)
            st["event_count"] += 1
            if ev.device_id:
                st["devices"].add(ev.device_id)
            if ev.ts > st["last_event_ts"]:
                st["last_event_ts"] = ev.ts

    norm_events.sort(key=lambda item: (item[0], item[1]))

    all_members = sorted({m for _, _, m, _ in norm_events if m != UNTRACKED_NAME})
    colors = dict(color_map) if color_map else assign_member_colors(all_members, cfg)
    for m in all_members:
        if m not in colors:
            colors.update(assign_member_colors(list(colors.keys()) + all_members, cfg))

    cum: dict[str, float] = {m: 0.0 for m in all_members}
    untracked_cum = 0.0
    pending: dict[str, float] = {}
    last_pending_ts: dict[str, float] = {}
    ev_idx = 0
    n_ev = len(norm_events)

    ts_list: list[float] = []
    member_hist: dict[str, list[float]] = {m: [] for m in all_members}
    untracked_hist: list[float] = []

    for i, sample in enumerate(settled):
        t_cur = sample.ts
        t_prev = settled[i - 1].ts if i > 0 else cycle_start
        delta = max(0.0, sample.used_pct) if i == 0 else max(0.0, sample.used_pct - settled[i - 1].used_pct)

        # 吸收截至 t_cur + slack 的全部成员调用权重
        cutoff_ev = t_cur + EVENT_CLOCK_SLACK_SEC
        while ev_idx < n_ev and norm_events[ev_idx][0] <= cutoff_ev:
            ev_ts, _, m, ev_obj = norm_events[ev_idx]
            ev_idx += 1
            if m == UNTRACKED_NAME:
                continue
            pending[m] = pending.get(m, 0.0) + cfg.event_weight(ev_obj)
            if ev_ts > last_pending_ts.get(m, -1.0):
                last_pending_ts[m] = ev_ts

        # 仅淘汰早于上一采样且超过延迟容忍窗口的陈旧权重；本采样区间内的新事件永不过期
        if i > 0 and pending:
            expired = [
                m
                for m, lts in last_pending_ts.items()
                if lts <= t_prev and (t_cur - lts) > cfg.sync_lag_sec
            ]
            for m in expired:
                pending.pop(m, None)
                last_pending_ts.pop(m, None)

        if delta > 0.0:
            total_w = sum(pending.values())
            if total_w > 0.0:
                for m, w in pending.items():
                    cum[m] = cum.get(m, 0.0) + delta * (w / total_w)
                pending.clear()
                last_pending_ts.clear()
            else:
                untracked_cum += delta

        ts_list.append(t_cur)
        for m in all_members:
            member_hist[m].append(cum[m])
        untracked_hist.append(untracked_cum)

    total_used = float(cur.used_pct)
    denom = total_used if total_used > 1e-9 else 1.0

    member_curves: list[MemberCurve] = []
    for m in all_members:
        m_total = cum[m]
        st = stats_by_member.get(m, {})
        member_curves.append(
            MemberCurve(
                name=m,
                color=colors.get(m, MEMBER_PALETTE[0]),
                points=list(zip(ts_list, member_hist[m])),
                total_pct=m_total,
                share_pct=(m_total / denom * 100.0) if total_used > 1e-9 else 0.0,
                is_untracked=False,
                input_tokens=int(st.get("input_tokens", 0)),
                cache_read_tokens=int(st.get("cache_read_tokens", 0)),
                output_tokens=int(st.get("output_tokens", 0)),
                event_count=int(st.get("event_count", 0)),
                device_count=len(st.get("devices") or ()),
                last_event_ts=float(st.get("last_event_ts", 0.0)),
            )
        )
    member_curves.sort(key=lambda c: (-c.total_pct, -c.event_count, c.name))

    untracked_curve = MemberCurve(
        name=UNTRACKED_NAME,
        color=UNTRACKED_COLOR,
        points=list(zip(ts_list, untracked_hist)),
        total_pct=untracked_cum,
        share_pct=(untracked_cum / denom * 100.0) if total_used > 1e-9 else 0.0,
        is_untracked=True,
    )

    return FamilyBreakdown(
        group=group,
        cycle_start=cycle_start,
        cycle_end=cycle_end,
        total_used_pct=total_used,
        idle=False,
        members=member_curves,
        untracked=untracked_curve,
    )


def build_family_breakdowns(
    store: Store,
    agy_series: dict[tuple[str, str], list[Sample]],
    cfg: FamilyConfig,
    now: float,
    groups: tuple[str, ...] = ("gemini", "claude-gpt"),
) -> dict[str, FamilyBreakdown]:
    """为所有存在每周采样的模型池计算家庭分账，确保同一成员跨面板使用完全一致的颜色。"""
    if not cfg.is_active:
        return {}

    # 预先收集近期所有规范成员名，保证 Gemini 与 Claude/GPT 面板上同一成员颜色一致
    raw_by_group: dict[str, tuple[list[Sample], list[FamilyEvent]]] = {}
    all_names: set[str] = set()

    for group in groups:
        sw = agy_series.get(("antigravity", f"{group}:weekly"), [])
        if not sw:
            continue
        segs = segments(sw)
        if not segs:
            continue
        raw_seg = segs[-1]
        cur = raw_seg[-1]
        wsec = cur.window_sec or WEEK
        c_start = (cur.resets_at - wsec) if cur.resets_at else raw_seg[0].ts
        t0 = min(c_start, raw_seg[0].ts) - cfg.sync_lag_sec
        t1 = cur.ts + EVENT_CLOCK_SLACK_SEC
        evs = store.family_events_between(group, t0, t1, relay_scope=cfg.relay_scope)
        raw_by_group[group] = (sw, evs)
        for ev in evs:
            name = cfg.canonical_member(ev.member)
            if name != UNTRACKED_NAME:
                all_names.add(name)

    color_map = assign_member_colors(sorted(all_names), cfg)
    out: dict[str, FamilyBreakdown] = {}
    for group, (sw, evs) in raw_by_group.items():
        bd = attribute_weekly_cycle(group, sw, evs, cfg, now, color_map=color_map)
        if bd is not None:
            out[group] = bd
    return out


def aggregate_member_activity(
    store: Store,
    cfg: FamilyConfig,
    since_ts: float,
) -> dict[str, dict[str, Any]]:
    """按规范成员名聚合近期设备数、总事件数和最后同步/活跃时间（跨模型池，按当前中转隔离）。"""
    rows = store.family_device_activity(since_ts, relay_scope=cfg.relay_scope)
    merged: dict[str, dict[str, Any]] = {}
    for row in rows:
        name = cfg.canonical_member(row["member"])
        entry = merged.setdefault(
            name,
            {
                "member": name,
                "devices": set(),
                "events_count": 0,
                "last_event_ts": 0.0,
                "last_sync_ts": 0.0,
                "input_tokens": 0,
                "cache_read_tokens": 0,
                "output_tokens": 0,
            },
        )
        if row["device_id"]:
            entry["devices"].add(row["device_id"])
        entry["events_count"] += int(row["events_count"])
        entry["last_event_ts"] = max(entry["last_event_ts"], float(row["last_event_ts"]))
        entry["last_sync_ts"] = max(entry["last_sync_ts"], float(row["last_sync_ts"]))
        entry["input_tokens"] += int(row["input_tokens"])
        entry["cache_read_tokens"] += int(row["cache_read_tokens"])
        entry["output_tokens"] += int(row["output_tokens"])

    for entry in merged.values():
        entry["device_count"] = len(entry.pop("devices"))
    return merged


# ------------------------------------------------------------ 中转服增量同步客户端


@dataclass
class RelaySyncResult:
    ok: bool
    fetched: int = 0
    inserted: int = 0
    error: str = ""
    synced_at: float = 0.0


def _urllib_get_json(url: str, headers: dict[str, str], timeout: float, proxy_url: str = "") -> dict[str, Any]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else {}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies))
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        if not (200 <= resp.status < 300):
            raise RuntimeError(f"HTTP {resp.status}: {raw[:160]}")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise RuntimeError("中转返回非 JSON 对象")
        return data


class RelayClient:
    """从中转服务端按 after_id 游标增量拉取成员用量事件并写入本地 Store。"""

    def __init__(self, cfg: FamilyConfig, timeout: float = 15.0):
        self.cfg = cfg
        self.timeout = timeout
        self._lock = asyncio.Lock()
        self.last_sync_ts: float = 0.0
        self.last_error: str = ""

    async def _get_json(self, url: str, headers: dict[str, str]) -> dict[str, Any]:
        try:
            import aiohttp
        except ImportError:
            return await asyncio.to_thread(_urllib_get_json, url, headers, self.timeout, self.cfg.proxy_url)

        timeout_obj = aiohttp.ClientTimeout(total=self.timeout)
        async with aiohttp.ClientSession(timeout=timeout_obj) as session:
            async with session.get(
                url,
                headers=headers,
                proxy=self.cfg.proxy_url or None,
            ) as resp:
                text = await resp.text()
                if resp.status == 401:
                    raise RuntimeError("中转鉴权失败（401），请核对 agy_family_relay_key")
                if not (200 <= resp.status < 300):
                    raise RuntimeError(f"HTTP {resp.status}: {text[:160]}")
                data = json.loads(text)
                if not isinstance(data, dict):
                    raise RuntimeError("中转返回非 JSON 对象")
                return data

    async def sync_to_store(self, store: Store, *, min_gap: float = 0.0) -> RelaySyncResult:
        if not self.cfg.is_active:
            return RelaySyncResult(ok=True, synced_at=self.last_sync_ts)

        async with self._lock:
            now = time.time()
            if min_gap > 0 and self.last_sync_ts > 0 and (now - self.last_sync_ts) < min_gap:
                return RelaySyncResult(ok=not self.last_error, error=self.last_error, synced_at=self.last_sync_ts)

            # 按当前中转身份（单向哈希，不落盘明文密钥）隔离游标与缓存事件，切换中转或租户不会串数据
            scope = self.cfg.relay_scope
            cursor_key = f"relay_after_id:{scope}"
            sync_ok_key = f"relay_last_sync_ok:{scope}"
            try:
                cursor = max(0, int(store.get_sync_state(cursor_key, "0") or "0"))
            except ValueError:
                cursor = 0

            headers = {
                "Authorization": f"Bearer {self.cfg.relay_key}",
                "Accept": "application/json",
            }
            fetched_total = 0
            inserted_total = 0

            try:
                for _ in range(50):  # 单次最多拉 50 页（10 万条），防止死循环
                    qs = urllib.parse.urlencode({"after_id": cursor, "limit": 2000})
                    url = f"{self.cfg.relay_url}/api/v1/events?{qs}"
                    data = await self._get_json(url, headers)
                    if not data.get("ok"):
                        raise RuntimeError(str(data.get("error") or "中转返回失败"))

                    raw_events = data.get("events") or []
                    batch: list[FamilyEvent] = []
                    for item in raw_events:
                        if not isinstance(item, dict):
                            continue
                        batch.append(
                            FamilyEvent(
                                relay_scope=scope,
                                relay_id=int(item["id"]) if item.get("id") is not None else None,
                                member=str(item.get("member") or "").strip(),
                                device_id=str(item.get("device_id") or "").strip(),
                                device_name=str(item.get("device_name") or "").strip(),
                                conv_hash=str(item.get("conv_hash") or "").strip(),
                                step_index=int(item.get("step_index") or 0),
                                ts=float(item.get("ts") or now),
                                model=str(item.get("model") or "").strip(),
                                model_group=str(item.get("model_group") or "other").strip(),
                                input_tokens=int(item.get("input_tokens") or 0),
                                cache_read_tokens=int(item.get("cache_read_tokens") or 0),
                                output_tokens=int(item.get("output_tokens") or 0),
                                received_at=float(item.get("received_at") or now),
                            )
                        )

                    fetched_total += len(batch)
                    if batch:
                        inserted_total += store.add_family_events(batch, relay_scope=scope)

                    next_id = int(data.get("next_after_id") or cursor)
                    if next_id > cursor:
                        cursor = next_id
                        store.set_sync_state(cursor_key, str(cursor))

                    if not data.get("has_more") or not raw_events:
                        break

                self.last_sync_ts = time.time()
                self.last_error = ""
                store.set_sync_state(sync_ok_key, f"{self.last_sync_ts:.3f}")
                return RelaySyncResult(
                    ok=True,
                    fetched=fetched_total,
                    inserted=inserted_total,
                    synced_at=self.last_sync_ts,
                )
            except Exception as exc:
                msg = str(exc)[:180]
                self.last_error = msg
                return RelaySyncResult(
                    ok=False,
                    fetched=fetched_total,
                    inserted=inserted_total,
                    error=msg,
                    synced_at=self.last_sync_ts,
                )
