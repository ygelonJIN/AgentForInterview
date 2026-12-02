"""预算收口与禁止事后硬砍回归测试。"""
from __future__ import annotations

from app.graphs.subgraphs.trip_gear import _enforce_trip_budget_cap
from app.trip_gear.models import DayPlan, Issue, Itinerary, ItineraryItem, TripFacts
from app.trip_gear.verdict import judge


def test_地面单条收费活动超预算时降为免费而不留超支():
    itinerary = Itinerary(
        destination="杭州",
        days=[
            DayPlan(
                day=1,
                lodging_cost=300.0,
                items=[ItineraryItem(time="10:00", activity="收费景区", duration_min=120, cost=250.0)],
            ),
        ],
    )
    facts = TripFacts(destination="杭州", days=1, budget=400.0, trip_cap=400.0)
    capped = _enforce_trip_budget_cap(itinerary, facts)
    assert capped.days[0].items[0].cost == 0.0


def test_刚性底盘超预算直接判不可行且不出现硬砍选项():
    verdict = judge(
        [],
        [Issue(constraint="预算：1500 元", actual=3000, limit=1500, code="budget")],
        repair_options=[],
    )
    assert verdict.state == "infeasible"
    assert not verdict.ask
