"""Travel Agent 确定性让步候选生成器（0 次 LLM，供双 Agent 统一代价裁判使用）。

生成 4 类纯旅行/行程侧让步动作：
1. replace_with_free_poi（自动）：高价收费活动换同区免费替代（比粗暴删除留空更合理）；
2. downgrade_lodging（需确认）：酒店每晚预算降一档；
3. downgrade_transport（需确认）：大交通机票改高铁；
4. change_lodging（需确认）：露营改民宿（联动省掉露营三大件，按净省计）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from app.trip_gear.estimates import FLIGHT_PER_PERSON_LEG, RAIL_PER_PERSON_LEG
from app.trip_gear.itinerary import lodging_cost_for
from app.trip_gear.models import GearItem, Itinerary, TripFacts
from app.trip_gear.repair import (
    CAMPING_GEAR,
    MIN_ACTIVITY_COST,
    RepairAction,
    _booked_activities,
    _is_transport_item,
)


def propose_travel_concessions(
    facts: TripFacts,
    itinerary: Itinerary,
    *,
    gear: Optional[List[GearItem]] = None,
    products: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[RepairAction]:
    """纯确定性扫描行程，输出 Travel Agent 的让步候选池。"""
    actions: List[RepairAction] = []
    booked = _booked_activities(facts)

    # 1) 高价收费活动 → 免费替代（自动可执行，不留日程空白）
    paid_candidates = [
        (day, item)
        for day in itinerary.days
        for item in day.items
        if float(item.cost or 0) >= MIN_ACTIVITY_COST
        and not _is_transport_item(item)
        and item.category not in {"transport", "fixed"}
        and not any(title in str(item.activity or "") for title in booked)
    ]
    paid_candidates.sort(key=lambda pair: float(pair[1].cost or 0), reverse=True)
    for day, item in paid_candidates[:2]:
        saving = round(float(item.cost or 0), 2)
        actions.append(
            RepairAction(
                kind="soften_activity",
                name=str(item.activity),
                saving=saving,
                reason=f"第 {day.day} 天高价项目「{item.activity}」改为同片区免费城市漫步/公园，省 ¥{saving:.0f}",
                requires_confirm=False,
                meta={"day": day.day, "activity": item.activity, "replace_free": True, "agent": "travel"},
            )
        )

    # 2) 酒店每晚降档（需用户确认）
    nights = max(0, len(itinerary.days) - 1)
    if not facts.is_camping and nights > 0 and facts.lodging_budget and float(facts.lodging_budget) >= 450:
        old_nightly = float(facts.lodging_budget)
        new_nightly = max(260.0, round(old_nightly * 0.7 / 10) * 10)
        rooms = max(1, (facts.effective_people + 1) // 2)
        saving = round((old_nightly - new_nightly) * rooms * nights, 2)
        if saving >= 100:
            actions.append(
                RepairAction(
                    kind="downgrade_lodging",
                    name=f"酒店每晚 ¥{old_nightly:.0f} → ¥{new_nightly:.0f}",
                    saving=saving,
                    reason=f"酒店档次从每晚 ¥{old_nightly:.0f} 调至 ¥{new_nightly:.0f}（{nights} 晚），省 ¥{saving:.0f}",
                    requires_confirm=True,
                    meta={"old_nightly": old_nightly, "new_nightly": new_nightly, "nights": nights, "agent": "travel"},
                )
            )

    # 3) 飞机改高铁（需用户确认）
    if str(facts.transport or "").lower() in {"flight", "plane", "飞机"}:
        people = facts.effective_people
        saving = round((FLIGHT_PER_PERSON_LEG - RAIL_PER_PERSON_LEG) * 2 * people, 2)
        if saving > 0:
            actions.append(
                RepairAction(
                    kind="downgrade_transport",
                    name="大交通机票改高铁",
                    saving=saving,
                    reason=f"往返大交通由飞机改高铁（{people} 人），预计省 ¥{saving:.0f}",
                    requires_confirm=True,
                    meta={"from": "flight", "to": "rail", "saving": saving, "agent": "travel"},
                )
            )

    # 4) 露营改民宿（联动省掉露营三大件，仅在净省 > 0 时提出，需用户确认）
    if facts.is_camping and gear and products:
        camping = [
            item for item in gear
            if item.name in CAMPING_GEAR and item.status == "need_buy"
        ]
        if camping:
            gear_saving = sum(
                float((products.get(item.name) or {}).get("price") or 0) * item.qty
                for item in camping
            )
            camp_nights = max(1, len(itinerary.days) - 1) if len(itinerary.days) > 1 else 1
            old_lodging = sum(float(d.lodging_cost or 0) for d in itinerary.days) or lodging_cost_for("camp", facts.effective_people, camp_nights)
            new_lodging = lodging_cost_for("hotel", facts.effective_people, camp_nights)
            net = round(gear_saving - (new_lodging - old_lodging), 2)
            if net > 0:
                actions.append(
                    RepairAction(
                        kind="change_lodging",
                        name="露营改住民宿",
                        saving=net,
                        reason=(
                            f"不买{'、'.join(i.name for i in camping)}省 ¥{gear_saving:.0f}，"
                            f"住宿多花 ¥{new_lodging - old_lodging:.0f}，净省 ¥{net:.0f}（改变原露营安排）"
                        ),
                        requires_confirm=True,
                        meta={
                            "from": "camp",
                            "to": "hotel",
                            "nights": camp_nights,
                            "gear_saving": round(gear_saving, 2),
                            "lodging_delta": round(new_lodging - old_lodging, 2),
                            "agent": "travel",
                        },
                    )
                )

    return actions
