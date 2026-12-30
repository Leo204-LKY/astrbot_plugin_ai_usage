"""把剩余 Credits 按「日间标准价」折算成还能跑多少 token。

口径（价格全部来自 CLI 实测，不猜）：
- 1 Credit = ¥0.01 刊例价（阿梨葱给的换算基准）
- qwen4-max 刊例价取自 `qianwen models info qwen4-max --format json`：
  input / output / cache_read，单位 CNY / 1M tokens
- 混合口径可配：缓存命中率 c（命中按 cache_read 计价）、输出占比 o（按 output 计价），
  剩下 (1-o)(1-c) 的输入按 input 计价
- 没有夜间优惠（阿梨葱确认 qwen4-max 现在没有夜间折扣）
"""
from __future__ import annotations

CREDIT_TO_CNY = 0.01  # 1 Credit = ¥0.01 刊例价


def blended_price(
    pricing: dict,
    cache_hit: float = 0.93,
    output_ratio: float = 0.008,
) -> float | None:
    """混合口径下每 1M token 的等效价格（CNY）。"""
    inp = pricing.get("input")
    out = pricing.get("output")
    cache = pricing.get("cache_read")
    if inp is None or out is None:
        return None
    if cache is None:
        cache = inp
    c = max(0.0, min(1.0, float(cache_hit)))
    o = max(0.0, min(1.0, float(output_ratio)))
    hit = c * cache
    miss = (1.0 - c) * inp
    return o * out + (1.0 - o) * (hit + miss)


def _tokens(money: float | None, price_per_million: float | None) -> float | None:
    if money is None or not price_per_million or price_per_million <= 0:
        return None
    return money / price_per_million * 1_000_000


def estimate(
    result: dict,
    *,
    cache_hit: float = 0.93,
    output_ratio: float = 0.008,
) -> dict | None:
    """返回预估结构；缺额度或缺刊例价时返回 None / 带 missing 标记的 dict。"""
    plan = (result or {}).get("plan") or {}
    pricing = (result or {}).get("pricing") or {}
    credits = plan.get("remaining")
    if credits is None or credits <= 0:
        return None
    if not pricing or pricing.get("input") is None or pricing.get("output") is None:
        return {"missing": "pricing", "credits": credits, "model": pricing.get("model") or ""}

    money = credits * CREDIT_TO_CNY
    price = blended_price(pricing, cache_hit, output_ratio)
    return {
        "missing": "",
        "model": pricing.get("model") or "",
        "credits": credits,
        "money": money,
        "pricing": pricing,
        "cache_hit": cache_hit,
        "output_ratio": output_ratio,
        "price": price,
        "tokens": _tokens(money, price),
        "credit_to_cny": CREDIT_TO_CNY,
    }
