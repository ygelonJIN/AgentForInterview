"""M3 单元测试：商品消费档次锚定 + Travel×Commerce 双 Agent 统一代价协商 + 行程变更联动 + 取消强制滑块。"""
from __future__ import annotations

from app.travel_planner.arbiter import negotiate_plan
from app.travel_planner.commerce_bridge import (
    infer_spending_tier,
    propose_commerce_concessions,
    sync_gear_with_travel_action,
)
from app.trip_gear.itinerary import total_cost as itinerary_total_cost
from app.trip_gear.models import DayPlan, GearItem, Itinerary, ItineraryItem, TripFacts
from app.trip_gear.repair import RepairAction, apply_action


def test_spending_tier_anchors_economy_comfort_and_premium():
    econ = infer_spending_tier(TripFacts(destination="杭州", days=3, people=2, budget=2000, lodging_budget=260))
    comf = infer_spending_tier(TripFacts(destination="杭州", days=3, people=2, budget=4500, lodging_budget=480))
    prem = infer_spending_tier(TripFacts(destination="三亚", days=3, people=2, budget=12000, lodging_budget=950))

    assert econ.tier == "economy" and econ.price_quantile_high <= 0.6
    assert comf.tier == "comfort"
    assert prem.tier == "premium" and prem.min_rating >= 4.5


def test_arbiter_zero_rounds_when_within_budget():
    facts = TripFacts(destination="杭州", days=2, people=2, budget=5000, lodging="hotel", lodging_budget=400)
    itin = Itinerary(
        destination="杭州",
        days=[
            DayPlan(day=1, items=[ItineraryItem(time="09:00", activity="西湖", duration_min=120, cost=100)], lodging="hotel", lodging_cost=400),
            DayPlan(day=2, items=[ItineraryItem(time="09:00", activity="灵隐寺", duration_min=120, cost=150)]),
        ],
    )
    gear = [GearItem(name="防晒霜", qty=1, status="need_buy")]
    products = {"防晒霜": {"name": "防晒霜", "price": 120, "subcategory": "防晒", "stock": 10, "rating": 4.7}}

    res = negotiate_plan(facts, itin, gear, products, with_gear=True)
    assert res.converged is True
    assert res.rounds == 0
    assert res.initial_gap == 0.0


def test_arbiter_alternates_commerce_and_travel_concessions_to_converge():
    """总预算 4500，初始 5380（超 880）：裁判应按代价升序交替采纳 Commerce 省略/降档 + Travel 免费替代，1 轮收敛。"""
    facts = TripFacts(destination="川西", days=3, people=2, budget=4500, lodging="camp")
    itin = Itinerary(
        destination="川西",
        intercity_cost=1600,
        days=[
            DayPlan(day=1, items=[ItineraryItem(time="09:00", activity="到达营地", duration_min=120, cost=200)], lodging="camp", lodging_cost=100),
            DayPlan(day=2, items=[ItineraryItem(time="09:00", activity="收费观光车与营地升级", duration_min=180, cost=400)], lodging="camp", lodging_cost=100),
            DayPlan(day=3, items=[ItineraryItem(time="09:00", activity="返程", duration_min=120, cost=500)]),
        ],
    )
    # 行程 = 1600 + 200 + 100 + 400 + 100 + 500 = 2900
    gear = [
        GearItem(name="睡袋", qty=1, status="need_buy"),
        GearItem(name="冲锋衣", qty=1, status="need_buy"),
        GearItem(name="营地灯", qty=1, status="need_buy"),  # 可选配饰
    ]
    products = {
        "睡袋": {"name": "暖冬 -5C 睡袋", "price": 700, "subcategory": "睡袋", "stock": 5, "rating": 4.8},
        "冲锋衣": {"name": "凯乐石冲锋衣", "price": 1640, "subcategory": "冲锋衣", "stock": 5, "rating": 4.8},
        "营地灯": {"name": "露营灯", "price": 140, "subcategory": "营地灯", "stock": 5, "rating": 4.6},
    }
    # 商品 = 2480，合计 = 5380，缺口 = 880

    def fake_alt(subcategory="", max_price=None, limit=10):
        if subcategory == "冲锋衣":
            return [
                {"name": "劣质地摊冲锋衣", "price": 120, "subcategory": "冲锋衣", "stock": 10, "rating": 3.2},
                {"name": "探路者实用冲锋衣", "price": 1220, "subcategory": "冲锋衣", "stock": 10, "rating": 4.6},
            ]
        return []

    res = negotiate_plan(facts, itin, gear, products, with_gear=True, find_alternatives=fake_alt)
    # 营地灯省略(省140) + 冲锋衣降档(不采纳评分3.2的地摊款，采纳探路者，若按价格排序需检查过滤) + 行程收费点换免费(省400)
    assert res.rounds >= 2
    agents_involved = {s.agent for s in res.steps}
    assert "commerce" in agents_involved
    assert "travel" in agents_involved
    assert res.remaining_gap < res.initial_gap


def test_arbiter_surfaces_confirm_action_and_syncs_gear_when_approved():
    """极限预算下自动让步不够，应暴露 change_lodging 待确认动作；批准后自动联动移出露营三大件。"""
    facts = TripFacts(destination="川西", days=2, people=2, budget=2400, lodging="camp")
    itin = Itinerary(
        destination="川西",
        intercity_cost=1200,
        days=[
            DayPlan(day=1, items=[ItineraryItem(time="09:00", activity="徒步", duration_min=180, cost=0)], lodging="camp", lodging_cost=100),
            DayPlan(day=2, items=[ItineraryItem(time="09:00", activity="返程", duration_min=120, cost=0)]),
        ],
    )
    gear = [
        GearItem(name="帐篷", qty=1, status="need_buy"),
        GearItem(name="睡袋", qty=2, status="need_buy"),
        GearItem(name="防潮垫", qty=2, status="need_buy"),
    ]
    products = {
        "帐篷": {"name": "双人帐篷", "price": 900, "subcategory": "帐篷", "stock": 5, "rating": 4.7},
        "睡袋": {"name": "羽绒睡袋", "price": 450, "subcategory": "睡袋", "stock": 5, "rating": 4.8},
        "防潮垫": {"name": "充气防潮垫", "price": 150, "subcategory": "防潮垫", "stock": 5, "rating": 4.6},
    }
    res = negotiate_plan(facts, itin, gear, products, with_gear=True)
    assert res.converged is False
    assert any(a.kind == "change_lodging" and a.requires_confirm for a in res.pending_confirm)

    # 模拟用户点头批准露营改民宿
    swap = next(a for a in res.pending_confirm if a.kind == "change_lodging")
    apply_action(swap, gear, products, itinerary=itin, facts=facts, force=True)
    assert all(item.status == "skipped" for item in gear)
    assert products == {}
    assert itinerary_total_cost(itin) <= 2400


def test_downgrade_lodging_and_transport_apply_cleanly():
    facts = TripFacts(destination="成都", days=3, people=2, transport="flight", lodging="hotel", lodging_budget=600)
    itin = Itinerary(
        destination="成都",
        intercity_cost=3200,
        days=[
            DayPlan(day=1, items=[ItineraryItem(time="10:00", activity="宽窄巷子", duration_min=120, cost=0)], lodging="hotel", lodging_cost=600),
            DayPlan(day=2, items=[ItineraryItem(time="10:00", activity="熊猫基地", duration_min=180, cost=110)], lodging="hotel", lodging_cost=600),
            DayPlan(day=3, items=[ItineraryItem(time="10:00", activity="返程", duration_min=120, cost=0)]),
        ],
    )
    lodging_act = RepairAction(kind="downgrade_lodging", name="降档", saving=360, reason="降档", requires_confirm=True, meta={"new_nightly": 420})
    apply_action(lodging_act, [], {}, itinerary=itin, facts=facts, force=True)
    assert facts.lodging_budget == 420
    assert itin.days[0].lodging_cost == 420

    trans_act = RepairAction(kind="downgrade_transport", name="机票改高铁", saving=2720, reason="改高铁", requires_confirm=True, meta={"saving": 2720})
    apply_action(trans_act, [], {}, itinerary=itin, facts=facts, force=True)
    assert facts.transport == "rail"
    assert itin.intercity_cost == 480
