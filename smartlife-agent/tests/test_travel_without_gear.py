"""travel（with_gear=False）没有 gear 节点，读装备时必须容错。

回归背景：verify / repair / verify_clarify / finalize 原来直接 ``state["gear"]``，
travel 链路里这个键根本不存在，于是走一遍规划就 ``KeyError: 'gear'``。
"""

import asyncio

from app.graphs.context import TurnContext
from app.graphs.subgraphs.travel import build_travel_graph
from app.graphs.subgraphs.trip_gear import _gear_items


class _Services:
    def get_chat_history(self, thread_id):
        return []


def test_gear_items_tolerates_missing_key():
    assert _gear_items({}) == []


# 出发地/交通/住宿现在是必问项：一次给全，才走得到规划那一步。
_TRAVEL_REQUEST = (
    "去杭州玩两天，一个人，明天出发，从上海出发，坐高铁，住酒店每晚300元"
)


def _run_travel(message: str):
    events = []
    graph = build_travel_graph()
    ctx = TurnContext(services=_Services(), trace_id="travel-no-gear", bound_writer=events.append)
    state = asyncio.run(graph.ainvoke(
        {
            "user_message": message,
            "thread_id": "travel-no-gear",
            "user_id": "u",
            "classification": {"intent": "travel", "route": "plan_and_execute", "sub_intent": "plan_trip"},
        },
        context=ctx,
    ))
    return state, events


def test_travel_plan_runs_without_a_gear_key():
    state, events = _run_travel(_TRAVEL_REQUEST)

    assert state["status"] == "ok"
    plan = [event for event in events if event.get("event") == "plan_result"][-1]["data"]
    assert plan["with_gear"] is False
    assert plan["gear"] == []


def test_travel_progress_reports_four_steps_and_no_gear_copy():
    _state, events = _run_travel(_TRAVEL_REQUEST)

    steps = [
        (event["data"]["step"], event["data"]["total"], event["data"]["description"])
        for event in events
        if event.get("event") == "step"
    ]
    # 每个阶段会发两条 step：开始时 active（带具体动作）、结束时 completed。
    # 这里只关心"跑了哪几步、编号对不对"，按首次出现顺序去重。
    order = []
    for step, total, _ in steps:
        if (step, total) not in order:
            order.append((step, total))
    assert order == [(1, 4), (2, 4), (3, 4), (4, 4)]
    assert not any("装备建议" in text for _, _, text in steps)


def test_clarify_timeout_leaves_room_for_external_facts():
    """追问补答会重跑 _load_facts，单条事实最坏吃到 FACT_TIMEOUT_SECONDS。

    回归背景：clarify 原本 timeout=5，而事实单条上限 8s，provider 一慢
    补答那步就 NodeTimeoutError，整轮失败。
    """
    from app.graphs.subgraphs.trip_gear import FACT_TIMEOUT_SECONDS, NODE_TIMEOUTS

    assert NODE_TIMEOUTS["clarify"] > FACT_TIMEOUT_SECONDS
    assert NODE_TIMEOUTS["derive"] > FACT_TIMEOUT_SECONDS


def test_plan_timeout_leaves_room_for_fallback():
    """plan 模型预算必须严格小于节点超时，否则硬杀会跳过 fallback_itinerary。"""
    from app.graphs.subgraphs.trip_gear import NODE_TIMEOUTS, PLAN_LLM_TIMEOUT

    assert NODE_TIMEOUTS["plan"] > PLAN_LLM_TIMEOUT


def test_plan_node_falls_back_when_planner_times_out(monkeypatch):
    """planner 超时时平稳降级到兜底行程，不抛出 NodeTimeoutError。"""
    import app.graphs.subgraphs.trip_gear as tg_graph

    monkeypatch.setattr(tg_graph, "PLAN_LLM_TIMEOUT", 0.05)

    async def slow_planner(facts, constraints):
        await asyncio.sleep(0.5)
        return None

    events = []
    graph = build_travel_graph()
    ctx = TurnContext(
        services=_Services(),
        trace_id="travel-plan-timeout",
        bound_writer=events.append,
        extra={"planner": slow_planner},
    )
    state = asyncio.run(graph.ainvoke(
        {
            "user_message": "去法国玩一周，一个人，明天出发，从上海出发，坐飞机，住酒店每晚500元",
            "thread_id": "travel-plan-timeout",
            "user_id": "u",
            "classification": {"intent": "travel", "route": "plan_and_execute", "sub_intent": "plan_trip"},
        },
        context=ctx,
    ))

    assert state["status"] == "ok"
    plan_events = [event for event in events if event.get("event") == "plan_result"]
    assert plan_events
    plan = plan_events[-1]["data"]
    assert plan["with_gear"] is False
    assert len(plan["itinerary"]["days"]) == 7


def test_service_plan_travel_only_skips_catalog_and_retries_on_timeout(monkeypatch):
    """纯旅行模式不注入商品目录；模型超时时直接降级而不重跑第二轮。"""
    from types import SimpleNamespace
    from app.trip_gear.models import TripFacts
    from app.trip_gear.service import TripGearService

    svc = TripGearService.__new__(TripGearService)
    svc.plan_prompt = SimpleNamespace(
        messages=[
            SimpleNamespace(prompt=SimpleNamespace(template="{catalog}")),
            SimpleNamespace(prompt=SimpleNamespace(template="{facts}")),
        ]
    )
    seen_prompts = []

    class _SlowLLM:
        async def ainvoke(self, messages):
            seen_prompts.append("\n".join(str(getattr(m, "content", "")) for m in messages))
            await asyncio.sleep(0.2)
            return SimpleNamespace(content="{}")

    svc.llm = _SlowLLM()
    monkeypatch.setattr(
        "app.trip_gear.service.catalog_digest",
        lambda: (_ for _ in ()).throw(AssertionError("travel-only 不应加载商品目录")),
    )

    facts = TripFacts(destination="法国", days=7, origin="上海", transport="flight")
    itinerary, suggestions = asyncio.run(
        svc._plan(facts, [], with_gear=False, timeout_seconds=0.05)
    )

    assert len(seen_prompts) == 1
    assert "不需要输出 gear 字段" in seen_prompts[0]
    assert len(itinerary.days) == 7
    assert suggestions == []
