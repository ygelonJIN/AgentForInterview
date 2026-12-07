"""超预算修复：分层候选与动作应用。

修复不再只看一张写死的小件白名单。每件待购装备都有两种可行动作：

- **降档**（downgrade）：同子品类里换更便宜的商品，功能不丢，优先采用。
- **省略**（skip）：只允许砍掉明确的可选项（``gear.OPTIONAL``），
  露营三大件、证件、药品、儿童用品这类不进入候选。

候选按"能省多少钱"降序排列，同额时降档优先，因为省略会丢功能。
真正不可动的必需品不会产生候选——修复轮次用尽后由校验如实披露，
而不是靠删掉装备把报表做平。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.trip_gear.gear import OPTIONAL
from app.trip_gear.itinerary import lodging_cost_for
from app.trip_gear.models import DayPlan, GearItem, Itinerary, ItineraryItem, TripFacts

# 即使预算超了也不能通过"省略"消失的装备：安全、合规与行程成立的前提。
PROTECTED_SKIP = {
    "身份证", "手机", "充电器", "充电宝", "常用药",
    "帐篷", "睡袋", "防潮垫", "雨具",
    "儿童衣物", "儿童常用药", "湿巾",
}

# 降档时至少要便宜这个比例，避免为了几毛钱反复换商品。
MIN_DOWNGRADE_RATIO = 0.15

FindAlternatives = Callable[..., List[dict]]


@dataclass
class RepairAction:
    """一次修复动作。"""

    kind: str                      # downgrade / skip / change_lodging / soften_activity
    name: str
    saving: float
    reason: str
    replacement: Optional[Dict[str, Any]] = None
    meta: Dict[str, Any] = field(default_factory=dict)
    # 会不会改动用户明说过的条件（比如把"露营"改成住民宿）。为 True 的动作
    # 不能自动执行，只能作为选项摆给用户。
    requires_confirm: bool = False

    def as_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "name": self.name,
            "saving": round(self.saving, 2),
            "reason": self.reason,
            "replacement": self.replacement,
            "requires_confirm": self.requires_confirm,
        }


def _price(product: Optional[Dict[str, Any]]) -> float:
    return float((product or {}).get("price") or 0)


def _can_skip(item: GearItem) -> bool:
    return item.name in OPTIONAL and item.name not in PROTECTED_SKIP


def _downgrade_for(
    item: GearItem,
    current: Dict[str, Any],
    find_alternatives: Optional[FindAlternatives],
) -> Optional[RepairAction]:
    """在同一子品类里找更便宜的替代品。"""
    if not find_alternatives:
        return None
    subcategory = str(current.get("subcategory") or "")
    if not subcategory:
        return None
    limit_price = _price(current) * (1 - MIN_DOWNGRADE_RATIO)
    try:
        rows = list(
            find_alternatives(
                subcategory=subcategory,
                max_price=limit_price,
                limit=10,
            )
            or []
        )
    except Exception:
        return None

    rows = [
        row for row in rows
        if isinstance(row, dict)
        and row.get("name")
        and row.get("name") != current.get("name")
        and (row.get("stock") or 0) > 0
        and _price(row) < _price(current)
    ]
    if not rows:
        return None
    rows.sort(key=_price)
    best = rows[0]
    saving = (_price(current) - _price(best)) * item.qty
    if saving <= 0:
        return None
    return RepairAction(
        kind="downgrade",
        name=item.name,
        saving=saving,
        reason=(
            f"{item.name} 换同品类更便宜的 {best.get('brand', '')}{best.get('name', '')}，"
            f"省 {saving:.0f} 元"
        ).strip(),
        replacement=best,
    )


# 露营三大件：换住宿时它们才真正不必买，所以省下的钱要一次性算进来。
CAMPING_GEAR = ("帐篷", "睡袋", "防潮垫")

# 砍掉一个收费项目至少得省这么多钱才值得牺牲体验。
MIN_ACTIVITY_COST = 50.0


def _lodging_swap_action(
    facts: TripFacts,
    itinerary: Itinerary,
    gear: List[GearItem],
    products: Dict[str, Dict[str, Any]],
) -> Optional[RepairAction]:
    """露营改住民宿：省下露营三大件，代价是住宿费变贵。

    这是唯一能"用装备换行程"的动作——不买帐篷睡袋防潮垫，改付住宿费。
    只有净省为正才提出来，否则等于花钱买罪受。它改了用户明说的住宿方式，
    所以必须用户点头，不能自动执行。
    """
    if not facts.is_camping:
        return None

    camping = [
        item for item in gear
        if item.name in CAMPING_GEAR and item.status == "need_buy"
    ]
    if not camping:
        return None

    gear_saving = sum(
        float((products.get(item.name) or {}).get("price") or 0) * item.qty
        for item in camping
    )
    nights = max(1, len(itinerary.days))
    old_lodging = sum(float(day.lodging_cost or 0) for day in itinerary.days)
    if old_lodging <= 0:
        old_lodging = lodging_cost_for("camp", facts.effective_people, nights)
    new_lodging = lodging_cost_for("hotel", facts.effective_people, nights)
    net = round(gear_saving - (new_lodging - old_lodging), 2)
    if net <= 0:
        return None

    return RepairAction(
        kind="change_lodging",
        name="露营改住民宿",
        saving=net,
        reason=(
            f"不买{'、'.join(item.name for item in camping)}省 {gear_saving:.0f} 元，"
            f"住宿多花 {new_lodging - old_lodging:.0f} 元，净省 {net:.0f} 元；"
            "但这改变了你原本的露营安排"
        ),
        requires_confirm=True,
        meta={
            "from": "camp",
            "to": "hotel",
            "nights": nights,
            "gear_saving": round(gear_saving, 2),
            "lodging_delta": round(new_lodging - old_lodging, 2),
        },
    )


# 大交通不是"可选活动"：砍掉去程机票不会让人少玩一个项目，只会让预算凭空少一截，
# 面板上就出现"只算了返程机票"。这类条目永远不进修复候选。
_TRANSPORT_HINTS = (
    "机票", "航班", "飞机", "高铁", "动车", "火车", "城际", "自驾",
    "往返", "去程", "返程", "机场", "车站",
)


def _is_transport_item(item: ItineraryItem) -> bool:
    text = str(item.activity or "")
    return any(hint in text for hint in _TRANSPORT_HINTS)


def _booked_activities(facts: Optional[TripFacts]) -> Tuple[str, ...]:
    """用户已经买票/约好的活动：删它等于替用户退票，同样不能当修复候选。"""
    if facts is None:
        return ()
    return tuple(
        str(event.title).strip()
        for event in (facts.fixed_events or [])
        if event.status == "booked" and str(event.title or "").strip()
    )


def _soften_action(
    itinerary: Itinerary,
    facts: Optional[TripFacts] = None,
) -> Optional[RepairAction]:
    """砍掉最贵的一项收费活动：不花钱、不推翻住宿，只是少玩一个项目。

    只动"可调整的活动"：大交通与已订票的活动都不算。前者是必需花费，
    后者是用户已经付过的钱——两样都不是"少玩一个项目"。
    """
    booked = _booked_activities(facts)
    candidates = [
        (day, item)
        for day in itinerary.days
        for item in day.items
        if float(item.cost or 0) >= MIN_ACTIVITY_COST
        and not _is_transport_item(item)
        and not any(title in str(item.activity or "") for title in booked)
    ]
    if not candidates:
        return None
    day, item = max(candidates, key=lambda pair: float(pair[1].cost or 0))
    return RepairAction(
        kind="soften_activity",
        name=str(item.activity),
        saving=float(item.cost or 0),
        reason=f"预算紧张，去掉第 {day.day} 天的收费项目「{item.activity}」",
        meta={"day": day.day, "activity": item.activity},
    )


def repair_candidates(
    gear: List[GearItem],
    products: Dict[str, Dict[str, Any]],
    find_alternatives: Optional[FindAlternatives] = None,
    limit: int = 8,
    facts: Optional[TripFacts] = None,
    itinerary: Optional[Itinerary] = None,
) -> List[RepairAction]:
    """按可省金额降序给出修复候选。

    传了 ``facts`` 与 ``itinerary`` 才会给出"改行程"类动作（换住宿、砍收费项目）：
    没有行程就无从判断改它能省多少。
    """
    actions: List[RepairAction] = []
    for item in gear:
        if item.status != "need_buy":
            continue
        current = products.get(item.name)
        if current:
            downgrade = _downgrade_for(item, current, find_alternatives)
            if downgrade:
                actions.append(downgrade)
        if _can_skip(item):
            actions.append(
                RepairAction(
                    kind="skip",
                    name=item.name,
                    saving=_price(current) * item.qty,
                    reason=f"预算紧张，省略可选装备 {item.name}",
                )
            )

    if facts is not None and itinerary is not None:
        swap = _lodging_swap_action(facts, itinerary, gear, products)
        if swap:
            actions.append(swap)
    if itinerary is not None:
        soften = _soften_action(itinerary, facts)
        if soften:
            actions.append(soften)

    actions.sort(key=lambda action: (action.saving, action.kind == "downgrade"), reverse=True)
    return actions[:limit]


def apply_action(
    action: RepairAction,
    gear: List[GearItem],
    products: Dict[str, Dict[str, Any]],
    itinerary: Optional[Itinerary] = None,
    facts: Optional[TripFacts] = None,
    force: bool = False,
) -> None:
    """把候选动作落到数据上；原地修改 gear / products / itinerary。

    ``force=False`` 时拒绝执行需要用户确认的动作——改掉用户明说的条件
    不能悄悄发生，那和偷换需求没区别。
    """
    if action.requires_confirm and not force:
        raise PermissionError(f"{action.kind} 需要用户确认，不能自动执行")

    if action.kind == "change_lodging" and itinerary is not None:
        people = facts.effective_people if facts else 1
        nights = max(1, len(itinerary.days) - 1) if len(itinerary.days) > 1 else len(itinerary.days)
        for idx, day in enumerate(itinerary.days):
            day.lodging = "hotel"
            if idx < nights:
                day.lodging_cost = lodging_cost_for("hotel", people)
            else:
                day.lodging_cost = 0.0
        # 三大件不必买了：标记为不需要，并从待购里移除，避免继续计价。
        for item in gear:
            if item.name in CAMPING_GEAR:
                item.status = "skipped"
                item.reason = (item.reason + "；改住民宿后不必购买").strip("；")
                products.pop(item.name, None)
        return

    if action.kind == "downgrade_lodging" and itinerary is not None:
        new_nightly = float((action.meta or {}).get("new_nightly") or 300.0)
        people = facts.effective_people if facts else 1
        rooms = max(1, (people + 1) // 2)
        nights_count = max(0, len(itinerary.days) - 1)
        for idx, day in enumerate(itinerary.days):
            if idx < nights_count:
                day.lodging_cost = round(new_nightly * rooms, 2)
        if facts is not None:
            facts.lodging_budget = new_nightly
        return

    if action.kind == "downgrade_transport" and itinerary is not None:
        saving = float((action.meta or {}).get("saving") or action.saving or 0.0)
        if itinerary.intercity_cost > 0:
            itinerary.intercity_cost = round(max(0.0, itinerary.intercity_cost - saving), 2)
        else:
            # 若大交通写在首尾条目里，同步扣减对应条目估算
            rem = saving
            for day in itinerary.days:
                for item in day.items:
                    if rem <= 0:
                        break
                    if _is_transport_item(item) and item.cost > 0:
                        cut = min(float(item.cost), rem)
                        item.cost = round(float(item.cost) - cut, 2)
                        item.activity = item.activity.replace("机票", "高铁").replace("航班", "高铁").replace("飞机", "高铁")
                        rem -= cut
        if facts is not None:
            facts.transport = "rail"
        return

    if action.kind == "soften_activity" and itinerary is not None:
        target_day = (action.meta or {}).get("day")
        replace_free = bool((action.meta or {}).get("replace_free"))
        for day in itinerary.days:
            if target_day is not None and day.day != target_day:
                continue
            if replace_free:
                for item in day.items:
                    if item.activity == action.name:
                        item.activity = f"{day.city or itinerary.destination}免费城市漫步/公园休闲（原「{action.name}」免费替代）"
                        item.cost = 0.0
                        break
            else:
                day.items = [item for item in day.items if item.activity != action.name]
            if target_day is not None:
                break
        return

    if action.kind == "downgrade" and action.replacement:
        products[action.name] = action.replacement
        for item in gear:
            if item.name == action.name:
                item.reason = (item.reason + "；已降档替换").strip("；")
        return

    for item in gear:
        if item.name == action.name:
            item.status = "skipped"
            break
    products.pop(action.name, None)
