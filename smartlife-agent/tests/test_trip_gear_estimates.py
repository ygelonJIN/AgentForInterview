"""机票/住宿估算：把 5000 元真正算完整，而不是只算地面花费。"""

import pytest

from app.trip_gear.estimates import (
    CAMP_PER_PERSON_NIGHT,
    FLIGHT_PER_PERSON_LEG,
    HOTEL_PER_ROOM_NIGHT,
    RAIL_PER_PERSON_LEG,
    apply_estimates,
    intercity_estimate,
    lodging_estimate,
)
from app.trip_gear.itinerary import total_cost
from app.trip_gear.models import DayPlan, Itinerary, ItineraryItem, TripFacts


def _facts(**kwargs):
    # 每晚预算必须写成"用户说过"的：住宿不再有 300 的默认值，
    # 没给预算就不估算（见 test_lodging_without_nightly_budget_is_not_estimated）。
    base = dict(
        origin="上海", destination="广东", cities=["汕头", "广州", "深圳"],
        days=7, people=2, budget=5000, transport="flight", lodging="hotel",
        lodging_budget=HOTEL_PER_ROOM_NIGHT,
    )
    base.update(kwargs)
    return TripFacts(**base)


def _itinerary(days=7):
    return Itinerary(
        destination="广东",
        days=[
            DayPlan(day=i + 1, items=[ItineraryItem(time="10:00", activity="活动", cost=100)])
            for i in range(days)
        ],
    )


def test_flight_round_trip_plus_intra_city_rail():
    amount, notes = intercity_estimate(_facts())

    assert amount == pytest.approx(2 * FLIGHT_PER_PERSON_LEG * 2 + 2 * RAIL_PER_PERSON_LEG * 2)
    assert "机票 2 段" in notes[0]
    assert "城际高铁 2 段" in notes[0]


def test_train_trip_counts_round_trip_and_between_cities():
    amount, _ = intercity_estimate(_facts(transport="train"))

    assert amount == pytest.approx(4 * RAIL_PER_PERSON_LEG * 2)


def test_lodging_uses_room_night_and_six_nights():
    amount, notes = lodging_estimate(_facts(), 6)

    assert amount == pytest.approx(HOTEL_PER_ROOM_NIGHT * 1 * 6)
    assert "6 晚" in notes[0]


def test_lodging_without_nightly_budget_is_not_estimated():
    """没说每晚预算就不估算：不拿 300 经济型替用户编一个数字。"""
    amount, notes = lodging_estimate(_facts(lodging="hotel", lodging_budget=None), 6)

    assert amount == 0.0
    assert "未计入总预算" in notes[0]


def test_camping_uses_person_night():
    amount, _ = lodging_estimate(_facts(lodging="camp"), 2)

    assert amount == pytest.approx(CAMP_PER_PERSON_NIGHT * 2 * 2)


def test_apply_estimates_charges_only_real_nights_and_adds_intercity():
    itinerary = apply_estimates(_itinerary(7), _facts())

    assert itinerary.days[-1].lodging_cost == 0
    assert itinerary.days[0].lodging_cost == pytest.approx(HOTEL_PER_ROOM_NIGHT)  # 用户说的一晚价
    assert itinerary.intercity_cost == pytest.approx(3680)
    # 条目 700 + 住宿 6×300 + 城际 3680
    assert total_cost(itinerary) == pytest.approx(700 + 1800 + 3680)


def test_one_day_trip_has_no_lodging():
    itinerary = apply_estimates(_itinerary(1), _facts(days=1))

    assert itinerary.days[0].lodging_cost == 0


def test_panel_marks_estimates_and_includes_intercity_in_total():
    from app.ui.theme import plan_panels_html

    itinerary = apply_estimates(_itinerary(2), _facts(days=2))
    html = plan_panels_html({
        "facts": {"budget": 5000, "destination": "广东", "people": 2,
                  "budget_scope": "all_in"},
        "itinerary": itinerary.model_dump(),
        "gear": [], "products": {}, "issues": [], "constraints": [],
    })

    assert "含城际估算 ¥3680" in html
    assert "住宿估算" in html
    assert "机票 2 段" in html


def test_model_itemized_transport_is_not_counted_twice():
    """模型把大交通写成当天条目时，不再叠一层总额估算（否则同一笔钱算两遍）。"""
    itinerary = _itinerary(2)
    itinerary.days[0].items.append(
        ItineraryItem(time="08:00", activity="高铁 上海→广州（2 人）", cost=480)
    )
    result = apply_estimates(itinerary, _facts(transport="train"), trust_items=True)

    assert result.intercity_cost == 0.0
    assert any("条目" in note for note in result.estimate_notes)


def test_model_lodging_wins_over_the_rule_estimate():
    itinerary = _itinerary(2)
    itinerary.days[0].lodging_cost = 520
    result = apply_estimates(itinerary, _facts(), trust_items=True)

    assert result.days[0].lodging_cost == 520
    assert any("模型估算" in note for note in result.estimate_notes)


def test_daily_itinerary_shows_lodging_and_intercity_rows():
    """逐日行程里必须能看到住宿和城际交通：它们占了总预算的一大半。"""
    from app.ui.theme import plan_panels_html

    itinerary = _itinerary(3)
    itinerary.days[0].items.append(
        ItineraryItem(time="08:00", activity="西湖", cost=100)
    )
    itinerary = apply_estimates(itinerary, _facts(days=3))
    html = plan_panels_html({
        "facts": {"budget": 5000, "destination": "广东", "people": 2,
                  "budget_scope": "all_in"},
        "itinerary": itinerary.model_dump(),
        "gear": [], "products": {}, "issues": [], "constraints": [],
    })

    assert "住宿<small>酒店 · 估算</small>" in html
    assert "城际交通<small>机票/高铁 · 估算</small>" in html
    # 住宿只算真实过夜的 2 晚（3 天 → 2 晚），最后一天没有住宿行
    assert html.count("住宿<small>") == 2


def test_transport_items_without_prices_fall_back_to_the_estimate():
    """模型写了"机票 上海→广州"却没写金额：按单价补上，别让大交通整块消失。"""
    itinerary = _itinerary(2)
    itinerary.days[0].items.append(
        ItineraryItem(time="08:00", activity="机票 上海→广州（2 人）", cost=0)
    )

    result = apply_estimates(itinerary, _facts(transport="flight"), trust_items=True)

    assert result.intercity_cost > 0
    assert any("没有金额" in note for note in result.estimate_notes)


def test_bus_and_ferry_are_disclosed_not_priced():
    """大巴/轮渡没有公开单价：不编数字，写"未估算"，有逐日条目就按条目算。"""
    for mode, label in (("bus", "大巴"), ("ferry", "轮渡")):
        amount, notes = intercity_estimate(_facts(transport=mode))
        assert amount == 0.0
        assert any(label in note for note in notes)
        assert any("不估算" in note for note in notes)


def test_undecided_and_mixed_transport_are_not_estimated():
    amount, notes = intercity_estimate(_facts(transport="undecided"))
    assert amount == 0.0
    assert any("未定" in note for note in notes)

    amount, notes = intercity_estimate(_facts(transport="mixed"))
    assert amount == 0.0
    assert any("混合" in note for note in notes)


def test_from_plan_output_does_not_double_charge_two_person_hotel_lodging():
    """2 人住酒店每晚 300：_from_plan_output 不应按人头预填 600，应交由 apply_estimates 按 1 间 × (days-1) 晚算。"""
    from app.trip_gear.service import TripGearService, _PlanOutput

    facts = _facts(destination="北京", cities=[], days=5, people=2, budget=4000, transport="train", lodging="hotel", lodging_budget=300.0)
    output = _PlanOutput.model_validate({
        "days": [
            {"day": i + 1, "city": "北京", "items": [
                {"time": "09:00", "activity": "游览", "duration_min": 60, "cost": 50},
            ]}
            for i in range(5)
        ],
        "gear": [],
    })
    itinerary, _ = TripGearService._from_plan_output(facts, output)
    assert itinerary is not None
    applied = apply_estimates(itinerary, facts, trust_items=True)
    assert [day.lodging_cost for day in applied.days] == [300.0, 300.0, 300.0, 300.0, 0.0]


def test_plan_passes_ground_cap_even_when_trip_cap_is_none(monkeypatch):
    """travel 模式下没有 budget_split（trip_cap=None），也必须给模型传地面可花上限。"""
    import asyncio
    from types import SimpleNamespace
    from app.trip_gear.service import TripGearService

    captured = {}

    class _FakeLLM:
        async def ainvoke(self, messages):
            captured["human"] = messages[-1].content
            return SimpleNamespace(content='{"days": [{"day": 1, "city": "北京", "items": [{"time": "09:00", "activity": "故宫", "duration_min": 120, "cost": 40}]}], "gear": []}')

    svc = TripGearService.__new__(TripGearService)
    svc.llm = _FakeLLM()
    monkeypatch.setattr(svc, "_plan_messages", lambda facts_text: [SimpleNamespace(content=facts_text)])
    facts = _facts(destination="北京", cities=[], days=5, people=2, budget=4000, transport="train", lodging="hotel", lodging_budget=300.0, trip_cap=None)
    asyncio.run(svc._plan(facts, []))
    assert "行程预算上限：4000 元" in captured["human"]
    assert "地面可花上限：" in captured["human"]


def test_remaining_budget_respects_actual_itinerary_cost():
    """行程已花超 trip_cap 时，装备可用额度不能再按 gear_cap 硬花，必须受总预算剩余限制。"""
    from app.graphs.subgraphs.trip_gear import _remaining_budget

    facts = _facts(budget=5000, budget_scope="all_in", trip_cap=2000, gear_cap=3000)
    # 行程花了 4290，总预算 5000，即使 gear_cap=3000 也只能再花 710
    itinerary2 = Itinerary(
        destination="广州",
        days=[DayPlan(day=1, items=[ItineraryItem(time="09:00", activity="活动", cost=4290)])],
    )
    assert _remaining_budget(facts, itinerary2) == pytest.approx(710.0)

    # 行程花了 3400，总预算 5000，gear_cap=3000 时最多花 1600（总计不超 5000）
    itinerary3 = Itinerary(
        destination="广州",
        days=[DayPlan(day=1, items=[ItineraryItem(time="09:00", activity="活动", cost=3400)])],
    )
    assert _remaining_budget(facts, itinerary3) == pytest.approx(1600.0)


def test_enforce_trip_budget_cap_trims_non_transport_paid_items():
    """估算补齐后若超出 trip_cap，自动裁掉非交通收费地面项目。"""
    from app.graphs.subgraphs.trip_gear import _enforce_trip_budget_cap

    facts = _facts(origin="上海", destination="广州", cities=[], days=3, people=1, budget=5000, trip_cap=2000, transport="flight", lodging="hotel", lodging_budget=300)
    itinerary = Itinerary(
        destination="广州",
        days=[
            DayPlan(day=1, lodging_cost=300, items=[
                ItineraryItem(time="08:00", activity="机票 上海→广州", cost=800),
                ItineraryItem(time="14:00", activity="收费景区", cost=500),
            ]),
            DayPlan(day=2, lodging_cost=300, items=[
                ItineraryItem(time="10:00", activity="游乐场", cost=400),
                ItineraryItem(time="14:00", activity="免费公园", cost=0),
            ]),
            DayPlan(day=3, lodging_cost=0, items=[
                ItineraryItem(time="18:00", activity="机票 广州→上海", cost=800),
            ]),
        ],
    )
    capped = _enforce_trip_budget_cap(itinerary, facts)
    # 机票(1600) + 住宿(600) = 2200 > 2000，所有可裁收费地面项(500, 400)都被裁掉，交通与免费项保留
    remaining_activities = [item.activity for day in capped.days for item in day.items]
    assert "机票 上海→广州" in remaining_activities
    assert "机票 广州→上海" in remaining_activities
    assert "免费公园" in remaining_activities
    assert "收费景区" not in remaining_activities
    assert "游乐场" not in remaining_activities


def test_enforce_day_time_cap_trims_overflow_preserving_transport():
    """长途返程航班导致单日超 840 分钟时，裁掉可调整地面活动，保留航班与三餐。"""
    from app.graphs.subgraphs.trip_gear import _enforce_day_time_cap
    from app.trip_gear.itinerary import DAY_WINDOW_MIN

    facts = _facts(destination="纽约", cities=[], days=2, people=1, transport="flight")
    itinerary = Itinerary(
        destination="纽约",
        days=[
            DayPlan(day=2, items=[
                ItineraryItem(time="08:00", activity="酒店内早餐", duration_min=30, cost=40),
                ItineraryItem(time="08:45", activity="商场逛街", duration_min=180, cost=0),
                ItineraryItem(time="12:15", activity="午餐", duration_min=60, cost=120),
                ItineraryItem(time="13:30", activity="中央公园散步", duration_min=75, cost=0),
                ItineraryItem(time="15:00", activity="地铁去机场", duration_min=150, cost=160),
                ItineraryItem(time="18:00", activity="机票 纽约→上海", duration_min=480, cost=800),
            ]),
        ],
    )
    trimmed = _enforce_day_time_cap(itinerary, facts)
    total_min = sum(item.duration_min for item in trimmed.days[0].items)
    activities = [item.activity for item in trimmed.days[0].items]
    assert total_min <= DAY_WINDOW_MIN
    assert "机票 纽约→上海" in activities
    assert "地铁去机场" in activities
    assert "酒店内早餐" in activities
