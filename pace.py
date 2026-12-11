"""理论配额 vs 实际用量的预测曲线核心（/agy 和 /qwen 共用）。

口径（沿用 agy 那套，qwen 只是换了周期长度和配色）：
- 理论已用 % = 周期已过时长 / 周期总时长 × 100（默认周期内匀速可用）
- 实际已用 % = 采样里的 used_pct
- 实际低于理论 = 还有余量（绿填充），高于理论 = 会提前用完（红填充）
- 采样对象只要有 ts / used_pct / resets_at / window_sec 四个字段就能画，
  不依赖任何具体采集器（agy_collectors.Sample 或 qwen 的采样都行）
"""
from __future__ import annotations

from dataclasses import dataclass, is_dataclass, replace
from datetime import datetime
from math import isclose, isfinite
from pathlib import Path

ICONS_DIR = Path(__file__).resolve().parent / "assets" / "icons"

BG, PANEL, FG, MUTED, GRID = "#1c1c1e", "#2a2a2d", "#ececec", "#9a9aa0", "#3a3a3d"
RESET_RED = "#ff453a"
AHEAD_RED, BEHIND_GREEN = "#ff453a", "#30d158"   # 实际用量超前 / 落后于理论
CJK_FONTS = ["Microsoft YaHei", "SimHei", "PingFang SC", "Hiragino Sans GB",
             "Noto Sans CJK SC", "Source Han Sans SC", "WenQuanYi Micro Hei", "DejaVu Sans"]

IDLE_PCT = 0.5   # 低于这个用量视为“没用过”
DROP_PCT = 5.0   # 同一 reset_time 下用量回落超过这么多，视为被提前重置
WEEKDAYS = "一二三四五六日"


def weekday_label(d) -> str:
    return f"周{WEEKDAYS[d.weekday()]}"


def fmt_dur(sec: float) -> str:
    sec = max(0, int(sec))
    d, h, m = sec // 86400, sec % 86400 // 3600, sec % 3600 // 60
    if d:
        return f"{d}天{h}小时"
    if h:
        return f"{h}小时{m}分"
    return f"{m}分钟"


# ---------------------------------------------------------------- 分析


@dataclass
class Analysis:
    cur: object               # 当前周期的最后一个采样
    ideal: float | None       # 理论应已用 %
    rate: float | None        # %/小时
    rate_src: str             # "blend" / "window"
    eta: float | None         # 预计耗尽时间（epoch），None 表示重置前不会耗尽或无法估计
    idle: bool = False        # 周期还没开始计时（用完后没再用 / 从未用过），没有理论值和倒计时
    early_reset: bool = False # 上一周期是否提前重置（>1h before scheduled resets_at）


@dataclass
class PrevCycle:
    samples: list             # 上一有效周期的采样点
    cycle_start: float        # prev_resets_at - cycle_sec
    cycle_end: float          # prev_resets_at
    max_used: float           # 上周期最高用量 %
    end_used: float           # 上周期末用量 %
    early_reset: bool         # 是否提前重置（>1h before scheduled resets_at）
    plan_switch: bool = False
    rebased: bool = False


def _is_rolling_idle_point(s) -> bool:
    """0% 且 resets_at 为空或随采集时刻向后滚动的空闲过渡点。"""
    if s.used_pct >= IDLE_PCT:
        return False
    if s.resets_at is None:
        return True
    return abs(s.resets_at - (s.ts + s.window_sec)) < 120


def _quota_multiplier(sample) -> float | None:
    return getattr(sample, "quota_multiplier", None)


def _quota_changed(a, b) -> bool:
    return _quota_multiplier(a) != _quota_multiplier(b) or (
        getattr(a, "provider", None) == "codex"
        and getattr(a, "window", "").startswith("account-")
        and a.label != b.label
    )


def _quota_ratio(source: float | None, target: float | None) -> float | None:
    if source is None or target is None:
        return None
    ratio = source / target
    return ratio if ratio > 0 and isfinite(ratio * 110) else None


def _switch_before_reset(a, b) -> bool:
    return _quota_changed(a, b) and a.resets_at is not None and b.ts < a.resets_at


def same_window(a, b) -> bool:
    """a、b 为同一序列中相邻的两个采样（a 在前），判断是否属于同一额度周期。"""
    a_idle = _is_rolling_idle_point(a)
    b_idle = _is_rolling_idle_point(b)
    if a_idle or b_idle:
        return a_idle and b_idle  # 空闲过渡点单独成段，不污染前后有效周期
    if _quota_changed(a, b):
        ratio = _quota_ratio(_quota_multiplier(a), _quota_multiplier(b))
        if ratio is None:
            return False
        old_used = a.used_pct * ratio
        return (
            _switch_before_reset(a, b) and b.resets_at is not None
            and abs(a.resets_at - b.resets_at) < 600
            and b.used_pct >= old_used - min(DROP_PCT, old_used * 0.1)
        )
    if a.used_pct < IDLE_PCT and b.used_pct < IDLE_PCT:
        return True  # 非滚动的 0% 点保持在原段内
    if b.used_pct < a.used_pct - DROP_PCT:
        # Antigravity 同一 reset_time 下可能出现超过 5% 的预扣返还：
        # 若回落幅度不大（<=15%）且仍保持在原值一半及 5% 以上，视为同周期返还交给 settle_segment 抹平；
        # 否则（回落到接近 0% 或大幅跌落）仍判定为提前重置。
        same_reset = (
            getattr(a, "provider", None) == "antigravity"
            and a.resets_at is not None
            and b.resets_at is not None
            and abs(a.resets_at - b.resets_at) < 600
        )
        is_agy_refund = (
            same_reset
            and (a.used_pct - b.used_pct) <= 15.0
            and b.used_pct >= max(5.0, a.used_pct * 0.5)
        )
        if not is_agy_refund:
            return False  # 用量明显回落 = 重置了，即使 reset_time 没变
    if a.resets_at is None or b.resets_at is None:
        return a.resets_at is None and b.resets_at is None
    return abs(a.resets_at - b.resets_at) < 600


def segments(series: list) -> list[list]:
    segs, seg = [], []
    for s in series:
        if seg and not same_window(seg[-1], s):
            segs.append(seg)
            seg = []
        seg.append(s)
    if seg:
        segs.append(seg)
    return segs


class _SettledSample:
    """非 dataclass 采样对象的轻量只读代理，仅覆写 used_pct，绝不修改原对象。"""

    __slots__ = ("_orig", "used_pct")

    def __init__(self, orig, used_pct: float):
        self._orig = orig
        self.used_pct = used_pct

    def __getattr__(self, name: str):
        return getattr(self._orig, name)


def _with_used_pct(s, used_pct: float):
    if is_dataclass(s) and not isinstance(s, type):
        return replace(s, used_pct=used_pct)
    if hasattr(s, "_replace"):
        return s._replace(used_pct=used_pct)
    return _SettledSample(s, used_pct)


def settle_segment(seg: list) -> list:
    """单周期逆向结算（suffix_min）：消除预扣后退回造成的周期内回落尖峰。

    仅对 segments() 切分后的单个周期调用，绝不跨重置边界；
    从后往前扫 settled[i] = min(raw[i], settled[i + 1])，保持末尾值不变，
    并返回浅拷贝，绝不修改原始采样对象或数据库记录。
    """
    if not seg:
        return []
    out = [None] * len(seg)
    running_min = seg[-1].used_pct
    target = _quota_multiplier(seg[-1])
    for i in range(len(seg) - 1, -1, -1):
        s = seg[i]
        ratio = _quota_ratio(_quota_multiplier(s), target)
        used = s.used_pct * ratio if ratio is not None else s.used_pct
        running_min = min(running_min, used)
        out[i] = _with_used_pct(s, running_min)
    return out


def is_idle(seg: list, now: float) -> bool:
    """这一段的周期是否还没开始计时。"""
    cur = seg[-1]
    if cur.used_pct >= IDLE_PCT:
        return False
    if cur.resets_at is None or cur.resets_at <= now:
        return True
    # agy 实测：未开始的桶 reset_time = 查询时刻 + 窗口长度（逐秒变化），单个采样即可识别
    if abs(cur.resets_at - (cur.ts + cur.window_sec)) < 120:
        return True
    # reset_time 跟着采集时间一起往后滚 = 还没开始，接口只是在报“如果现在开始，何时重置”
    for prev in reversed(seg[:-1]):
        gap = cur.ts - prev.ts
        if prev.resets_at and gap >= 300:
            return cur.resets_at - prev.resets_at >= gap * 0.5
    return False


def find_prev_cycle(series: list, cycle_sec: float, now: float) -> PrevCycle | None:
    """找出上一有效周期。跨倍率的参考允许用单点，普通周期仍需至少 12 小时采样。"""
    segs = segments(series)
    if len(segs) < 2:
        return None
    current_multiplier = _quota_multiplier(series[-1])
    for i in range(len(segs) - 2, -1, -1):
        sg = segs[i]
        if is_idle(sg, sg[-1].ts):
            continue
        prev_end = sg[-1].resets_at
        if prev_end is None:
            continue
        span = sg[-1].ts - sg[0].ts
        settled_sg = settle_segment(sg)
        max_used = max(s.used_pct for s in settled_sg)
        ratio = _quota_ratio(_quota_multiplier(sg[-1]), current_multiplier)
        quota_reference = ratio is not None and not isclose(ratio, 1.0)
        if (span < 12 * 3600 and not quota_reference) or max_used < 1.0:
            continue
        next_sample = segs[i + 1][0]
        plan_switch = _switch_before_reset(sg[-1], next_sample)
        early_reset = not plan_switch and (prev_end - next_sample.ts) > 3600
        return PrevCycle(
            samples=settled_sg,
            cycle_start=prev_end - (sg[-1].window_sec or cycle_sec),
            cycle_end=prev_end,
            max_used=max_used,
            end_used=settled_sg[-1].used_pct,
            early_reset=early_reset,
            plan_switch=plan_switch,
            rebased=any(_quota_multiplier(s) != _quota_multiplier(sg[-1]) for s in sg),
        )
    return None


def analyze(series: list, now: float, lookback_h: float = 24) -> Analysis:
    segs = segments(series)
    raw_seg = segs[-1]
    seg = settle_segment(raw_seg)
    cur = seg[-1]
    if is_idle(raw_seg, now):
        return Analysis(cur, None, None, "", None, idle=True)
    # 检测上一非空闲周期是否提前重置
    early_reset = False
    for i in range(len(segs) - 2, -1, -1):
        prev_sg = segs[i]
        if is_idle(prev_sg, prev_sg[-1].ts):
            continue
        prev_end = prev_sg[-1].resets_at
        next_sample = segs[i + 1][0]
        if (prev_end is not None and not _switch_before_reset(prev_sg[-1], next_sample)
                and (prev_end - next_sample.ts) > 3600):
            early_reset = True
        break
    ideal = rate = eta = None
    src = ""
    start = cur.resets_at - cur.window_sec if cur.resets_at else None
    elapsed_h = (now - start) / 3600 if start is not None else 0.0
    if start is not None:
        ideal = max(0.0, min(100.0, (now - start) / cur.window_sec * 100))

    if start is not None and elapsed_h > 0:
        if cur.window_sec <= 6 * 3600:
            # 短窗口（如 5h）：保留窗口均速估计，前 10 分钟冷启动不估算
            if elapsed_h > 10 / 60:
                rate = cur.used_pct / elapsed_h
                src = "window"
        elif elapsed_h >= 6.0:
            # 多日周期（如周/月）：前 6h 冷启动不估算，避免开局尖峰抖动
            r_cycle = cur.used_pct / elapsed_h
            window_h = cur.window_sec / 3600
            base_lb = float(lookback_h or 24)
            if cur.window_sec <= 8 * 86400:
                recent_h = min(window_h, base_lb)
            else:
                recent_h = min(window_h, max(base_lb, window_h * 0.15))

            r_recent = None
            if recent_h > 0 and elapsed_h >= recent_h:
                t_cut = now - recent_h * 3600
                u_at_cut = None
                for s in seg:
                    if s.ts <= t_cut:
                        u_at_cut = s.used_pct
                if u_at_cut is None and seg and (seg[0].ts - start) <= 3600:
                    u_at_cut = seg[0].used_pct
                if u_at_cut is not None:
                    r_recent = max(0.0, (cur.used_pct - u_at_cut) / recent_h)

            if r_recent is not None:
                rate = 0.7 * r_cycle + 0.3 * r_recent
                src = "blend"
            else:
                rate = r_cycle
                src = "window"

    if rate and rate > 0.01:
        t = now + (100 - cur.used_pct) / rate * 3600
        if cur.resets_at is None or t < cur.resets_at:
            eta = t
    return Analysis(cur, ideal, rate, src, eta, early_reset=early_reset)


# ---------------------------------------------------------------- 每间隔消耗


def interval_usage(sw: list) -> list[tuple[float, float, float]]:
    """每个采集间隔新消耗的额度：(区间起点, 区间宽度秒, 消耗 %)。

    先按原始采样切分周期，再对每个周期独立做逆向结算（settle_segment），
    使柱状图反映真实净消耗而不会被预扣尖峰虚增；
    跨周期且用量下降 = 重置，取重置后的用量；reset_time 变了但用量没降，只算增量。"""
    if not sw:
        return []
    settled_segs = [settle_segment(sg) for sg in segments(sw)]
    out = []
    prev_last = None
    for sg in settled_segs:
        if not sg:
            continue
        if prev_last is not None:
            a, b = prev_last, sg[0]
            if b.ts > a.ts and not _quota_changed(a, b):
                d = b.used_pct if b.used_pct < a.used_pct else max(0.0, b.used_pct - a.used_pct)
                out.append((a.ts, min(b.ts - a.ts, 3 * 3600), d))
        for a, b in zip(sg, sg[1:]):
            if b.ts <= a.ts:
                continue
            out.append((a.ts, min(b.ts - a.ts, 3 * 3600), max(0.0, b.used_pct - a.used_pct)))
        prev_last = sg[-1]
    return out


def binned_usage(sw: list, bin_sec: float) -> list[tuple[float, float]]:
    """把每个采集间隔的消耗按时间重叠比例分摊到固定时长的格子里：(格子起点, 消耗 %)。"""
    bins: dict[int, float] = {}
    for t, w, d in interval_usage(sw):
        if d <= 0 or w <= 0:
            continue
        k = int(t // bin_sec)
        while k * bin_sec < t + w:
            lo, hi = max(t, k * bin_sec), min(t + w, (k + 1) * bin_sec)
            bins[k] = bins.get(k, 0.0) + d * (hi - lo) / w
            k += 1
    return sorted((k * bin_sec, v) for k, v in bins.items())


def fill_pace(ax, sg: list, cycle_end: float, cycle_sec: float, a0: float, a1: float, dt, alpha: float):
    """在 [a0, a1] 内给实际用量（阶梯）与理论用量（直线）之间填色。"""
    if a1 <= a0 or alpha <= 0:
        return
    ts = [s.ts for s in sg]
    n = 600
    grid = [a0 + (a1 - a0) * j / n for j in range(n + 1)]
    # 把采样时刻也放进网格，让填色边缘和阶梯折线对齐
    grid = sorted(set(grid + [t for t in ts if a0 < t < a1] + [t - 1 for t in ts if a0 < t - 1 < a1]))
    actual, ideal, x = [], [], []
    j = 0
    for t in grid:
        while j + 1 < len(ts) and ts[j + 1] <= t:
            j += 1
        actual.append(sg[j].used_pct)
        ideal.append((t - cycle_end + cycle_sec) / cycle_sec * 100)
        x.append(dt(t))
    ahead = [u >= v for u, v in zip(actual, ideal)]
    ax.fill_between(x, actual, ideal, where=ahead, interpolate=True, color=AHEAD_RED, alpha=alpha, lw=0, zorder=2)
    ax.fill_between(x, actual, ideal, where=[not a for a in ahead], interpolate=True,
                    color=BEHIND_GREEN, alpha=alpha, lw=0, zorder=2)


def nice_ceil(v: float) -> float:
    for step in (0.5, 1, 2, 2.5, 5, 10, 15, 20, 25, 30, 40, 50, 60, 80, 100):
        if v <= step:
            return step
    return v


# ---------------------------------------------------------------- 画一个面板


@dataclass(frozen=True)
class OverlayCurve:
    """叠加在周额度面板上的成员分账累计折线。"""

    label: str
    color: str
    points: list[tuple[float, float]]
    total_pct: float
    share_pct: float
    dashed: bool = False


def legend_extra_inches(item_count: int, ncol: int = 2) -> float:
    """估算面板下方成员图例所需的额外高度（英寸）。"""
    if item_count <= 0:
        return 0.0
    cols = max(1, int(ncol))
    rows = (item_count + cols - 1) // cols
    return 0.28 + rows * 0.24


@dataclass
class PanelSpec:
    title: str                       # 大标题，例如 "Qwen Token Plan · 月度额度"
    subtitle: list[str]              # 标题下的灰字行
    color: str                       # 该面板的主色（折线 / 右轴 / 柱）
    cycle_sec: float                 # 一个额度周期多长（秒）
    bin_sec: float = 2 * 3600        # 右轴柱子每根代表多久
    span_days: float | None = None   # X 轴宽度（天），默认 = 一个周期
    right: float | None = None       # X 轴右端 epoch，默认锁定当前周期 resets_at
    y_floor: float = 0.5             # 右轴最小量程（%）
    t0: float | None = None          # 可选：显式指定 X 轴左端（多面板对齐用）
    show_ghost: bool = True          # 是否叠加显示上一有效周期的虚线参考曲线
    icon_paths: tuple[str | Path, ...] = ()  # 可选：标题左侧图标路径（支持文件名或绝对路径）
    overlay_curves: tuple[OverlayCurve, ...] = ()  # 可选：家庭成员分色累计折线
    dim_background: bool = False     # 叠加多成员折线时调淡红绿填色与柱状图
    legend_cols: int = 2             # 成员图例列数
    total_legend_label: str = ""     # 图例中的总曲线名称（如 "全家总计"）


def resolve_icon_path(icon: str | Path) -> Path | None:
    """解析图标路径：先看传入路径本身，再看 assets/icons/；不存在时返回 None。"""
    p = Path(icon)
    if p.is_file():
        return p
    candidate = ICONS_DIR / p
    if candidate.is_file():
        return candidate
    return None


def load_icon_image(icon: str | Path, target_pt: float):
    """读取 PNG 图标并返回 (OffsetImage, width_pt)；失败或缺失时返回 None。"""
    from matplotlib.image import imread
    from matplotlib.offsetbox import OffsetImage

    path = resolve_icon_path(icon)
    if path is None:
        return None
    try:
        arr = imread(str(path))
    except Exception:
        return None
    if arr is None or arr.ndim < 2 or arr.shape[0] <= 0 or arr.shape[1] <= 0:
        return None
    h, w = arr.shape[0], arr.shape[1]
    zoom = target_pt / float(h)
    width_pt = w * zoom
    max_w = target_pt * 1.4
    if width_pt > max_w:
        zoom = max_w / float(w)
        width_pt = max_w
    return OffsetImage(arr, zoom=zoom, dpi_cor=True, interpolation="antialiased"), width_pt


def _annotate_previous_usage(ax, text, xy, value_labels):
    """在历史曲线终点附近找一个避开当前读数的位置。"""
    from matplotlib.font_manager import FontProperties
    from matplotlib.transforms import Affine2D, Bbox

    font = FontProperties(size=7.5)

    def label_position(renderer):
        x, y = ax.transData.transform((ax.convert_xunits(xy[0]), xy[1]))
        width, height, _ = renderer.get_text_width_height_descent(text, font, ismath=False)
        height = max(height, renderer.points_to_pixels(font.get_size_in_points() * 1.1))
        gap = renderer.points_to_pixels(6)
        inset = renderer.points_to_pixels(3)
        bounds = ax.bbox
        occupied = []
        for label in value_labels:
            label.update_positions(renderer)
            label.update_bbox_position_size(renderer)
            occupied.append(label.get_bbox_patch().get_window_extent(renderer).padded(inset))

        xs = [x + gap, x - gap - width]
        if x > bounds.x0 + bounds.width * 0.72:
            xs.reverse()
        ys = [y + gap, y - gap - height]
        if y > bounds.y0 + bounds.height * 0.88:
            ys.reverse()
        for box in occupied:
            ys.extend((box.y1 + inset, box.y0 - height - inset))

        for label_y in ys:
            label_y = max(bounds.y0 + inset, min(label_y, bounds.y1 - height - inset))
            for label_x in xs:
                label_x = max(bounds.x0 + inset, min(label_x, bounds.x1 - width - inset))
                candidate = Bbox.from_bounds(label_x, label_y, width, height)
                if all(not candidate.overlaps(box) for box in occupied):
                    return Affine2D().translate(label_x, label_y)
        return Affine2D().translate(bounds.x0 + inset, bounds.y1 - height - inset)

    ax.annotate(text, xy, xytext=(0, 0), textcoords=label_position, annotation_clip=False,
                ha="left", va="bottom", color=MUTED, fontproperties=font, zorder=5,
                bbox=dict(boxstyle="round,pad=0.18", fc=PANEL, ec="none", alpha=0.9))


def draw_panel(ax, series: list, spec: PanelSpec, now: float, tz, lookback_h: float = 24) -> bool:
    """在一个 Axes 上画「理论 vs 实际」预测曲线。series 为空时只画空的坐标轴。"""
    import matplotlib.dates as mdates
    from matplotlib.text import OffsetFrom
    from matplotlib.ticker import FuncFormatter, MaxNLocator, NullFormatter

    full_sw = list(series or [])
    aw = analyze(full_sw, now, lookback_h) if full_sw else None
    cur = aw.cur if aw else None
    all_segs = segments(full_sw) if full_sw else []
    cur_seg = settle_segment(all_segs[-1]) if all_segs else []

    # 1. X 轴范围：活动周期锁定 [cycle_start, cycle_end]（不按 eta 截断）；支持外部传入对齐范围
    if spec.t0 is not None and spec.right is not None:
        t0, right = spec.t0, spec.right
        span = max(right - t0, 3600)
    elif aw and not aw.idle and cur is not None and cur.resets_at and spec.right is None:
        right = cur.resets_at
        t0 = cur.resets_at - spec.cycle_sec
        span = spec.cycle_sec
    else:
        span = spec.span_days * 86400 if spec.span_days else (max(cur.window_sec, 86400) if cur else max(spec.cycle_sec, 86400))
        right = spec.right or (now + 3 * 3600)
        t0 = spec.t0 if spec.t0 is not None else (right - span)

    # 当前周期在视野内的采样（空闲面板只保留当前空闲段，不画旧周期）
    sw = [s for s in cur_seg if t0 - 60 <= s.ts <= right + 60] if cur_seg else []

    def dt(t):
        return datetime.fromtimestamp(t, tz)

    def day_hm(t):
        d = dt(t)
        return f"{weekday_label(d)} {d:%H:%M}"

    # 2. 右轴：当前活动周期的每间隔消耗柱。左轴画在上层，柱在下层。
    ax2 = ax.twinx()
    ax.set_zorder(ax2.get_zorder() + 1)
    ax.patch.set_visible(False)
    ax2.set_facecolor(PANEL)
    # 保留原始口径给柱状图，避免把已折算的折线点再次折算。
    raw_sw = [s for s in all_segs[-1] if t0 - 60 <= s.ts <= right + 60] if sw else []
    bars = binned_usage(raw_sw, spec.bin_sec) if sw and not aw.idle else []
    if bars:
        ax2.bar([dt(t) for t, _ in bars], [d for _, d in bars],
                width=spec.bin_sec / 86400 * 0.78, align="edge",
                color=spec.color, alpha=0.15 if spec.dim_background else 0.4, linewidth=0)
        vals = sorted(d for _, d in bars if d > 0)
        max_bar = vals[-1] if vals else 0.0
        p95 = vals[int(len(vals) * 0.95) - 1] if len(vals) >= 10 else max_bar
        ax2.set_ylim(0, nice_ceil(max(max_bar, p95, spec.y_floor) * 2.2))
        ax2.yaxis.set_major_locator(MaxNLocator(5, steps=[1, 2, 2.5, 5, 10]))
        ax2.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:g}%"))
        ax2.tick_params(colors=spec.color, labelsize=8)
        bin_h = spec.bin_sec / 3600
        bin_label = f"每{bin_h:g}h新增" if bin_h >= 1 else f"每{spec.bin_sec / 60:g}m新增"
        ax2.annotate(bin_label, (1, 0), xycoords="axes fraction", xytext=(8, -18),
                     textcoords="offset points", color=spec.color, fontsize=7.5,
                     va="top", ha="left")
    else:
        ax2.set_yticks([])
        ax2.tick_params(right=False, labelright=False)

    # 3. 上周期虚线参考曲线（Scheme A：按相对偏移对齐到当前 X 轴，不填红/绿色）
    y_max = 100.0
    ghost_label = None
    prev_cycle = find_prev_cycle(full_sw, spec.cycle_sec, now) if (spec.show_ghost and full_sw) else None
    if prev_cycle is not None:
        source, target = _quota_multiplier(prev_cycle.samples[-1]), _quota_multiplier(cur)
        ratio = _quota_ratio(source, target) or 1.0
        estimated = not isclose(ratio, 1.0)
        ghost_pts = []
        for s in prev_cycle.samples:
            mapped_t = t0 + (s.ts - prev_cycle.cycle_start)
            if t0 - 60 <= mapped_t <= right + 60:
                ghost_pts.append((mapped_t, s.used_pct * ratio))
        if len(ghost_pts) >= 2 or (ghost_pts and estimated):
            if len(ghost_pts) >= 2:
                ax.plot([dt(t) for t, _ in ghost_pts], [u for _, u in ghost_pts],
                        color=spec.color, lw=1.1, ls=(0, (4, 3)), alpha=0.35,
                        drawstyle="steps-post", solid_joinstyle="miter", clip_on=False, zorder=3)
            end_t, end_u = ghost_pts[-1]
            y_max = max(y_max, end_u)
            if prev_cycle.early_reset or len(ghost_pts) == 1:
                ax.plot([dt(end_t)], [end_u], marker="o", mfc=PANEL, mec=spec.color,
                        mew=1.2, ms=5, alpha=0.75, clip_on=False, zorder=3.5)
            reference = "切换前" if prev_cycle.plan_switch else "上周期"
            if len(ghost_pts) == 1:
                reference += "采样"
            ghost_label = f"{reference} {prev_cycle.end_used:.0f}%"
            if estimated:
                ghost_label = f"{reference} ≈{prev_cycle.end_used * ratio:.1f}%（当时 {prev_cycle.end_used:.0f}%）"

    # 4. 主曲线与理论线
    value_labels = []
    if sw and cur is not None:
        if aw.idle:
            # 未开始时只标记最新采样点，避免零用量实线贴在底部。
            ax.plot([dt(cur.ts)], [cur.used_pct], "o", color=spec.color, ms=4, clip_on=False, zorder=5)
        else:
            r = cur.resets_at
            if r is not None:
                a0, a1 = max(r - spec.cycle_sec, t0), min(r, now)
                if a1 > a0:
                    ax.plot([dt(a0), dt(a1)],
                            [(a0 - r + spec.cycle_sec) / spec.cycle_sec * 100,
                             (a1 - r + spec.cycle_sec) / spec.cycle_sec * 100],
                            color="white", lw=1.1, alpha=0.85, zorder=3)
                    fill_pace(ax, sw, r, spec.cycle_sec, max(a0, sw[0].ts), a1, dt,
                              0.08 if spec.dim_background else 0.2)
                if r > now and aw.ideal is not None:
                    ax.plot([dt(now), dt(r)], [aw.ideal, 100], color="white", lw=1, alpha=0.25, ls=(0, (2, 3)), zorder=3)

            # 当前周期实际折线（贴顶 100% 时不能被裁掉一半，所以 clip_on=False）
            total_lw = 2.0 if spec.overlay_curves else 1.7
            ax.plot([dt(s.ts) for s in sw], [s.used_pct for s in sw], color=spec.color,
                    lw=total_lw, alpha=1.0, drawstyle="steps-post", solid_joinstyle="miter", clip_on=False, zorder=4.2)
            ax.plot([dt(cur.ts)], [cur.used_pct], "o", color=spec.color, ms=4.5, clip_on=False, zorder=5)

            # 叠加家庭成员分色累计折线与图例
            if spec.overlay_curves:
                from matplotlib.lines import Line2D
                from matplotlib.transforms import ScaledTranslation

                legend_handles = []
                if spec.total_legend_label:
                    legend_handles.append(
                        Line2D([0], [0], color=spec.color, lw=2.0,
                               label=f"{spec.total_legend_label} {cur.used_pct:.1f}%")
                    )
                for curve in spec.overlay_curves:
                    pts = [(t, u) for t, u in curve.points if t0 - 60 <= t <= right + 60]
                    ls = (0, (3.5, 2.5)) if curve.dashed else "-"
                    lw = 1.25 if curve.dashed else 1.55
                    alpha = 0.82 if curve.dashed else 0.95
                    if pts:
                        ax.plot(
                            [dt(t) for t, _ in pts],
                            [u for _, u in pts],
                            color=curve.color,
                            lw=lw,
                            ls=ls,
                            alpha=alpha,
                            drawstyle="steps-post",
                            solid_joinstyle="miter",
                            clip_on=False,
                            zorder=4.6,
                        )
                        if curve.dashed:
                            ax.plot(
                                [dt(pts[-1][0])],
                                [pts[-1][1]],
                                "o",
                                mfc=PANEL,
                                mec=curve.color,
                                mew=1.2,
                                ms=3.6,
                                clip_on=False,
                                zorder=5.1,
                            )
                        else:
                            ax.plot(
                                [dt(pts[-1][0])],
                                [pts[-1][1]],
                                "o",
                                color=curve.color,
                                ms=3.6,
                                clip_on=False,
                                zorder=5.2,
                            )
                    legend_handles.append(
                        Line2D(
                            [0],
                            [0],
                            color=curve.color,
                            lw=lw,
                            ls=ls,
                            alpha=alpha,
                            label=f"{curve.label} {curve.total_pct:.1f}% ({curve.share_pct:.0f}%)",
                        )
                    )
                if legend_handles:
                    legend_trans = (
                        ax.transAxes + ScaledTranslation(0.0, -40.0 / 72.0, ax.figure.dpi_scale_trans)
                    )
                    leg = ax.legend(
                        handles=legend_handles,
                        loc="upper left",
                        bbox_to_anchor=(0.0, 0.0),
                        bbox_transform=legend_trans,
                        ncol=max(1, spec.legend_cols),
                        frameon=True,
                        facecolor=PANEL,
                        edgecolor=GRID,
                        framealpha=0.95,
                        fontsize=8.2,
                        labelcolor=FG,
                        handlelength=1.8,
                        columnspacing=1.2,
                        handletextpad=0.55,
                        borderpad=0.5,
                    )
                    leg.set_zorder(8)

            # 重置虚线贴在图边缘时，保留完整线宽。
            reset_label = None
            if r and t0 <= r <= right:
                reset_dt = dt(r)
                ax.axvline(reset_dt, ymax=1.03, color=RESET_RED, ls="--", lw=1.2, alpha=0.85, clip_on=False)
                reset_label = ax.annotate(day_hm(r), (reset_dt, 1), xycoords=("data", "axes fraction"),
                                          xytext=(0, 5), textcoords="offset points",
                                          color=RESET_RED, fontsize=8, va="bottom", ha="left")

            # 预测：虚线 + 耗尽点的 ×，耗尽时间与重置时间在同一行
            if aw.rate and aw.rate > 0 and cur.used_pct < 99.5:
                end = aw.eta or cur.resets_at
                if end:
                    y_end = min(100, cur.used_pct + aw.rate * (end - now) / 3600)
                    ax.plot([dt(now), dt(end)], [cur.used_pct, y_end], ls=(0, (4, 3)), color=spec.color, lw=1.4,
                            clip_on=False, zorder=4)
                    if aw.eta and t0 <= aw.eta <= right:
                        ax.plot([dt(aw.eta)], [100], marker="X", color=RESET_RED, ms=8, clip_on=False, zorder=6)
                        eh = dt(round(aw.eta / 3600) * 3600)
                        eta_frac = (aw.eta - t0) / span
                        eta_ha = "center"
                        if eta_frac < 0.12:
                            eta_ha = "left"
                        elif eta_frac > 0.88:
                            eta_ha = "right"
                        eta_offset, eta_coords = (0, 5), "offset points"
                        if reset_label is not None and abs(r - aw.eta) < 0.2 * span:
                            eta_ha = "right"
                            eta_offset = (-6, 0)
                            eta_coords = OffsetFrom(reset_label, (0, 0))
                        ax.annotate(f"{weekday_label(eh)} {eh.hour}:00", (dt(aw.eta), 1),
                                    xycoords=("data", "axes fraction"), xytext=eta_offset,
                                    textcoords=eta_coords, ha=eta_ha, va="bottom",
                                    color=RESET_RED, fontsize=8, zorder=7)

            # 当前时刻线旁标出理论 / 实际百分比（防重叠）
            if t0 <= now <= right:
                val_ha = "right" if ((now - t0) / span if span > 0 else 0.5) > 0.78 else "left"
                val_dx = -6 if val_ha == "right" else 6
                y_act = float(cur.used_pct)
                y_idl = float(aw.ideal) if aw.ideal is not None else None
                min_gap = 11.0
                if y_idl is not None:
                    if abs(y_idl - y_act) < min_gap:
                        mid = (y_idl + y_act) / 2
                        if y_idl >= y_act:
                            y_idl = min(92.0, mid + min_gap / 2)
                            y_act = max(7.0, y_idl - min_gap)
                        else:
                            y_act = min(92.0, mid + min_gap / 2)
                            y_idl = max(7.0, y_act - min_gap)
                    else:
                        y_idl = max(7.0, min(92.0, y_idl))
                        y_act = max(7.0, min(92.0, y_act))
                    ideal_label = ax.annotate(f"理论 {aw.ideal:.0f}%", (dt(now), y_idl), xytext=(val_dx, 0),
                                              textcoords="offset points", ha=val_ha, va="center",
                                              color=FG, fontsize=8, alpha=0.9, zorder=6,
                                              bbox=dict(boxstyle="round,pad=0.18", fc=PANEL, ec="none", alpha=0.82))
                    value_labels.append(ideal_label)
                else:
                    y_act = max(7.0, min(92.0, y_act))
                actual_label = ax.annotate(f"实际 {cur.used_pct:.0f}%", (dt(now), y_act), xytext=(val_dx, 0),
                                           textcoords="offset points", ha=val_ha, va="center",
                                           color=spec.color, fontsize=8, fontweight="bold", zorder=6,
                                           bbox=dict(boxstyle="round,pad=0.18", fc=PANEL, ec="none", alpha=0.82))
                value_labels.append(actual_label)

    if ghost_label is not None:
        _annotate_previous_usage(ax, ghost_label, (dt(end_t), end_u), value_labels)

    # 5. 当前时刻竖线，时间标签放在横轴日期刻度区
    ax.axvline(dt(now), color=MUTED, lw=0.9, alpha=0.65, zorder=3)
    if t0 <= now <= right:
        now_dt = dt(now)
        now_frac = (now - t0) / span
        now_ha, now_dx = "center", 0
        if now_frac < 0.08:
            now_ha, now_dx = "left", 3
        elif now_frac > 0.92:
            now_ha, now_dx = "right", -3
        ax.annotate(f"{now_dt:%H:%M}", (dt(now), 0), xycoords=("data", "axes fraction"),
                    xytext=(now_dx, -5), textcoords="offset points",
                    color=FG, fontsize=8, va="top", ha=now_ha, zorder=6,
                    bbox=dict(boxstyle="round,pad=0.25", fc=PANEL, ec="none"))

    ax.set_xlim(dt(t0), dt(right))
    if y_max > 100:
        ax.set_ylim(0, y_max * 1.05)
        ax.yaxis.set_major_locator(MaxNLocator(5))
    else:
        ax.set_ylim(0, 100)
        ax.set_yticks(range(0, 101, 20))
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:.0f}%"))
    ax.annotate("累计已用", (0, 0), xycoords="axes fraction", xytext=(-8, -18),
                textcoords="offset points", color=MUTED, fontsize=7.5, va="top", ha="right")

    if span <= 9 * 86400:
        # 短周期（agy 一周）：0 点画分隔线，两行 "MM/DD\n周X" 写在当天正中（12 点）
        ax.xaxis.set_major_locator(mdates.DayLocator(tz=tz))
        ax.xaxis.set_major_formatter(NullFormatter())
        ax.xaxis.set_minor_locator(mdates.HourLocator(byhour=12, tz=tz))
        ax.xaxis.set_minor_formatter(FuncFormatter(
            lambda v, _: f"{mdates.num2date(v, tz):%m/%d}\n{weekday_label(mdates.num2date(v, tz))}"
        ))
    else:
        # 长周期（qwen 一个月）：每 7 天一条主刻度 + 日期标签，免得挤成一团
        step = 7 if span > 14 * 86400 else 3
        ax.xaxis.set_major_locator(mdates.DayLocator(interval=step, tz=tz))
        ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{mdates.num2date(v, tz):%m/%d}"))
        ax.xaxis.set_minor_locator(mdates.DayLocator(tz=tz))
        ax.xaxis.set_minor_formatter(NullFormatter())
    ax.tick_params(which="both", colors=MUTED, labelsize=8)
    ax.tick_params(axis="x", which="both", length=0, pad=5)
    ax.grid(True, which="major", color=GRID, lw=0.6)  # 双轴时 ax2 的 x 刻度被隐藏，网格要画在 ax 上
    ax.set_axisbelow(True)
    for sp in (*ax.spines.values(), *ax2.spines.values()):
        sp.set_visible(False)

    # 标题 + 图标 + 关键数字
    title_x = 0.0
    if spec.icon_paths:
        from matplotlib.offsetbox import AnnotationBbox

        icon_pt = 16.0
        icon_y = 56.0 + 7.2  # 与 fontsize=14 bold (va="bottom", y=56) 视觉垂直居中对齐
        icon_gap = 4.0
        title_gap = 6.0
        loaded = []
        for ip in spec.icon_paths:
            res = load_icon_image(ip, icon_pt)
            if res is not None:
                loaded.append(res)
        if loaded:
            cur_x = 0.0
            for idx, (img_box, w_pt) in enumerate(loaded):
                if idx > 0:
                    cur_x += icon_gap
                ab = AnnotationBbox(
                    img_box,
                    (0, 1),
                    xycoords="axes fraction",
                    xybox=(cur_x, icon_y),
                    boxcoords="offset points",
                    box_alignment=(0.0, 0.5),
                    frameon=False,
                    pad=0.0,
                    annotation_clip=False,
                )
                ax.add_artist(ab)
                cur_x += w_pt
            title_x = cur_x + title_gap

    ax.annotate(spec.title, (0, 1), xycoords="axes fraction", xytext=(title_x, 56),
                textcoords="offset points", color=FG, fontsize=14, fontweight="bold", va="bottom")
    ax.annotate("\n".join(spec.subtitle or []), (0, 1), xycoords="axes fraction", xytext=(0, 24),
                textcoords="offset points", color=MUTED, fontsize=9.5, va="bottom", linespacing=1.5)
    if any(_quota_multiplier(s) != _quota_multiplier(cur) for s in raw_sw) or (
        prev_cycle and prev_cycle.rebased
    ):
        ax.annotate("历史用量按套餐倍率估算", (1, 1), xycoords="axes fraction", xytext=(0, 24),
                    textcoords="offset points", ha="right", va="bottom", color=MUTED, fontsize=8)
    return bool(sw)
