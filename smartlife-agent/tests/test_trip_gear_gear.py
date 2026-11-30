"""装备派生与已有判定。"""

from app.trip_gear.gear import derive_gear
from app.trip_gear.itinerary import fallback_itinerary
from app.trip_gear.models import DayPlan, Itinerary, ItineraryItem, TripFacts
from app.trip_gear.owned import apply_owned, extract_from_memories, extract_owned


def _itinerary(*activities: str, days: int = 2) -> Itinerary:
    plans = []
    for day in range(1, days + 1):
        plans.append(
            DayPlan(
                day=day,
                items=[
                    ItineraryItem(time="10:00", activity=activity, duration_min=90, cost=0)
                    for activity in activities
                ],
            )
        )
    return Itinerary(destination="莫干山", days=plans)


def _by_name(gear):
    return {item.name: item for item in gear}


def test_camping_rules_cover_tent_bag_pad_and_lamp():
    facts = TripFacts(destination="莫干山", days=2, people=2, lodging="camp")
    gear = _by_name(derive_gear(facts, fallback_itinerary(facts)))

    assert gear["帐篷"].qty == 1
    assert gear["睡袋"].qty == 2
    assert gear["防潮垫"].qty == 2
    assert gear["头灯"].qty == 2
    assert "身份证" not in gear  # 只派生商品词，不再有"自备"清单


def test_cold_or_long_trip_no_longer_forces_unrequested_clothes():
    """取消"低于某温度/超过几天就硬塞羽绒服或T恤"的规则：交给带具体依据的模型建议。"""
    facts = TripFacts(
        destination="纽约",
        days=5,
        people=1,
        rain_probability=60,
        min_temp_c=1,
        purchase_items=["我要买一套西装"],
    )
    gear = _by_name(derive_gear(facts, _itinerary("漫步", days=5)))

    assert "西装" in gear and gear["西装"].user_requested is True
    assert "羽绒服" not in gear
    assert "T恤" not in gear
    assert "登山鞋" not in gear


def test_hike_and_flight_rules_keep_safety_and_compliance_items():
    facts = TripFacts(destination="丽江", days=2, people=1, transport="flight")
    gear = _by_name(derive_gear(facts, _itinerary("玉龙雪山徒步")))

    assert "登山鞋" in gear and "背包" in gear
    assert "液体分装瓶" in gear


def test_owned_items_mark_status_and_leave_only_the_gap():
    facts = TripFacts(destination="莫干山", days=2, people=2, lodging="camp")
    gear = derive_gear(facts, fallback_itinerary(facts))
    owned = extract_owned("我有帐篷和睡袋")

    apply_owned(gear, owned)
    items = _by_name(gear)

    assert items["帐篷"].status == "owned"
    assert items["睡袋"].status == "need_buy"
    assert items["睡袋"].qty == 1
    assert "还差 1 件" in items["睡袋"].reason


def test_wish_to_buy_is_not_treated_as_owned():
    assert extract_owned("我想买帐篷和睡袋") == []
    assert extract_owned("需要买一个防潮垫") == []


def test_existential_you_is_not_ownership():
    """"有一天去找朋友"里的"有"是"存在某一天"，不是"我拥有"。"""
    assert extract_owned("我在广东，我要去上海玩三天，有一天去找一个我在浦东的朋友") == []


def test_memory_ownership_keeps_its_source():
    memories = [
        {
            "content": "用户上周买了帐篷和登山杖",
            "metadata": {"memory_id": "abcd12345678"},
        }
    ]
    owned = extract_from_memories(memories)

    names = {item.name: item for item in owned}
    assert set(names) == {"帐篷", "登山杖"}
    assert names["帐篷"].source.startswith("记忆:abcd1234")


def test_explicit_outfit_request_becomes_a_women_clothing_need():
    """用户点名"女生一套衣服"要进装备清单，而不是等海边规则顺手补泳衣。"""
    from app.trip_gear.constraints import parse_purchase_items

    items = parse_purchase_items("上海出发去广东，女生想买一套衣服带去海边")
    assert items == ["女生想买一套衣服带去海边"]

    facts = TripFacts(
        origin="上海", destination="广东", cities=["汕头"],
        days=7, people=2, purchase_items=items,
    )
    gear = _by_name(derive_gear(facts, fallback_itinerary(facts)))

    assert "女装" in gear
    assert gear["女装"].user_requested is True
    assert "女生想买一套衣服" in gear["女装"].reason


def test_male_outfit_request_does_not_become_women_clothing():
    from app.trip_gear.constraints import parse_purchase_items

    assert parse_purchase_items("男生想买一套衣服带去海边") == []


def test_explicit_apparel_like_zhongshanzhuang_is_extracted_without_city_confusion():
    from app.nlu.slots import parse_cities
    from app.trip_gear.constraints import parse_purchase_items

    text = "去广州玩一周，预算5000块，我要买一套中山装。"
    assert parse_cities(text) == ["广州"]
    items = parse_purchase_items(text)
    assert items == ["我要买一套中山装"]

    facts = TripFacts(destination="广州", days=7, people=1, purchase_items=items)
    gear = _by_name(derive_gear(facts, fallback_itinerary(facts)))
    assert "中山装" in gear
    assert gear["中山装"].user_requested is True


def test_open_set_skirt_and_apparel_purchases_are_derived():
    from app.trip_gear.constraints import parse_purchase_items

    items = parse_purchase_items("去广州玩一周，预算5000元，我要买一条牛仔裙。")
    assert items == ["我要买一条牛仔裙"]
    facts = TripFacts(destination="广州", days=7, people=1, purchase_items=items)
    gear = _by_name(derive_gear(facts, fallback_itinerary(facts)))
    assert "女装" in gear
    assert gear["女装"].user_requested is True

    tang_items = parse_purchase_items("去北京玩三天，我想买一套唐装。")
    assert tang_items == ["我想买一套唐装"]
    tang_facts = TripFacts(destination="北京", days=3, people=1, purchase_items=tang_items)
    tang_gear = _by_name(derive_gear(tang_facts, fallback_itinerary(tang_facts)))
    assert "唐装" in tang_gear
    assert tang_gear["唐装"].user_requested is True


def test_multi_item_and_price_prefixed_purchases():
    from app.trip_gear.constraints import parse_purchase_items

    multi = parse_purchase_items("去北京玩三天，想入手一件卫衣和一条牛仔裤。")
    assert len(multi) == 2
    facts = TripFacts(destination="北京", days=3, people=1, purchase_items=multi)
    gear = _by_name(derive_gear(facts, fallback_itinerary(facts)))
    assert "卫衣" in gear and gear["卫衣"].user_requested is True
    assert "牛仔裤" in gear and gear["牛仔裤"].user_requested is True

    priced = parse_purchase_items("去北京玩三天，买个300块以内的冲锋衣。")
    assert priced and "冲锋衣" in priced[0]
    priced_facts = TripFacts(destination="北京", days=3, people=1, purchase_items=priced)
    priced_gear = _by_name(derive_gear(priced_facts, fallback_itinerary(priced_facts)))
    assert "冲锋衣" in priced_gear
    assert "300" not in priced_gear


def test_unmatched_user_requested_item_is_kept_in_gear_list():
    from app.trip_gear.models import GearItem
    from app.trip_gear.shopping import GearShopper

    gear = [GearItem(name="黑色毛衣", qty=1, reason="用户点名：我想要一件黑色毛衣", user_requested=True)]
    shopper = GearShopper(search=lambda query, limit=30: [])
    products = shopper.fill(gear, {}, remaining_budget=1000.0)
    assert products == {}
    assert len(gear) == 1
    assert gear[0].name == "黑色毛衣"
    assert gear[0].status == "need_buy"
    assert "商品库暂未匹配" in gear[0].reason


def test_unaffordable_protected_item_does_not_starve_other_gear():
    from app.trip_gear.models import GearItem
    from app.trip_gear.shopping import GearShopper

    gear = [
        GearItem(name="中山装", qty=1, reason="用户点名", user_requested=True),
        GearItem(name="口罩", qty=1, reason="规则（AQI）"),
    ]
    catalog = {
        "中山装": [{"id": 1, "name": "高定中山装", "price": 1180.0, "stock": 10}],
        "口罩": [{"id": 2, "name": "防霾口罩", "price": 29.0, "stock": 100}],
    }
    shopper = GearShopper(search=lambda query, limit=30: catalog.get(query, []))
    products = shopper.fill(gear, {}, remaining_budget=1000.0)
    assert "口罩" in products
    assert "中山装" not in products
