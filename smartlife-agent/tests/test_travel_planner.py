"""M2 单元测试：一次成型空间时间排程、0-Key 定位、探索模式、局部 Diff 修订与 Travel 让步。"""
from __future__ import annotations

import asyncio
import json

from app.travel_planner.concessions import propose_travel_concessions
from app.travel_planner.editor import apply_local_edit, parse_edit_instruction
from app.travel_planner.explorer import explore_destinations, is_explore_request
from app.travel_planner.locator import GeoPoint, haversine_km, haversine_transit
from app.travel_planner.scheduler import PlaceCandidate, schedule_itinerary
from app.trip_gear.itinerary import validate as validate_itinerary
from app.trip_gear.models import GearItem, TripFacts


def test_scheduler_dedup_time_capacity_and_no_overlap():
    """迪士尼整日大项应独占一天；市区小点按时间容量聚到一天；重复点必须去重且零时间重叠。"""
    facts = TripFacts(destination="上海", days=2, people=2, lodging="hotel", lodging_budget=400)
    candidates = [
        PlaceCandidate(name="上海迪士尼度假区", city="上海", duration_min=480, cost=900, time_slot="morning", indoor=False, lat=31.144, lng=121.657),
        PlaceCandidate(name="上海迪士尼度假区", city="上海", duration_min=480, cost=900, time_slot="morning", indoor=False, lat=31.144, lng=121.657),
        PlaceCandidate(name="豫园", city="上海", duration_min=90, cost=80, time_slot="morning", indoor=False, lat=31.227, lng=121.492),
        PlaceCandidate(name="城隍庙小吃", city="上海", duration_min=60, cost=100, time_slot="anytime", indoor=True, lat=31.226, lng=121.492),
        PlaceCandidate(name="南京路步行街", city="上海", duration_min=90, cost=0, time_slot="afternoon", indoor=False, lat=31.235, lng=121.475),
        PlaceCandidate(name="外滩夜景", city="上海", duration_min=90, cost=0, time_slot="evening", indoor=False, lat=31.240, lng=121.490),
    ]

    result = asyncio.run(schedule_itinerary(candidates, facts, use_osrm=False))
    itinerary = result.itinerary

    assert len(itinerary.days) == 2
    all_names = [item.activity for d in itinerary.days for item in d.items]
    # 去重：迪士尼只出现 1 次
    assert all_names.count("上海迪士尼度假区") == 1
    assert len(all_names) == 5

    # 迪士尼独占 1 天，市区 4 个小点装进另一天
    sizes = sorted(len(d.items) for d in itinerary.days)
    assert sizes == [1, 4]

    # 市区那天：豫园(morning)在前，外滩夜景(evening)一定在最后
    city_day = next(d for d in itinerary.days if len(d.items) == 4)
    assert city_day.items[0].activity == "豫园"
    assert city_day.items[-1].activity == "外滩夜景"

    # 零时间重叠
    issues = validate_itinerary(itinerary)
    assert not any(i.code == "time_overlap" for i in issues)


def test_scheduler_aligns_rainy_day_to_indoor_cluster():
    """降水概率高的那一天应自动匹配室内占比最高的地理簇，无需二次修复。"""
    facts = TripFacts(destination="杭州", days=2, people=2)
    candidates = [
        # 室外西湖西线簇
        PlaceCandidate(name="灵隐寺", city="杭州", duration_min=180, indoor=False, lat=30.241, lng=120.101),
        PlaceCandidate(name="茅家埠徒步", city="杭州", duration_min=180, indoor=False, lat=30.246, lng=120.130),
        # 室内博物馆簇
        PlaceCandidate(name="中国丝绸博物馆", city="杭州", duration_min=180, indoor=True, lat=30.224, lng=120.148),
        PlaceCandidate(name="杭州博物馆", city="杭州", duration_min=180, indoor=True, lat=30.240, lng=120.165),
    ]

    result = asyncio.run(schedule_itinerary(
        candidates,
        facts,
        day_precip={1: 10.0, 2: 90.0},
        use_osrm=False,
    ))
    day2 = result.itinerary.days[1]
    assert all(item.indoor is True for item in day2.items)


def test_scheduler_minimizes_transit_time_with_slot_locks():
    """同一天内应按最小总通勤耗时重排，且严格遵守 morning < afternoon < evening。"""
    facts = TripFacts(destination="杭州", days=1, people=1)
    # 故意给一个东西来回折返的乱序：北(30.30) -> 南(30.15) -> 北(30.29) -> 南(30.16)
    candidates = [
        PlaceCandidate(name="北点A", city="杭州", duration_min=60, time_slot="morning", lat=30.30, lng=120.15),
        PlaceCandidate(name="南点B", city="杭州", duration_min=60, time_slot="anytime", lat=30.15, lng=120.15),
        PlaceCandidate(name="北点C", city="杭州", duration_min=60, time_slot="anytime", lat=30.29, lng=120.15),
        PlaceCandidate(name="南点夜市D", city="杭州", duration_min=60, time_slot="evening", lat=30.16, lng=120.15),
    ]

    result = asyncio.run(schedule_itinerary(candidates, facts, use_osrm=False))
    names = [item.activity for item in result.itinerary.days[0].items]
    # 最优顺路：北A -> 北C -> 南B -> 南D（不来回折返）
    assert names == ["北点A", "北点C", "南点B", "南点夜市D"]
    assert result.metrics["saved_transit_min"] > 0


def test_explore_mode_respects_excluded_cities_and_attaches_weather():
    class FakeResp:
        def __init__(self, content):
            self.content = content

    class FakeLLM:
        async def ainvoke(self, messages):
            return FakeResp(json.dumps({
                "options": [
                    {"city": "苏州", "highlight": "古镇慢游", "tags": ["古镇"], "reason": "近且舒服", "estimated_total": 2100},
                    {"city": "南京", "highlight": "金陵美食", "tags": ["美食"], "reason": "碳水天堂", "estimated_total": 2300},
                    {"city": "扬州", "highlight": "早茶瘦西湖", "tags": ["美食"], "reason": "慢节奏", "estimated_total": 2000},
                ]
            }, ensure_ascii=False))

    facts = TripFacts(origin="上海", days=3, budget=2500)
    assert is_explore_request("上海出发，周末3天预算2500想看古镇吃美食，还没想好去哪", facts) is True

    res = asyncio.run(explore_destinations(
        "换一批，不想去苏州",
        facts,
        llm=FakeLLM(),
        excluded_cities=["苏州"],
        weather_fn=lambda city, start, days: {"days": [{"condition": "晴", "temp_min": 14, "temp_max": 22}]},
    ))
    cities = [o.city for o in res.options]
    assert "苏州" not in cities
    assert cities == ["南京", "扬州"]
    assert all("14–22°C" in o.weather_summary for o in res.options)


def test_local_diff_edit_locks_untouched_days():
    facts = TripFacts(destination="杭州", days=3, people=2)
    candidates = [
        PlaceCandidate(name="西湖", city="杭州", duration_min=180, pinned_day=1, lat=30.25, lng=120.14),
        PlaceCandidate(name="灵隐寺", city="杭州", duration_min=120, pinned_day=2, lat=30.24, lng=120.10),
        PlaceCandidate(name="雷峰塔", city="杭州", duration_min=120, pinned_day=2, lat=30.23, lng=120.14),
        PlaceCandidate(name="宋城", city="杭州", duration_min=150, cost=300, pinned_day=2, lat=30.17, lng=120.10),
        PlaceCandidate(name="省博", city="杭州", duration_min=120, pinned_day=3, lat=30.25, lng=120.14),
    ]
    base = asyncio.run(schedule_itinerary(candidates, facts, use_osrm=False)).itinerary

    inst = parse_edit_instruction("第2天太累了，改轻松点")
    assert inst.kind == "relax_day"
    edited, diff = apply_local_edit(base, inst)
    assert diff.applied is True
    assert diff.modified_days == [2]
    assert diff.locked_days == [1, 3]
    # D1 和 D3 完全不动
    assert [i.activity for i in edited.days[0].items] == [i.activity for i in base.days[0].items]
    assert [i.activity for i in edited.days[2].items] == [i.activity for i in base.days[2].items]
    # D2 少了一项且费用降低
    assert len(edited.days[1].items) == len(base.days[1].items) - 1
    assert diff.cost_after < diff.cost_before


def test_travel_concessions_cover_free_lodging_transport_and_camp():
    facts = TripFacts(
        origin="上海",
        destination="成都",
        days=3,
        people=2,
        transport="flight",
        lodging="hotel",
        lodging_budget=600,
    )
    candidates = [
        PlaceCandidate(name="高价主题乐园", city="成都", duration_min=240, cost=520, pinned_day=2),
    ]
    itinerary = asyncio.run(schedule_itinerary(candidates, facts, use_osrm=False)).itinerary
    actions = propose_travel_concessions(facts, itinerary)
    kinds = {a.kind for a in actions}
    assert {"soften_activity", "downgrade_lodging", "downgrade_transport"} <= kinds

    # 露营场景应生成净省为正的 change_lodging
    camp_facts = TripFacts(destination="川西", days=2, people=2, lodging="camp")
    camp_itin = asyncio.run(schedule_itinerary([], camp_facts, use_osrm=False)).itinerary
    gear = [
        GearItem(name="帐篷", qty=1, status="need_buy"),
        GearItem(name="睡袋", qty=2, status="need_buy"),
        GearItem(name="防潮垫", qty=2, status="need_buy"),
    ]
    products = {
        "帐篷": {"price": 800},
        "睡袋": {"price": 400},
        "防潮垫": {"price": 150},
    }
    camp_actions = propose_travel_concessions(camp_facts, camp_itin, gear=gear, products=products)
    assert any(a.kind == "change_lodging" and a.requires_confirm and a.saving > 0 for a in camp_actions)


def test_haversine_transit_handles_walk_city_and_suburb():
    a = GeoPoint(lat=30.250, lng=120.150)
    near = GeoPoint(lat=30.255, lng=120.152)
    far = GeoPoint(lat=31.000, lng=120.500)
    assert haversine_km(a.lat, a.lng, near.lat, near.lng) < 1.0
    assert haversine_transit(a, near).minutes >= 5
    assert haversine_transit(a, far).minutes >= 60


def test_meals_stay_in_own_day_and_proper_order():
    """回归：早餐/午餐/晚餐锁在原天且按早中晚穿插，绝不出现 12:45 吃早餐。"""
    facts = TripFacts(destination="杭州", days=2, people=1)
    candidates = [
        PlaceCandidate(name="早餐：酒店早餐", city="杭州", category="meal", pinned_day=1, fixed_time="08:00", duration_min=45),
        PlaceCandidate(name="午餐：湖滨杭帮菜", city="杭州", category="meal", pinned_day=1, fixed_time="12:00", duration_min=60),
        PlaceCandidate(name="晚餐：河坊街晚餐", city="杭州", category="meal", pinned_day=1, fixed_time="18:00", duration_min=60),
        PlaceCandidate(name="早餐：D2 早餐", city="杭州", category="meal", pinned_day=2, fixed_time="08:00", duration_min=45),
        PlaceCandidate(name="灵隐寺", place="灵隐寺", city="杭州", category="sight", duration_min=120, lat=30.241, lng=120.101),
        PlaceCandidate(name="西湖断桥", place="西湖断桥", city="杭州", category="sight", duration_min=90, lat=30.258, lng=120.151),
    ]
    res = asyncio.run(schedule_itinerary(candidates, facts, use_osrm=False))
    d1_names = [it.activity for it in res.itinerary.days[0].items]
    d2_names = [it.activity for it in res.itinerary.days[1].items]
    assert d1_names[0] == "早餐：酒店早餐"
    assert d1_names[-1] == "晚餐：河坊街晚餐"
    assert "早餐：D2 早餐" not in d1_names
    assert d2_names[0] == "早餐：D2 早餐"
    assert res.itinerary.days[0].items[0].time == "08:00"


def test_last_day_return_flight_always_at_end_and_mid_day_not_emptied():
    """回归：最后一天大交通（即使文案不含“返程”二字）必须绝对置尾，且不会把中间全天日抽空。"""
    facts = TripFacts(origin="上海", destination="北京", days=3, people=2, transport="flight")
    candidates = [
        # Day 1
        PlaceCandidate(name="飞机 上海→北京（2人）", city="北京", category="transport", pinned_day=1, fixed_time="08:00", duration_min=150),
        PlaceCandidate(name="中国国家博物馆", place="中国国家博物馆", city="北京", category="sight", preferred_day=1, duration_min=150, lat=39.904, lng=116.401),
        # Day 2（2 个景点不应被抽空）
        PlaceCandidate(name="酒店早餐", city="北京", category="meal", pinned_day=2, fixed_time="08:00", duration_min=45),
        PlaceCandidate(name="故宫博物院", place="故宫博物院", city="北京", category="sight", preferred_day=2, duration_min=180, lat=39.916, lng=116.397),
        PlaceCandidate(name="首都博物馆", place="首都博物馆", city="北京", category="sight", preferred_day=2, duration_min=150, lat=39.905, lng=116.342),
        # Day 3（返程文案故意不写“返程”二字）
        PlaceCandidate(name="酒店附近早餐", city="北京", category="meal", pinned_day=3, fixed_time="08:00", duration_min=45),
        PlaceCandidate(name="中国科学技术馆", place="中国科学技术馆", city="北京", category="sight", preferred_day=3, duration_min=150, lat=39.969, lng=116.398),
        PlaceCandidate(name="博物馆附近午餐", city="北京", category="meal", pinned_day=3, fixed_time="11:30", duration_min=60),
        PlaceCandidate(name="地铁前往首都机场（2人）", city="北京", category="transport", pinned_day=3, fixed_time="13:00", duration_min=60),
        PlaceCandidate(name="机场候机并简餐", city="北京", category="transport", pinned_day=3, fixed_time="14:15", duration_min=90),
        PlaceCandidate(name="飞机 北京→上海（2人）", city="北京", category="transport", pinned_day=3, fixed_time="16:00", duration_min=150),
    ]
    res = asyncio.run(schedule_itinerary(candidates, facts, use_osrm=False))

    # Day 2 两个景点完整保留，不被抽空
    d2_sights = [it.activity for it in res.itinerary.days[1].items if it.category == "sight"]
    assert set(d2_sights) == {"故宫博物院", "首都博物馆"}

    # Day 3 早餐与科技馆必须在前往机场和飞回上海之前，飞回上海必须是最后一条
    d3_names = [it.activity for it in res.itinerary.days[2].items]
    assert d3_names[0] == "酒店附近早餐"
    assert d3_names.index("中国科学技术馆") < d3_names.index("地铁前往首都机场（2人）")
    assert d3_names[-1] == "飞机 北京→上海（2人）"


