"""装备派生：只看整趟事实和活动文字，不给行程条目打标签。

**只派生"库里可能有"的具体商品词**，不发明内部叫法。
以前这里写的是"保暖层""换洗衣物""防水鞋"这类系统内部词，需要一张
别名表才能对到商品；商品词一多就维护不动。现在直接写用户会说、
库里也真有的词（羽绒服 / T恤 / 登山鞋 / 雨伞 / 儿童…）。

库里没有的（西装、皮鞋、帽子、墨镜…）照样会派生出来，但检索不到就会被
`GearShopper.fill` 丢掉，不会出现在清单里——"有什么才推荐什么"。
"""
from __future__ import annotations

import math
from typing import Dict, List

from app.trip_gear.itinerary import activities_text
from app.trip_gear.models import GearItem, Itinerary, TripFacts
from app.trip_gear.shopping import canonical_gear_name

# 预算紧张时优先砍掉的可选装备
OPTIONAL = {
    "防晒霜", "帽子", "墨镜", "洗衣袋", "营地灯", "登山杖",
    "防水袋", "液体分装瓶", "速干衣",
}

_WATER_WORDS = ("游泳", "浮潜", "皮划艇", "漂流", "海边", "沙滩", "潜水")
_FORMAL_WORDS = ("见客户", "商务", "正式", "会议", "面试", "婚礼", "晚宴", "汇报", "签约")
_HIKE_WORDS = ("徒步", "登山", "爬山", "越野")
_COLD_THRESHOLD = 15


def _append(reason: str, extra: str) -> str:
    if not extra:
        return reason
    if not reason:
        return extra
    if extra in reason:
        return reason
    return f"{reason}；{extra}"


def derive_gear(
    facts: TripFacts,
    itinerary: Itinerary,
    extra_text: str = "",
) -> List[GearItem]:
    """按整趟事实推导装备清单；extra_text 用于保留用户原话里的场景词。"""
    text = f"{activities_text(itinerary)} {facts.weather_summary} {extra_text}"
    items: Dict[str, GearItem] = {}

    def add(name: str, qty: int = 1, reason: str = "") -> None:
        qty = max(1, int(qty or 1))
        if name in items:
            existing = items[name]
            existing.qty = max(existing.qty, qty)
            existing.reason = _append(existing.reason, reason)
            return
        items[name] = GearItem(name=name, qty=qty, reason=reason)

    # 用户点名的衣服优先于从场景反推：
    # - 裙装 / 女性穿搭映射成商品库类目"女装"（检索连衣裙/半裙/上衣）；
    # - "男装/男款"映射到商品库类目"男装"；
    # - 其余开放集点名商品（如"黑色毛衣""中山装""唐装"）保留原名进清单。
    from app.nlu.purchase import extract_purchase_targets

    for wanted in facts.purchase_items or []:
        if "男装" in wanted or "男款" in wanted:
            add("男装", 1, f"用户点名：{wanted}")
            items["男装"].user_requested = True
            continue
        if "裙" in wanted or any(word in wanted for word in ("衣服", "穿搭", "女装")):
            add("女装", 1, f"用户点名：{wanted}")
            items["女装"].user_requested = True
            continue
        targets = extract_purchase_targets(wanted)
        for target in targets:
            add(target.name, 1, f"用户点名：{wanted}")
            items[target.name].user_requested = True

    people = facts.effective_people
    if facts.is_camping:
        add("帐篷", math.ceil(people / 2), f"规则（露营过夜，{people} 人）")
        add("睡袋", people, "规则（露营过夜）")
        add("防潮垫", people, "规则（露营过夜）")
        add("头灯", people, "规则（露营夜间照明）")

    # 取消“低于多少度就必加羽绒服 / 降水必加登山鞋 / 天数必加 T恤”等硬塞穿衣规则；
    # 穿衣与出行建议交由规划模型结合天气/场景自由判断并写明具体触发依据，避免强塞无关衣物。
    if facts.is_camping and facts.min_temp_c is not None and facts.min_temp_c <= _COLD_THRESHOLD and "睡袋" in items:
        items["睡袋"].reason = (
            f"规则（露营过夜 + 天气最低 {facts.min_temp_c:.0f}℃，温标 ≤ {facts.min_temp_c - 5:.0f}℃）"
        )

    if any(word in text for word in _WATER_WORDS):
        add("泳衣", 1, "规则（行程含水上活动）")
        add("速干衣", 1, "规则（行程含水上活动）")
        add("防水袋", 1, "规则（行程含水上活动）")
        add("防晒霜", 1, "规则（行程含水上活动）")
        add("帽子", 1, "规则（行程含水上活动）")
        add("墨镜", 1, "规则（行程含水上活动）")

    if any(word in text for word in _FORMAL_WORDS):
        add("西装", 1, "规则（行程含正式场合）")
        add("皮鞋", 1, "规则（行程含正式场合）")

    if facts.aqi_max is not None and facts.aqi_max >= 150:
        add("口罩", 1, f"规则（空气质量 AQI {facts.aqi_max:.0f}）")

    if facts.with_kids:
        add("湿巾", 1, "规则（同行有儿童）")

    if facts.transport == "flight":
        add("液体分装瓶", 1, "规则（乘机随身液体限制）")

    if any(word in text for word in _HIKE_WORDS):
        add("登山鞋", 1, "规则（行程含徒步/登山）")
        add("背包", 1, "规则（行程含徒步/登山）")

    return list(items.values())


def _same_name(left: str, right: str) -> bool:
    import re

    a = re.sub(r"\s+", "", str(left or ""))
    b = re.sub(r"\s+", "", str(right or ""))
    if not a or not b:
        return False
    return a == b or (len(a) >= 2 and len(b) >= 2 and (a in b or b in a))


def merge_suggestions(
    gear: List[GearItem],
    suggestions: List[GearItem],
) -> List[GearItem]:
    """把模型补充的装备并进规则清单：同名合并，不同名作为长尾补进来。

    长尾项同样要过检索：库里没有就不会出现在最终清单里。
    """
    for suggestion in suggestions or []:
        name = str(suggestion.name or "").strip()
        if len(name) < 2:
            continue
        canonical = canonical_gear_name(name)
        match = next(
            (
                item for item in gear
                if _same_name(item.name, name)
                or (canonical and canonical_gear_name(item.name) == canonical)
            ),
            None,
        )
        if match:
            match.qty = max(match.qty, max(1, int(suggestion.qty or 1)))
            match.reason = _append(match.reason, suggestion.reason or "模型补充")
            continue
        gear.append(
            GearItem(
                name=name,
                qty=max(1, int(suggestion.qty or 1)),
                reason=suggestion.reason or "模型补充",
            )
        )
    return gear
