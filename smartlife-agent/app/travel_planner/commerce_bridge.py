"""Commerce Agent 协作桥接：消费档次锚定 + 确定性让步提案 + 行程变更联动。

不改动 app/selection/ 统一选品引擎的核心检索漏斗，只在其外围补 3 个轻能力：
1. infer_spending_tier：按住宿预算与人均日预算锚定商品档次（防一件奢侈品吃光预算，也防地摊货）；
2. propose_commerce_concessions：纯确定性生成降档/省略/自提让步候选池，供 Arbiter 裁判使用；
3. sync_gear_with_travel_action：当 Travel 采纳“露营改民宿”等变更时，联动更新装备清单。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from app.trip_gear import purchase
from app.trip_gear.models import GearItem, Itinerary, TripFacts
from app.trip_gear.repair import (
    CAMPING_GEAR,
    FindAlternatives,
    RepairAction,
    _can_skip,
    _downgrade_for,
    _price,
)

# 最低口碑底线：绝不为了省钱降档到评分过低的地摊次品
MIN_QUALITY_RATING = 4.2


@dataclass(frozen=True)
class SpendingTier:
    tier: str  # "economy" | "comfort" | "premium"
    label: str
    price_quantile_low: float
    price_quantile_high: float
    min_rating: float = MIN_QUALITY_RATING
    guidance: str = ""


def infer_spending_tier(facts: TripFacts, *, preferred_brands: Optional[List[str]] = None) -> SpendingTier:
    """根据用户已披露的住宿档次、人均日预算与品牌偏好，自动锚定合理的选品价格档位。"""
    nightly = float(facts.lodging_budget or 0.0)
    days = max(1, int(facts.days or 1))
    people = facts.effective_people
    daily_per_person = (float(facts.budget) / (days * people)) if facts.budget else 0.0

    # 高端档：酒店 >700/晚 或人均日预算 >=1200
    if nightly >= 700 or daily_per_person >= 1200:
        return SpendingTier(
            tier="premium",
            label="品质旗舰档",
            price_quantile_low=0.65,
            price_quantile_high=1.0,
            min_rating=4.5,
            guidance="优先挑选高口碑品牌与高规格旗舰款，注重材质与舒适度",
        )

    # 经济档：酒店 <=320/晚 或人均日预算 <=450
    if (0 < nightly <= 320) or (0 < daily_per_person <= 450):
        return SpendingTier(
            tier="economy",
            label="高性价比实用档",
            price_quantile_low=0.25,
            price_quantile_high=0.55,
            min_rating=MIN_QUALITY_RATING,
            guidance="优先挑选口碑 ≥4.2、物理规格达标的高性价比实用款，避免溢价奢侈款与低质低价款",
        )

    # 默认舒适档
    brand_hint = f"（参考偏好品牌：{'、'.join(preferred_brands[:3])}）" if preferred_brands else ""
    return SpendingTier(
        tier="comfort",
        label="中端品质档",
        price_quantile_low=0.45,
        price_quantile_high=0.75,
        min_rating=4.3,
        guidance=f"优先挑选主流品牌中端品质款，在口碑、耐用性与预算之间取得平衡{brand_hint}",
    )


def propose_commerce_concessions(
    gear: List[GearItem],
    products: Dict[str, Dict[str, Any]],
    *,
    find_alternatives: Optional[FindAlternatives] = None,
    facts: Optional[TripFacts] = None,
    itinerary: Optional[Itinerary] = None,
) -> List[RepairAction]:
    """纯确定性扫描已选商品，输出 Commerce Agent 的让步候选池（不降物理规格与口碑底线）。"""
    actions: List[RepairAction] = []

    for item in gear:
        if item.status != "need_buy":
            continue
        current = products.get(item.name)

        # 1) 省略可选非必需项（绝不省略用户点名或安全必需品）
        if _can_skip(item) and not getattr(item, "user_requested", False):
            saving = round(_price(current) * item.qty, 2)
            if saving > 0:
                actions.append(
                    RepairAction(
                        kind="skip",
                        name=item.name,
                        saving=saving,
                        reason=f"省略可选配饰「{item.name}」（非安全必需），省 ¥{saving:.0f}",
                        requires_confirm=False,
                        meta={"agent": "commerce"},
                    )
                )

        # 2) 同品类不降规格、不低于口碑底线的实用降档
        if current and find_alternatives:
            downgrade = _downgrade_for(item, current, find_alternatives)
            if downgrade and downgrade.replacement:
                rep_rating = float(downgrade.replacement.get("rating") or 4.5)
                if rep_rating >= MIN_QUALITY_RATING:
                    downgrade.meta["agent"] = "commerce"
                    actions.append(downgrade)

    # 3) 若存在到货赶不上但行程含商圈的商品，提供到店自提建议（零额外花钱）
    if facts and facts.start_date and itinerary:
        pickup_days = purchase.shopping_days(itinerary)
        if pickup_days:
            for item in gear:
                if item.status != "need_buy":
                    continue
                prod = products.get(item.name)
                if not prod:
                    continue
                lead = prod.get("lead_time_days")
                if lead and int(lead) > 2 and purchase.pickup_available(prod):
                    actions.append(
                        RepairAction(
                            kind="self_pickup",
                            name=item.name,
                            saving=0.0,
                            reason=f"「{item.name}」线上物流紧张，可于第 {pickup_days[0]} 天商圈到店自提（假设同城有货）",
                            requires_confirm=False,
                            meta={"agent": "commerce", "pickup_day": pickup_days[0]},
                        )
                    )

    return actions


def sync_gear_with_travel_action(
    action: RepairAction,
    gear: List[GearItem],
    products: Dict[str, Dict[str, Any]],
) -> List[str]:
    """行程发生结构性变更（如露营改民宿）时，联动移除不再需要的装备，返回被移除的装备名。"""
    removed: List[str] = []
    if action.kind == "change_lodging" and action.meta.get("to") == "hotel":
        for item in gear:
            if item.name in CAMPING_GEAR and item.status == "need_buy":
                item.status = "skipped"
                products.pop(item.name, None)
                removed.append(item.name)
    return removed
