"""装备协同子图：约束派生 → 逐日行程 → 装备推导 → 已有判定 → 缺口匹配 → 校验 → 修复。

纯 LangGraph 版本：``on_event`` 回调换成节点内 ``sink``，依赖从
``runtime.context.services.trip_gear_service`` 取，测试可用 ``context.extra`` 覆盖。
"""
from __future__ import annotations

import asyncio
import inspect
import os
from functools import partial
from datetime import date, timedelta
from typing import Any, Callable, Dict, List, Optional, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import interrupt

from app.graphs._util import resolve
from app.graphs.context import TurnContext
from app.nlu import lexicon
from app.nlu.transport import transport_label
from app.observability import log_exception
from app.streaming import EventType
from app.trip_gear.constraints import (
    _vague_city_request,
    apply_assisted,
    derive_constraints,
    drop_owned_duplicates,
    ensure_budget,
    ensure_destination,
    ensure_people,
    ensure_start_date,
    enrich_air_quality,
    enrich_exchange_rate,
    enrich_holidays,
    enrich_timezone,
    enrich_weather,
    merge_inferred,
    merge_province_cities,
)
from app.trip_gear.gear import derive_gear, merge_suggestions
from app.trip_gear.itinerary import apply_fixed_events, fallback_itinerary, total_cost
from app.trip_gear.models import (
    Constraint,
    GearItem,
    Issue,
    Itinerary,
    TripFacts,
)
from app.trip_gear.owned import (
    apply_owned,
    extract_from_memories,
    extract_owned,
    find_ambiguous_owned,
    merge_owned,
    owned_from_purchases,
)
from app.trip_gear.render import render
from app.trip_gear import select_by_model
from app.trip_gear.select import rank as rank_products
from app.trip_gear.repair import RepairAction, apply_action, repair_candidates
from app.trip_gear.shopping import GearShopper
from app.trip_gear.preferences import extract_preferences
from app.trip_gear import split as budget_split_util
from app.trip_gear.estimates import apply_estimates, intercity_estimate, lodging_estimate
from app.trip_gear.spend import upgrade_within_budget
from app.trip_gear.spec_match import parse_specs
from app.trip_gear.verdict import judge
from app.trip_gear.verify import verify

CONSTRAINT_INFER_TIMEOUT = 6.0
# 槽位补全只在地名/天数抽不到时触发，属于反问前的最后一次兜底，给 4.5s 上限。
SLOT_ASSIST_TIMEOUT = 4.5
# 模型挑款是锦上添花：超时就用打分结果，不能拖住整轮。
MODEL_SELECT_TIMEOUT = 9.0
# 行程生成必须严格小于节点超时（120s）：留足余量给估算、预算裁剪与 fallback_itinerary 兜底，
# 绝不能让模型阻塞到 LangGraph 硬杀节点抛出 NodeTimeoutError。
PLAN_LLM_TIMEOUT = 75.0
# 外部事实（天气/空气质量/汇率/假日）并发取，每条单独限时。
# provider 自己是 10s×3 重试，串起来最坏两分钟；并发 + 单条 8s 才有上限。
# 8s 是按冷启动实测定的：一次地理编码 + 一次预报约 4~5s，4s 会把多城市全掐断。
FACT_TIMEOUT_SECONDS = 8.0

# 节点超时必须有富余：clarify 在"追问补答"之后要重新跑一遍 _load_facts
# （天气/空气/汇率/假日/时区），单条事实就可能吃到 8s。给 5s 的结果是
# 只要链路慢一点，补答那一步就 NodeTimeoutError，整轮直接失败。
# 不变式（tests/test_travel_without_gear.py 钉住）：这里的值 > FACT_TIMEOUT_SECONDS。
NODE_TIMEOUTS = {
    "derive": 300,
    "clarify": 300,
    "budget_split": 100,
    "plan": 1200,
    "verify": 300,
    "repair": 300,
    "finalize": 300,
    "gear": 300,
    "owned": 300,
    "shop": 600,
    "verify_clarify": 100,
    "repair_confirm": 100,
}

STEP_LABELS = {
    "derive": (1, "约束派生"),
    "budget_split": (2, "预算分配"),
    "plan": (3, "逐日行程"),
    "gear": (4, "装备推导"),
    "owned": (5, "已有装备"),
    "shop": (6, "缺口匹配"),
    "verify": (7, "预算与时间校验"),
    "repair": (8, "按预算调整"),
    "finalize": (8, "整理结果"),
    # 追问补答不是第 2 条链路：它仍然属于"把约束补齐"，别掉进 _notify 的
    # 兜底值 (1, "装备规划")——那会让补答那一步显示成"1/7 · 装备规划"。
    "clarify": (1, "约束派生"),
}


class TripGearState(TypedDict, total=False):
    # 输入
    user_message: str
    user_id: str
    thread_id: str
    classification: Dict[str, Any]
    chat_history: List[Any]
    history_text: str
    max_repairs: int
    # travel 用同一张图，只是不走装备段（gear/owned/shop）。
    with_gear: bool
    # 当 commerce_trigger == "confirm" 时，记录用户是否已在开局追问卡里确认过要不要配穿搭/装备
    commerce_confirmed: bool

    # 中间结果
    facts: Dict[str, Any]
    constraints: List[Dict[str, Any]]
    itinerary: Dict[str, Any]
    gear: List[Dict[str, Any]]
    suggestions: List[Dict[str, Any]]
    owned: List[Dict[str, Any]]
    owned_ambiguous: List[str]
    products: Dict[str, Dict[str, Any]]
    issues: List[Dict[str, Any]]
    revision: int
    # 修复候选：verify 节点算好，repair 每轮消费一条
    repair_options: List[Dict[str, Any]]
    # 必须用户点头才能执行的修复（如露营改住民宿）：verify 摆出来，repair_confirm 问
    confirm_options: List[Dict[str, Any]]
    confirm_rounds: int
    # 校验结论：走哪条路（feasible / repairable / needs_input / infeasible）
    verdict: Dict[str, Any]
    tau: float
    # 校验后追问的轮数：问得出价值才问，且最多两轮
    clarify_rounds: int
    # 补槽位追问：答不全就继续问，直到补齐或用户不再作答
    ask_rounds: int
    ask_continue: bool
    # 从长期记忆里抽出的选品偏好（品牌、住宿倾向），只做软提示
    preferences: Dict[str, Any]
    # 预算利用：把该花的钱花掉，记下升级了哪几处
    spend: Dict[str, Any]
    # 预算分配：行程额度 / 装备额度，以及用户选的是哪一档
    budget_split: Dict[str, Any]
    # split / travel / gear_only：滑条两端会直接退化成一个纯形态
    split_mode: str

    # 探索模式记录（候选目的地与已排除城市，支持“换一批”）
    explore_options: List[Dict[str, Any]]
    excluded_cities: List[str]
    # 输出
    response: str
    status: str


def _service(runtime: Runtime[TurnContext]):
    return getattr(runtime.context.services, "trip_gear_service", None)


def _dep(runtime: Runtime[TurnContext], name: str, fallback: Optional[Callable[..., Any]] = None):
    """依赖优先级：context.extra 覆盖 > 服务方法 > 缺省。"""
    override = runtime.context.extra.get(name)
    if override is not None:
        return override
    service = _service(runtime)
    if service is None:
        return None
    return getattr(service, fallback or name, None)


def _itinerary_of(state: TripGearState, facts: TripFacts) -> Itinerary:
    """取行程；"只买装备"时用占位行程（不计费），只给装备推导提供上下文。"""
    raw = state.get("itinerary")
    if raw:
        return Itinerary.model_validate(raw)
    draft = fallback_itinerary(facts)
    for day in draft.days:
        for item in day.items:
            item.cost = 0
        day.lodging_cost = 0
    return draft


def _gear_items(state: TripGearState) -> List[GearItem]:
    """读装备列表；``with_gear=False``（travel）没有 gear 节点，键不存在是正常的。"""
    return [GearItem.model_validate(item) for item in (state.get("gear") or [])]


async def _emit_trace_card(
    runtime: Runtime[TurnContext],
    tool: str,
    payload: Dict[str, Any],
    *,
    step: str,
) -> None:
    """发射一张独立、永不覆盖且入库持久化的过程留痕卡片。"""
    try:
        from app.streaming import EventType
        await runtime.context.sink_for(runtime).emit(
            EventType.TOOL_CALL,
            {"tool": tool, "status": "completed", **payload},
            step=step,
        )
    except Exception:
        pass


async def _emit_external_facts_card(
    runtime: Runtime[TurnContext],
    facts: TripFacts,
    facts_bag: Dict[str, Any],
    *,
    step: str,
) -> None:
    """将并发拉取的外部实时事实（天气/AQI/汇率/假日/时差）留痕到过程区。"""
    rows: List[str] = []
    weather_summary = str(facts.weather_summary or "").strip()
    if weather_summary:
        rows.append(f"天气：{weather_summary.splitlines()[0][:100]}")
    else:
        rows.append("天气：未获取到可验证预报")
    if facts.aqi_max is not None:
        rows.append(f"空气质量：AQI 最高 {facts.aqi_max:.0f}")
    rate, currency = facts_bag.get("exchange_rate") or (None, None)
    if rate and currency:
        rate_val = rate.get("rate") if isinstance(rate, dict) else rate
        cur_code = currency[0] if isinstance(currency, (tuple, list)) and len(currency) >= 1 else str(currency)
        cur_name = currency[1] if isinstance(currency, (tuple, list)) and len(currency) >= 2 else ""
        if isinstance(rate_val, (int, float)):
            cur_label = f"{cur_code}（{cur_name}）" if cur_name else cur_code
            rows.append(f"汇率：1 CNY ≈ {float(rate_val):.2f} {cur_label}")
    holidays = facts_bag.get("holidays") or []
    if holidays:
        h_names = "、".join(str(h.get("localName") or h.get("name") or "") for h in holidays[:3] if isinstance(h, dict))
        if h_names:
            rows.append(f"法定假日：{h_names}")
    tz = facts_bag.get("timezone")
    if isinstance(tz, dict) and tz.get("diff_hours") not in (None, 0):
        diff = tz["diff_hours"]
        rows.append(f"时差：相对北京时间 {'+' if diff > 0 else ''}{diff} 小时")
    await _emit_trace_card(
        runtime,
        "external_facts",
        {
            "output": f"并发拉取 {facts.destination or '目的地'} 外部实时事实（命中 {len(rows)} 项）",
            "rows": rows,
        },
        step=step,
    )


async def _load_weather(
    runtime: Runtime[TurnContext],
    destination: str,
    start_date: Optional[str],
    days: Optional[int],
    cities: Optional[List[str]] = None,
) -> Optional[Dict[str, Any]]:
    """逐日天气优先：行程有几天就查几天，只有单日接口时退回一天。

    拿第 1 天代表整趟是最省事的错法：第 2 天降温、第 3 天下雨，装备和安排
    都得跟着变，而约束清单里只看得到一个数字，用户没法发现被漏掉了。
    """
    place = str(destination or "").strip()
    if not place:
        return None
    start = str(start_date or "") or date.today().isoformat()
    forecast = _dep(runtime, "weather_forecast", "_weather_forecast")

    # 多城市：按"城市→天"的分法逐天取天气，避免拿一个城市的天气代表整趟
    city_list = [str(city) for city in (cities or []) if city]
    if len(city_list) >= 2 and forecast is not None:
        from app.trip_gear.itinerary import assign_cities

        span = int(days or 1)
        assignment = assign_cities(span, city_list)

        async def _one(city: str):
            """同步依赖走线程，异步依赖直接 await；都要能被单条超时掐断。"""
            try:
                if inspect.iscoroutinefunction(forecast):
                    return await asyncio.wait_for(
                        forecast(city, start, span), FACT_TIMEOUT_SECONDS
                    )
                return await asyncio.wait_for(
                    asyncio.to_thread(forecast, city, start, span),
                    FACT_TIMEOUT_SECONDS,
                )
            except Exception:
                return None

        payloads = await asyncio.gather(*[_one(city) for city in city_list])
        rows: List[Dict[str, Any]] = []
        for index in range(1, span + 1):
            city = assignment.get(index) or city_list[0]
            payload = payloads[city_list.index(city)] if payloads else None
            target = (date.fromisoformat(start) + timedelta(days=index - 1)).isoformat()
            row = next(
                (
                    item
                    for item in ((payload or {}).get("days") or [])
                    if str(item.get("date") or "") == target
                ),
                None,
            )
            if row:
                rows.append({**row, "city": city})
        return {"days": rows} if rows else None

    if forecast is not None:
        try:
            result = await resolve(forecast(place, start, int(days or 1)))
            if result:
                return result
        except Exception:
            pass
    lookup = _dep(runtime, "weather_lookup", "_weather")
    if lookup is None:
        return None
    try:
        return await resolve(lookup(place, start))
    except Exception:
        return None


def _trip_dates(start_date: Optional[str], days: Optional[int]) -> List[str]:
    """行程覆盖的日期列表；没给出发日期就按今天起算，和天气口径一致。"""
    try:
        start = date.fromisoformat(str(start_date or "")[:10]) if start_date else date.today()
    except ValueError:
        start = date.today()
    span = max(1, int(days or 1))
    return [(start + timedelta(days=offset)).isoformat() for offset in range(span)]


async def _load_air_quality(
    runtime: Runtime[TurnContext],
    destination: str,
    start_date: Optional[str],
    days: Optional[int],
) -> Optional[Dict[str, Any]]:
    """逐日空气质量；它是补充证据，取不到就不写（天气已经负责降级说明）。"""
    place = str(destination or "").strip()
    if not place:
        return None
    if int(days or 1) > 5:
        return None  # 空气质量接口只给 5 天，超出不查也不猜
    lookup = _dep(runtime, "air_quality", "_air_quality")
    if lookup is None:
        return None
    start = str(start_date or "") or date.today().isoformat()
    try:
        return await resolve(lookup(place, start, int(days or 1)))
    except Exception:
        return None


async def _load_exchange_rate(
    runtime: Runtime[TurnContext],
    destination: str,
) -> tuple[Optional[Dict[str, Any]], Optional[tuple]]:
    """境外目的地才查汇率；表外目的地不猜货币。"""
    from app.tools.travel_facts import currency_for

    currency = currency_for(destination)
    if not currency:
        return None, None
    lookup = _dep(runtime, "exchange_rate", "_exchange_rate")
    if lookup is None:
        return None, currency
    try:
        return await resolve(lookup("CNY", currency[0])), currency
    except Exception:
        return None, currency


async def _load_time_offset(
    runtime: Runtime[TurnContext],
    destination: str,
    start_date: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """时差是纯本地计算（zoneinfo），不联网；境外才写进约束。"""
    if not destination:
        return None
    from app.tools.time_offset import time_difference

    override = _dep(runtime, "time_offset", "_time_offset")
    if override is not None:
        try:
            return await resolve(override(destination))
        except Exception:
            return None
    target = None
    if start_date:
        try:
            target = date.fromisoformat(str(start_date))
        except ValueError:
            target = None
    try:
        return await asyncio.to_thread(time_difference, destination, target)
    except Exception:
        return None


async def _load_holidays(
    runtime: Runtime[TurnContext],
    destination: str,
    start_date: Optional[str],
    days: Optional[int],
) -> Optional[list]:
    """只查国内法定假日（CN），且必须出发日期明确。

    没说日期时按"今天"推出来的假日提示是误报：用户下周才走，今天是不是假期
    跟他这趟没关系。所以这里宁可不出这条，也不拿默认值凑。
    """
    if not start_date:
        return None
    from app.tools.travel_facts import currency_for

    if currency_for(destination):
        return None  # 境外不查：接口只有国家维度，货币表外也不猜
    lookup = _dep(runtime, "holidays", "_holidays")
    if lookup is None:
        return None
    dates = _trip_dates(start_date, days)
    years = sorted({str(item)[:4] for item in dates if item})
    hits: List[Dict[str, Any]] = []
    for year in years:
        try:
            payload = await resolve(lookup("CN", int(year)))
        except Exception:
            continue
        for item in (payload or {}).get("holidays") or []:
            if str(item.get("date") or "") in dates:
                hits.append(item)
    return hits


async def _guard_fact(coro):
    """单条事实限时；超时或异常都算"没拿到"，不影响其他事实。"""
    try:
        return await asyncio.wait_for(coro, timeout=FACT_TIMEOUT_SECONDS)
    except Exception:
        return None


async def _load_facts(
    runtime: Runtime[TurnContext],
    facts: TripFacts,
) -> Dict[str, Any]:
    """四个外部事实并发取，谁慢谁超时，彼此不拖累。

    串行是之前的写法：天气 + 空气质量 + 汇率 + 假日一次出行就吃掉七八秒，
    provider 重试时更久。这里并发 + 单条 4s，整轮才有上限。
    """
    jobs = {
        "weather": _load_weather(
            runtime, facts.destination, facts.start_date, facts.days, facts.cities
        ),
        "air_quality": _load_air_quality(
            runtime, facts.destination, facts.start_date, facts.days
        ),
        "exchange_rate": _load_exchange_rate(runtime, facts.destination),
        "holidays": _load_holidays(
            runtime, facts.destination, facts.start_date, facts.days
        ),
        "timezone": _load_time_offset(
            runtime, facts.destination, facts.start_date
        ),
    }
    values = await asyncio.gather(*[_guard_fact(job) for job in jobs.values()])
    return dict(zip(jobs, values))


# travel（with_gear=False）跳过 gear/owned/shop 三步：编号和总数都跟着变，
# 否则界面会显示"1/7、2/7、6/7、7/7"——中间三个编号凭空消失。
TRAVEL_STEP_LABELS = {
    "derive": (1, "约束派生"),
    "clarify": (1, "约束派生"),
    "plan": (2, "逐日行程"),
    "verify": (3, "预算与时间校验"),
    "repair": (3, "按预算调整"),
    "finalize": (4, "整理结果"),
}


async def _notify(
    state: TripGearState,
    runtime: Runtime[TurnContext],
    node: str,
    message: str,
) -> None:
    with_gear = bool(state.get("with_gear", True))
    sink = runtime.context.sink_for(runtime)
    labels = STEP_LABELS if with_gear else TRAVEL_STEP_LABELS
    fallback = (1, "装备规划") if with_gear else (1, "约束派生")
    step, name = labels.get(node, fallback)
    try:
        await sink.emit(EventType.STEP, {
            "step": step,
            "total": 8 if with_gear else 4,
            "name": name,
            "description": message,
            "status": "completed",
        }, step=node)
    except Exception:
        pass


def _day_cities(itinerary: Itinerary) -> List[str]:
    """行程覆盖的城市（按出现顺序去重）：只用于"这一步做完了什么"的播报。"""
    seen: List[str] = []
    for day in itinerary.days:
        city = str(day.city or "").strip()
        if city and city not in seen:
            seen.append(city)
    return seen


async def _progress(
    state: TripGearState,
    runtime: Runtime[TurnContext],
    node: str,
    message: str,
    *,
    status: str = "active",
) -> None:
    """阶段开始：把卡片点亮，同时报"这一秒在干什么"。

    ``_notify`` 只在阶段**结束**时发一条 completed，而排行程、挑款、校验
    这些阶段本身要跑几秒到几十秒：过程区在这段时间里只有一句通用兜底
    （"正在生成并校验回答"），用户看不到究竟在查天气还是在挑商品。
    这里在阶段开始时先发一条 active + 一条思考，界面就有具体动作可读。
    """
    with_gear = bool(state.get("with_gear", True))
    labels = STEP_LABELS if with_gear else TRAVEL_STEP_LABELS
    entry = labels.get(node)
    if entry is None:
        # 这条链路里没有这个阶段（travel 不做 gear/owned/shop/budget_split）。
        # 以前会退回 (1, "约束派生")，于是 travel 的一轮里冒出好几条"01 约束派生"，
        # 而且最后一条停在 active——收尾后看着像卡在第一步。
        return
    step, name = entry
    sink = runtime.context.sink_for(runtime)
    try:
        await sink.emit(EventType.STEP, {
            "step": step,
            "total": 8 if with_gear else 4,
            "name": name,
            "description": message,
            "status": status,
        }, step=node)
        # "等你确认"不是"正在干活"：那一行不再冒充进行中的动作。
        if status == "active":
            await sink.emit_thinking(message, step=node)
    except Exception:
        pass


async def derive(state: TripGearState, runtime: Runtime[TurnContext]) -> Dict[str, Any]:
    # 1) 局部 Diff 修订快通道：会话里已有行程且用户发出了局部修改指令时，只改目标天、锁定其余天与已选商品
    if state.get("itinerary") and state.get("facts"):
        from app.travel_planner.editor import apply_local_edit, parse_edit_instruction

        edit_inst = parse_edit_instruction(state["user_message"])
        if edit_inst.kind != "none":
            prior_itin = Itinerary.model_validate(state["itinerary"])
            edited_itin, diff = apply_local_edit(prior_itin, edit_inst)
            if diff.applied:
                await _emit_trace_card(
                    runtime,
                    "local_edit",
                    {
                        "output": diff.summary,
                        "modified_days": diff.modified_days,
                        "locked_days": diff.locked_days,
                        "rows": [
                            f"修订天数：第 {', '.join(map(str, diff.modified_days))} 天",
                            f"锁定天数：第 {', '.join(map(str, diff.locked_days))} 天（保持不变）" if diff.locked_days else "全部天数已更新",
                            f"费用变化：¥{diff.cost_before:,.0f} → ¥{diff.cost_after:,.0f}",
                        ],
                    },
                    step="derive",
                )
                await _notify(state, runtime, "derive", diff.summary)
                return {
                    "itinerary": edited_itin.model_dump(),
                    "status": "edited",
                }

    await _progress(state, runtime, "derive", "正在从这句话里抽目的地、天数、人数、日期、预算")
    facts, constraints = derive_constraints(state["user_message"])
    history_text = str(state.get("history_text") or "")
    # 上下文一直沿用：本句没提到的槽位，从上文的用户消息里补齐。
    # 以前只在"缺目的地或天数"时才继承，于是补一句"我有一个 pocket3"会把
    # 人数、日期、预算、串联城市全丢掉，重新问一遍。
    if history_text:
        prior, _ = derive_constraints(history_text)
        inherited: List[str] = []
        if not facts.origin and prior.origin:
            facts.origin = prior.origin
            inherited.append(f"出发地：{prior.origin}")
        if not facts.destination and prior.destination:
            facts.destination = prior.destination
            inherited.append(f"目的地：{prior.destination}")
        if not facts.days and prior.days:
            facts.days = prior.days
            inherited.append(f"停留天数：{prior.days} 天")
        # 多城市也要继承：用户上一句点过名的城市（"包括汕头"）不能在这一轮丢掉
        if not facts.cities and prior.cities:
            facts.cities = list(prior.cities)
            inherited.append(f"串联城市：{' → '.join(facts.cities)}")
        if facts.people is None and prior.people:
            facts.people = prior.people
            inherited.append(f"人数：{prior.people} 人")
        if facts.budget is None and prior.budget is not None:
            facts.budget = prior.budget
            facts.budget_scope = prior.budget_scope
            inherited.append(f"预算：{prior.budget:g} 元")
            inherited.append(
                "预算口径：含装备" if prior.budget_scope == "all_in" else "预算口径：不含装备"
            )
        if facts.gear_budget is None and prior.gear_budget is not None:
            facts.gear_budget = prior.gear_budget
            inherited.append(f"装备预算：{prior.gear_budget:g} 元")
        if not facts.lodging and prior.lodging:
            facts.lodging = prior.lodging
            inherited.append("住宿：露营" if prior.lodging == "camp" else "住宿：酒店/民宿")
        if not facts.transport and prior.transport:
            facts.transport = prior.transport
            inherited.append(f"交通：{transport_label(prior.transport)}")
        if not facts.with_kids and prior.with_kids:
            facts.with_kids = True
            inherited.append("同行：有儿童")
        # 点名购买是自由文本，不在槽位里；追问一轮后 user_message 只剩
        # "预算分配：90"，不从上一轮补回来，gear 就永远看不到"一套衣服"。
        if not facts.purchase_items and prior.purchase_items:
            facts.purchase_items = list(prior.purchase_items)
            if not any(item.key == "purchase" for item in constraints):
                inherited.append("点名购买：" + "；".join(facts.purchase_items))
        date_source = ""
        if not facts.start_date and prior.start_date:
            facts.start_date = prior.start_date
            date_source = "上文"
        for text in reversed(inherited):
            constraints.insert(0, Constraint(text=text, source="上文"))
        # 日期可能从上文补上：清单里那条"未指定（按今天计）"要换成真实日期。
        constraints = ensure_start_date(facts, constraints, source=date_source)

    # 规则没抽到目的地/天数时，先给可选的小模型兜底一次再决定要不要反问
    missing_fields = [name for name in ("destination", "days") if not getattr(facts, name)]
    if missing_fields:
        assist = _dep(runtime, "slot_assist", "_assist_slots")
        if assist:
            try:
                assisted = await asyncio.wait_for(
                    resolve(assist(state["user_message"], missing_fields)),
                    timeout=SLOT_ASSIST_TIMEOUT,
                )
                if assisted:
                    facts, constraints = apply_assisted(facts, constraints, assisted)
            except Exception:
                assisted = None

    # "去广东玩，很多城市，包括汕头"：这是授权我们挑，不是缺信息。
    # 多轮里这句在上一轮说过，只在 clarify 里判会把补装备的那一轮重新问一遍城市。
    vague = _vague_city_request(state["user_message"]) or (
        history_text and _vague_city_request(history_text)
    )
    if (
        vague
        and facts.destination in lexicon.PROVINCES
        and len(facts.cities) < 2
    ):
        facts.cities = merge_province_cities(facts.destination, facts.cities, facts.days)
        if facts.cities:
            constraints.append(Constraint(
                text=f"串联城市：{' → '.join(facts.cities)}",
                source="规则推导（点名城市 + 省份常用城市）",
                key="cities",
            ))

    # 省份不是城市：广东、浙江这类没有天气和路线可言，排出来只会是"广东某地"。
    if facts.destination in lexicon.PROVINCES and len(facts.cities) < 2:
        await _notify(state, runtime, "derive", "目的地是省份，需要具体城市")
        return {
            "facts": facts.model_dump(),
            "constraints": [item.model_dump() for item in constraints],
            "status": "needs_info",
            "response": (
                f"「{facts.destination}」是省份，不是城市：天气、路线和住宿都要按城市查。"
                "告诉我具体去哪些城市（比如「广州、深圳、珠海」），我按这几个城市排。"
            ),
        }

    # 2) 探索模式：未指定目的地且带有探索/推荐意图或偏好约束时，不弹死板填空卡，直接给 3 个带实时天气的候选城市
    from app.travel_planner.explorer import explore_destinations, is_explore_request

    if is_explore_request(state["user_message"], facts):
        service = _service(runtime)
        llm = getattr(service, "llm", None) if service is not None else None
        if llm is not None:
            await _progress(state, runtime, "derive", "未指定目的地：正在结合实时天气与预算为你筛选 3 个候选城市")
            exp_res = await explore_destinations(
                state["user_message"],
                facts,
                llm=llm,
                excluded_cities=state.get("excluded_cities") or [],
            )
            if exp_res.options:
                await _emit_trace_card(
                    runtime,
                    "explore_destinations",
                    {
                        "output": f"探索模式推荐 {len(exp_res.options)} 个候选城市（0-Key 实时天气已核验）",
                        "options": [opt.model_dump() for opt in exp_res.options],
                        "rows": [
                            f"{opt.city}（{opt.highlight}）· {opt.weather_summary or '天气参考'} · 预估 ¥{opt.estimated_total:,.0f}"
                            for opt in exp_res.options
                        ],
                    },
                    step="derive",
                )
                await _notify(state, runtime, "derive", f"已推荐 {len(exp_res.options)} 个候选目的地")
                return {
                    "facts": facts.model_dump(),
                    "constraints": [item.model_dump() for item in constraints],
                    "explore_options": [opt.model_dump() for opt in exp_res.options],
                    "excluded_cities": exp_res.excluded_cities,
                    "status": "explored",
                    "response": exp_res.summary,
                }

    missing = _blocking_gaps_for(facts, state)
    if missing:
        await _notify(state, runtime, "derive", "缺少核心信息，先澄清")
        goal_text = "行程方案" if (not state.get("with_gear", True) or _needs_commerce_confirm(state)) else "行程和装备清单"
        return {
            "facts": facts.model_dump(),
            "constraints": [item.model_dump() for item in constraints],
            "status": "needs_info",
            "response": f"为了生成{goal_text}，请先补充：{'、'.join(missing)}。",
        }

    await _progress(state, runtime, "derive", "正在查天气、空气质量、汇率、节假日与时差")
    facts_bag = await _load_facts(runtime, facts)
    constraints = enrich_weather(facts, constraints, facts_bag.get("weather"))
    constraints = enrich_air_quality(facts, constraints, facts_bag.get("air_quality"))
    rate, currency = facts_bag.get("exchange_rate") or (None, None)
    constraints = enrich_exchange_rate(facts, constraints, rate, currency)
    constraints = enrich_holidays(facts, constraints, facts_bag.get("holidays"))
    constraints = enrich_timezone(facts, constraints, facts_bag.get("timezone"))
    await _emit_external_facts_card(runtime, facts, facts_bag, step="derive")

    # 规则优先、模型补充：只补规则漏掉的语义约束（带老人、不吃海鲜、要宽松行程等）。
    infer = _dep(runtime, "constraint_infer", "_infer_constraints")
    if infer and runtime.context.extra.get("model_constraints", True):
        await _progress(state, runtime, "derive", "🧠 正在补充语义约束（带老人、饮食偏好、行程松紧）")
        try:
            # 约束推断是"锦上添花"，必须限时：模型慢或不可用不能拖住整轮。
            inferred = await asyncio.wait_for(
                resolve(infer(state["user_message"], facts, constraints)),
                timeout=CONSTRAINT_INFER_TIMEOUT,
            )
            if inferred:
                constraints = merge_inferred(constraints, inferred)
        except Exception:
            inferred = None

    await _notify(state, runtime, "derive", f"已派生 {len(constraints)} 条约束")
    return {
        "facts": facts.model_dump(),
        "constraints": [item.model_dump() for item in constraints],
        "status": "derived",
    }


def _enforce_trip_budget_cap(itinerary: Itinerary, facts: TripFacts) -> Itinerary:
    """估算补齐后若行程仍超上限，先裁非必要收费地面项目，再将剩余收费地面项降为免费游览。

    保证只要刚性底盘（大交通 + 住宿 + 已订票活动）没超预算，地面行程绝不撑爆预算。
    """
    cap_raw = facts.trip_cap if facts.trip_cap is not None else facts.budget
    if cap_raw is None:
        return itinerary
    cap = float(cap_raw)
    if total_cost(itinerary) <= cap + 1e-6:
        return itinerary

    from app.trip_gear.repair import _booked_activities, _is_transport_item

    booked = _booked_activities(facts)
    while total_cost(itinerary) > cap + 1e-6:
        reducible = [
            (day, item)
            for day in itinerary.days
            if len(day.items) > 1
            for item in day.items
            if float(item.cost or 0) > 0
            and not _is_transport_item(item)
            and not any(title in str(item.activity or "") for title in booked)
        ]
        if not reducible:
            break
        day, item = max(reducible, key=lambda pair: float(pair[1].cost or 0))
        day.items.remove(item)

    # 若裁完多条后仍超预算（例如某天只剩 1 项收费活动），将其降为免费安排而不是留着超支。
    while total_cost(itinerary) > cap + 1e-6:
        remaining = [
            item
            for day in itinerary.days
            for item in day.items
            if float(item.cost or 0) > 0
            and not _is_transport_item(item)
            and not any(title in str(item.activity or "") for title in booked)
        ]
        if not remaining:
            break
        victim = max(remaining, key=lambda item: float(item.cost or 0))
        victim.cost = 0.0
    return itinerary


def _enforce_day_time_cap(itinerary: Itinerary, facts: TripFacts) -> Itinerary:
    """单日总时长超过 DAY_WINDOW_MIN（如返程长途航班 + 过多活动）时，裁掉可调整的地面活动。"""
    from app.trip_gear.itinerary import DAY_WINDOW_MIN
    from app.trip_gear.repair import _booked_activities, _is_transport_item

    booked = _booked_activities(facts)
    meal_hints = ("早餐", "早茶", "午餐", "晚餐", "夜宵")
    for day in itinerary.days:
        while sum(max(0, int(item.duration_min or 0)) for item in day.items) > DAY_WINDOW_MIN:
            reducible = [
                item for item in day.items
                if not _is_transport_item(item)
                and not any(title in str(item.activity or "") for title in booked)
            ]
            if not reducible:
                break
            non_meals = [
                item for item in reducible
                if not any(hint in str(item.activity or "") for hint in meal_hints)
            ]
            pool = non_meals or reducible
            victim = max(pool, key=lambda item: int(item.duration_min or 0))
            day.items.remove(victim)
    return itinerary


def _invoke_planner(
    planner: Callable[..., Any],
    facts: TripFacts,
    constraints: List[Constraint],
    *,
    with_gear: bool,
) -> Any:
    """按签名向 planner 透传可选参数，兼容只接收 (facts, constraints) 的测试替身。"""
    kwargs: Dict[str, Any] = {}
    try:
        params = inspect.signature(planner).parameters
    except (TypeError, ValueError):
        params = {}
    if "with_gear" in params:
        kwargs["with_gear"] = with_gear
    if "timeout_seconds" in params:
        kwargs["timeout_seconds"] = PLAN_LLM_TIMEOUT
    return planner(facts, constraints, **kwargs)


async def plan(state: TripGearState, runtime: Runtime[TurnContext]) -> Dict[str, Any]:
    facts = TripFacts.model_validate(state["facts"])
    constraints = [Constraint.model_validate(item) for item in state["constraints"]]
    cities = "、".join(facts.cities) if facts.cities else (facts.destination or "目的地")
    await _progress(
        state, runtime, "plan",
        f"🧠 正在生成 {facts.days or '·'} 天逐日行程（{cities}）",
    )
    planner = _dep(runtime, "planner", "_plan")
    itinerary: Optional[Itinerary] = None
    model_itinerary = False
    suggestions: List[GearItem] = []
    with_gear = bool(state.get("with_gear", True))
    if planner:
        try:
            result = await asyncio.wait_for(
                resolve(_invoke_planner(planner, facts, constraints, with_gear=with_gear)),
                timeout=PLAN_LLM_TIMEOUT,
            )
            if isinstance(result, tuple) and len(result) == 2:
                itinerary, raw_suggestions = result
                suggestions = [
                    item if isinstance(item, GearItem) else GearItem.model_validate(item)
                    for item in (raw_suggestions or [])
                ]
            else:
                itinerary = result
        except asyncio.TimeoutError as exc:
            log_exception("trip_gear.plan.timeout", exc, {"timeout": PLAN_LLM_TIMEOUT})
            itinerary = None
        except Exception as exc:
            log_exception("trip_gear.plan.error", exc)
            itinerary = None
    if not isinstance(itinerary, Itinerary):
        itinerary = fallback_itinerary(facts)
    else:
        model_itinerary = True
        # 模型生成的行程也要把已订活动钉进去，否则"买好票的音乐会"会被排丢
        itinerary = apply_fixed_events(itinerary, facts)
    if not itinerary.destination:
        itinerary.destination = facts.destination
    # 多城市：模型没写 city 的按"顺序均分"补齐，渲染和天气都依赖这个字段
    if len(facts.cities) >= 2:
        from app.trip_gear.itinerary import assign_cities

        assignment = assign_cities(len(itinerary.days), facts.cities)
        for day in itinerary.days:
            if not day.city:
                day.city = assignment.get(day.day, "")
    # 住宿与城际交通按披露的单价补进行程：不补的话，5000 元的预算只算了
    # 地面花费，"剩余 1176"是假的。清单/面板会带"估算"字样。
    await _progress(state, runtime, "plan", "正在估算住宿与城际交通，并摊进总预算")
    # 模型排的行程里，票价和住宿它自己估：只补空的、不叠加重复的
    itinerary = apply_estimates(itinerary, facts, trust_items=model_itinerary)
    cost_before_cap = total_cost(itinerary)
    items_before_cap = sum(len(d.items) for d in itinerary.days)
    itinerary = _enforce_trip_budget_cap(itinerary, facts)
    itinerary = _enforce_day_time_cap(itinerary, facts)
    cost_after_cap = total_cost(itinerary)
    items_after_cap = sum(len(d.items) for d in itinerary.days)
    lodging_total = sum(float(day.lodging_cost or 0) for day in itinerary.days)
    intercity_total = float(itinerary.intercity_cost or 0)
    ground_total = max(0.0, cost_after_cap - lodging_total - intercity_total)
    where = "、".join(_day_cities(itinerary)) or facts.destination
    await _emit_trace_card(
        runtime,
        "plan_budget_control",
        {
            "output": (
                f"{len(itinerary.days)} 天行程（{where}）· 总额 ¥{cost_after_cap:,.0f}"
                + (f" / 行程额度 ¥{float(facts.trip_cap):,.0f}" if facts.trip_cap else "")
            ),
            "lodging": round(lodging_total, 1),
            "intercity": round(intercity_total, 1),
            "ground": round(ground_total, 1),
            "trimmed": items_after_cap < items_before_cap or cost_after_cap < cost_before_cap - 1e-6,
            "trimmed_count": max(0, items_before_cap - items_after_cap),
            "trimmed_saved": round(max(0.0, cost_before_cap - cost_after_cap), 1),
        },
        step="plan",
    )
    plan_message = f"已生成 {len(itinerary.days)} 天行程（{where}）"
    if lodging_total or intercity_total:
        parts = []
        if lodging_total:
            parts.append(f"住宿 ¥{lodging_total:,.0f}")
        if intercity_total:
            parts.append(f"城际 ¥{intercity_total:,.0f}")
        plan_message += f" · {' + '.join(parts)}（估算）"
    if bool(state.get("with_gear", True)):
        plan_message += f" · {len(suggestions)} 条装备建议"
    await _notify(state, runtime, "plan", plan_message)
    return {
        "itinerary": itinerary.model_dump(),
        "suggestions": [item.model_dump() for item in suggestions],
        "status": "planned",
    }


async def gear(state: TripGearState, runtime: Runtime[TurnContext]) -> Dict[str, Any]:
    await _progress(state, runtime, "gear", "正在按行程推导需要带哪些装备")
    facts = TripFacts.model_validate(state["facts"])
    itinerary = _itinerary_of(state, facts)
    derived = derive_gear(facts, itinerary, extra_text=state["user_message"])
    suggestions = [GearItem.model_validate(item) for item in state.get("suggestions", [])]
    derived = merge_suggestions(derived, suggestions)
    # 用户点名了"一套衣服"后，模型再补"连衣裙/半裙/上衣"就是同一件事说两遍。
    # 保留用户点名的那条（检索时已经给女装候选），其余同类建议丢掉。
    if any(item.user_requested for item in derived):
        clothing = {"女装", "连衣裙", "裙子", "半裙", "上衣", "一套衣服", "穿搭"}
        derived = [
            item for item in derived
            if item.user_requested or item.name not in clothing
        ]
    await _notify(state, runtime, "gear", f"已推导 {len(derived)} 项装备")
    return {"gear": [item.model_dump() for item in derived], "status": "gear_ready"}


async def owned(state: TripGearState, runtime: Runtime[TurnContext]) -> Dict[str, Any]:
    await _progress(state, runtime, "owned", "正在核对哪些装备你已经有了")
    memories: List[Any] = []
    memory_loader = _dep(runtime, "memory_loader", "_memories")
    if memory_loader:
        try:
            memories = await resolve(
                memory_loader(state.get("user_id", ""), state["user_message"])
            ) or []
        except Exception:
            memories = []
    # 历史订单也是"已有"的证据：用户上个月买过帐篷，这次就不该再列一遍。
    # 查询层已经排除取消/退款单，这里只做名称映射。
    purchases: List[Dict[str, Any]] = []
    purchase_loader = _dep(runtime, "purchase_history", "_purchases")
    if purchase_loader is not None:
        try:
            purchases = list(await resolve(purchase_loader(state.get("user_id", ""))) or [])
        except Exception:
            purchases = []

    owned_items = merge_owned(
        extract_owned(state["user_message"]),
        extract_owned(str(state.get("history_text") or ""), source="上文"),
        extract_from_memories(memories),
        owned_from_purchases(purchases),
    )
    items = _gear_items(state)
    apply_owned(items, owned_items)
    preferences = extract_preferences(memories)

    # 已经有"已有"条目了，再把"记得带用户已有的 X"当约束摆出来就是重复
    constraints = [
        Constraint.model_validate(item) for item in state.get("constraints", [])
    ]
    constraints = drop_owned_duplicates(constraints, [item.name for item in owned_items])

    # "我有装备"这类模糊说法既不能算已有（会漏买），也不能当没说（会重复买），
    # 单独收集起来，在结果里给用户一个确认入口。
    ambiguous: List[str] = []
    for text in (state["user_message"], str(state.get("history_text") or "")):
        for phrase in find_ambiguous_owned(text):
            if phrase not in ambiguous:
                ambiguous.append(phrase)

    await _emit_trace_card(
        runtime,
        "owned_audit",
        {
            "output": (
                f"三源核对完成：对话原话 + 长期记忆（{len(memories)} 条）+ 历史订单（{len(purchases)} 条）"
                f" → 命中 {len(owned_items)} 项已有物品"
            ),
            "items": [f"{o.name}（来源：{o.source}）" for o in owned_items[:8]],
            "ambiguous": list(ambiguous[:4]),
        },
        step="owned",
    )
    await _notify(
        state, runtime, "owned",
        f"核对到 {len(owned_items)} 项已有物品"
        + (f"，{len(ambiguous)} 处待确认" if ambiguous else ""),
    )
    return {
        "gear": [item.model_dump() for item in items],
        "constraints": [item.model_dump() for item in constraints],
        "owned": [item.model_dump() for item in owned_items],
        "owned_ambiguous": ambiguous,
        "preferences": preferences.as_dict(),
        "status": "owned_resolved",
    }


def _remaining_budget(facts: TripFacts, itinerary: Itinerary) -> Optional[float]:
    """装备还能花多少。

    优先级：用户明说"不含装备"→ 装备单价预算；追问里选了分配 → 那个装备额度；
    其余才退回"总预算 − 行程实际花费"。最后这条是旧口径，它把行程省下的钱
    全变成装备预算，用户没有选择权，所以只作为兜底。
    """
    if facts.budget is None:
        return None
    if facts.budget_scope == "trip_only":
        return facts.gear_budget
    if facts.gear_cap is not None:
        # all_in 口径下，只要行程还没把总预算花穿，装备可用上限就不能超过“总预算 - 行程已花”，
        # 否则行程 + 装备必超总预算；若行程本身已超总预算（如机票+住宿已超），仍按 gear_cap
        # 让用户点名商品参与匹配与时效/缺口披露。
        leftover = float(facts.budget) - total_cost(itinerary)
        if leftover > 0:
            return min(float(facts.gear_cap), leftover)
        return float(facts.gear_cap)
    return max(0.0, float(facts.budget) - total_cost(itinerary))


def _review_stats(product_id: str) -> Dict[str, Any]:
    """只读评价统计：返回 {rating, count}；拿不到就返回空，不猜。"""
    try:
        from app.retrieval.repositories import ReviewRepository

        rows = ReviewRepository().get_reviews(product_id, limit=20)
    except Exception:
        return {}
    ratings = []
    for row in rows or []:
        try:
            ratings.append(float(row.get("rating")))
        except (TypeError, ValueError, AttributeError):
            continue
    if not ratings:
        return {}
    return {"rating": sum(ratings) / len(ratings), "count": len(rows or [])}


async def _shop_with_unified_selection(
    facts: TripFacts,
    items: List[GearItem],
    products: Dict[str, Dict[str, Any]],
    remaining: Optional[float],
    state: TripGearState,
    runtime: Runtime[TurnContext],
) -> Optional[Dict[str, Any]]:
    """通过统一选品引擎（app/selection/engine.py）执行完整 5 步漏斗：
    Query Planner（概念翻译 + 套装拆解）→ 4 级混合召回 → 三态终审。

    仅在真实商品库环境启用（测试注入 fake product_search 时自动跳过，保证离线单测与消融不受影响）。
    """
    if os.environ.get("SMARTLIFE_UNIFIED_SELECTION", "1").strip() == "0":
        return None
    extra = getattr(runtime.context, "extra", None) or {}
    if "product_search" in extra or "product_select" in extra:
        return None

    user_req_text = "、".join(facts.purchase_items or []).strip()
    raw_msg = str(state.get("history_text") or state.get("user_message") or "").strip()
    if not raw_msg and not user_req_text:
        return None

    try:
        from app.selection.engine import get_selection_engine
        from app.travel_planner.commerce_bridge import infer_spending_tier

        preferred_brands = (state.get("preferences") or {}).get("brands") or []
        tier = infer_spending_tier(facts, preferred_brands=preferred_brands)

        owned_names = [
            str(o.get("name") or "")
            for o in (state.get("owned") or [])
            if isinstance(o, dict) and o.get("name")
        ]
        # 所有场景装备与穿搭 100% 由 Query Planner 结合原话、活动、交通、住宿、天气自主拆解，
        # 不再依赖手写场景硬塞规则。
        query_parts = []
        if raw_msg:
            query_parts.append(f"用户核心出行与活动需求：{raw_msg[:300]}")
        if user_req_text:
            query_parts.append(f"用户明确点名要买：{user_req_text}")
        if facts.transport:
            query_parts.append(f"交通方式：{facts.transport}")
        if facts.lodging:
            query_parts.append(f"住宿方式：{facts.lodging}")
        query_parts.append(f"消费档次锚定：{tier.label}（{tier.guidance}；最低口碑评分 ≥{tier.min_rating}）")
        query_parts.append(
            "选品要求：请紧扣用户核心活动、目的地（如境外电源制式）、交通与天气自主规划实用穿搭与装备（3–6 项）；"
            "仅在存在明确物理/法规硬门槛时填写 must_specs（如坐飞机充电宝 wh_max=100、随身登机箱 cabin_size_inch_max=20、"
            "低温露营睡袋 comfort_temp_c_max 等），普通单品留空 {}。"
        )
        query_text = "\n".join(query_parts)

        context = {
            "destination": facts.destination or "",
            "days": facts.days,
            "people": facts.effective_people,
            "with_kids": bool(facts.with_kids),
            "weather": facts.weather_summary or "",
            "min_temp_c": facts.min_temp_c,
            "budget": remaining,
            "owned_items": owned_names,
            "spending_tier": {
                "tier": tier.tier,
                "label": tier.label,
                "price_quantile": [tier.price_quantile_low, tier.price_quantile_high],
                "min_rating": tier.min_rating,
            },
        }

        async def _on_progress(msg: str) -> None:
            await _progress(state, runtime, "shop", msg)

        async def _on_stage(payload: Dict[str, Any]) -> None:
            try:
                from app.streaming import EventType
                await runtime.context.sink_for(runtime).emit(EventType.TOOL_CALL, payload, step="shop")
            except Exception:
                pass

        engine = get_selection_engine()
        result = await engine.select(
            query_text,
            context=context,
            budget=remaining,
            on_progress=_on_progress,
            on_stage=_on_stage,
        )
        if not result.decisions:
            return None

        trace = result.trace or {}

        # 用选品引擎拆解与终审后的真实需求项更新 items 与 products（保留已有物品项）
        owned_items_kept = [item for item in items if item.status != "need_buy"]
        new_buy_items: List[GearItem] = []
        need_map = {n.need_id: n for n in result.plan.needs}

        for dec in result.decisions:
            need = need_map.get(dec.need_id)
            item_name = dec.need_name or (need.name if need else "出行装备")
            qty = max(1, int((need.qty if need else 1) or 1))
            is_user_req = bool(need and need.priority == "user_requested")
            is_required = bool(need and need.priority in {"user_requested", "required"})
            reason = (need.reason if need else "") or dec.match_reason or "选品引擎规划"
            specs = dict(need.must_specs) if need else {}

            if dec.selected_product and dec.match_status != "no_match":
                if dec.match_status == "substitute" and dec.difference_note:
                    reason = f"{reason}；近似替代：{dec.difference_note}".strip("；")
                new_buy_items.append(
                    GearItem(
                        name=item_name,
                        qty=qty,
                        status="need_buy",
                        reason=reason,
                        user_requested=is_user_req,
                        required=is_required,
                        specs=specs,
                    )
                )
                products[item_name] = {
                    **dec.selected_product,
                    "match": {
                        "by": "selection_engine",
                        "status": dec.match_status,
                        "reason": dec.match_reason,
                        "difference_note": dec.difference_note,
                    },
                }
            else:
                advice = dec.external_advice or "可按材质与参数在站外选购"
                new_buy_items.append(
                    GearItem(
                        name=item_name,
                        qty=qty,
                        status="need_buy",
                        reason=f"本店暂无同款 · 站外建议：{advice}",
                        user_requested=is_user_req,
                        required=is_required,
                        specs=specs,
                    )
                )

        items[:] = owned_items_kept + new_buy_items
        return result.trace or {}
    except Exception:
        return None


async def shop(state: TripGearState, runtime: Runtime[TurnContext]) -> Dict[str, Any]:
    facts = TripFacts.model_validate(state["facts"])
    itinerary = _itinerary_of(state, facts)
    items = _gear_items(state)
    products = dict(state.get("products") or {})
    product_search = _dep(runtime, "product_search", "_search")
    if product_search:
        preferred = (state.get("preferences") or {}).get("brands") or []
        review_lookup = _dep(runtime, "product_reviews", "_reviews") or _review_stats
        shopper = GearShopper(
            product_search,
            preferred_brands=preferred,
            facts=facts,
            review_lookup=review_lookup,
        )
        remaining = _remaining_budget(facts, itinerary)

        # 优先走统一选品引擎（4 级混合召回 + 三态终审）；失败或测试注入 mock 时自动回落旧链路
        selection_trace = await _shop_with_unified_selection(
            facts, items, products, remaining, state, runtime
        )
        if selection_trace is not None:
            if remaining is not None:
                for item in items:
                    if item.status == "need_buy" and item.name in products:
                        remaining -= float(products[item.name].get("price") or 0) * item.qty
        else:
            # 先让模型在已经打分裁剪过的候选里挑；没得挑、超时、选错都由打分兜底
            select_products = _dep(runtime, "product_select", "_select_products")
            if select_products:
                await _progress(
                    state, runtime, "shop",
                    f"🧠 正在从候选里挑款（{len(items)} 项装备，剩余额度 ¥{remaining:,.0f}）"
                    if remaining is not None else f"🧠 正在从候选里挑款（{len(items)} 项装备）",
                )
                entries = select_by_model.build_entries(
                    items,
                    shopper.candidates_for,
                    rank_products,
                    facts=facts,
                    remaining=remaining,
                    preferred_brands=preferred,
                )
                if entries:
                    try:
                        chosen = await asyncio.wait_for(
                            resolve(select_products(entries, facts, remaining)),
                            timeout=MODEL_SELECT_TIMEOUT,
                        )
                    except Exception:
                        chosen = {}
                    # 模型挑的是一整组，必须整组校验：逐件扣减会让后面的件无钱可买，
                    # 也会让"总额"悄悄超过装备额度。超了就不采信这组，交回打分兜底。
                    accepted: Dict[str, Any] = {}
                    picked_total = 0.0
                    for name, product in (chosen or {}).items():
                        item = next((entry for entry in items if entry.name == name), None)
                        if item is None:
                            continue
                        accepted[name] = (item, product)
                        picked_total += float(product.get("price") or 0) * item.qty
                    if remaining is not None and picked_total > remaining + 1e-6:
                        accepted = {}
                        picked_total = 0.0
                    for name, (item, product) in accepted.items():
                        products[name] = {
                            **product,
                            "match": {**(product.get("match") or {}), "by": "model"},
                        }
                    if remaining is not None:
                        remaining -= picked_total

            shopper.fill(items, products, remaining_budget=remaining)

    # 预算不是上限而是计划：选完商品还有额度，就在同品类里换更好的款。
    spend: Dict[str, Any] = {}
    if product_search and facts.budget is not None:
        await _progress(state, runtime, "shop", "预算还有余量：正在同品类里换更好的款")
    if product_search and facts.budget is not None:
        left = _remaining_budget(facts, itinerary)
        if left is not None:
            for item in items:
                if item.status != "need_buy":
                    continue
                product = products.get(item.name)
                if product:
                    left -= float(product.get("price") or 0) * item.qty
            # 没有专门的替代检索时，退回到商品检索本身——它能按 query 找同类。
            find_alternatives = (
                _dep(runtime, "alternatives", "_alternatives") or product_search
            )
            spend = upgrade_within_budget(
                facts, items, products, round(left, 2), find_alternatives
            ).as_dict()
            upgrades = spend.get("upgrades") or []
            if upgrades:
                await _emit_trace_card(
                    runtime,
                    "budget_optimize",
                    {
                        "mode": "upgrade",
                        "output": f"按计划花满剩余预算：升级 {len(upgrades)} 件商品，多花 ¥{float(spend.get('spent') or 0):,.0f}",
                        "rows": [
                            f"{u.get('gear')}：{u.get('from')}（¥{float(u.get('from_price') or 0):,.0f}）→ {u.get('to')}（¥{float(u.get('to_price') or 0):,.0f}，+¥{float(u.get('delta') or 0):,.0f}）"
                            for u in upgrades[:6]
                        ],
                    },
                    step="shop",
                )
    await _notify(
        state, runtime, "shop",
        f"已匹配 {len(products)} 件商品"
        + (f"，为用满预算升级 {len(spend.get('upgrades') or [])} 处" if spend else ""),
    )
    return {
        "gear": [item.model_dump() for item in items],
        "products": products,
        "spend": spend,
        "status": "shopped",
    }


async def verify_node(state: TripGearState, runtime: Runtime[TurnContext]) -> Dict[str, Any]:
    await _progress(
        state, runtime, "verify",
        f"正在核对 {len(state.get('constraints') or [])} 条约束与预算、时间冲突",
    )
    facts = TripFacts.model_validate(state["facts"])
    constraints = [Constraint.model_validate(item) for item in state["constraints"]]
    itinerary = _itinerary_of(state, facts)
    items = _gear_items(state)
    # 替代检索只在"赶不上/无货"时才真的被调用，这里先拿到回调。
    find_alternatives = (
        _dep(runtime, "alternatives", "_alternatives")
        or _dep(runtime, "product_search", "_search")
    )
    issues = verify(
        facts, constraints, itinerary, items, state.get("products") or {},
        with_gear=bool(state.get("with_gear", True)),
        find_alternatives=find_alternatives,
    )
    repair_options: List[Dict[str, Any]] = []
    budget_blocked = any(
        str(issue.constraint).startswith(("预算", "装备预算")) and issue.severity == "critical"
        for issue in issues
    )
    if budget_blocked:
        from app.travel_planner.arbiter import ACTION_EXPERIENCE_COST
        from app.travel_planner.commerce_bridge import propose_commerce_concessions
        from app.travel_planner.concessions import propose_travel_concessions

        travel_actions = propose_travel_concessions(
            facts,
            itinerary,
            gear=items if bool(state.get("with_gear", True)) else None,
            products=(state.get("products") or {}) if bool(state.get("with_gear", True)) else None,
        )
        commerce_actions = (
            propose_commerce_concessions(
                items,
                state.get("products") or {},
                find_alternatives=find_alternatives,
                facts=facts,
                itinerary=itinerary,
            )
            if bool(state.get("with_gear", True))
            else []
        )
        candidates = sorted(
            [*travel_actions, *commerce_actions],
            key=lambda a: (
                1 if a.requires_confirm else 0,
                ACTION_EXPERIENCE_COST.get(a.kind, 0.5),
                -float(a.saving or 0.0),
            ),
        )
        # 能自动执行的才进修复队列；要用户点头的（改住宿/降酒店/改高铁）只作为选项摆出来。
        repair_options = [
            action.as_dict() for action in candidates if not action.requires_confirm and action.saving > 0
        ]
        confirm_options = [
            action.as_dict() for action in candidates if action.requires_confirm and action.saving > 0
        ]
        if candidates:
            await _emit_trace_card(
                runtime,
                "agent_negotiation",
                {
                    "output": (
                        f"双 Agent 协商候选：Travel {len(travel_actions)} 项 · "
                        f"Commerce {len(commerce_actions)} 项（自动 {len(repair_options)} / 待确认 {len(confirm_options)}）"
                    ),
                    "rows": [
                        f"[{'Travel' if (a.meta or {}).get('agent') == 'travel' else 'Commerce'}] "
                        f"{a.reason}（代价 {ACTION_EXPERIENCE_COST.get(a.kind, 0.5):.2f}）"
                        for a in candidates[:6]
                    ],
                },
                step="verify",
            )
    else:
        confirm_options = []
    verdict = judge(
        constraints,
        issues,
        repair_options=repair_options,
        tau=state.get("tau"),
    )
    if confirm_options:
        # 需要确认的改法也递出去，让界面能问"要不要改成住民宿"。
        verdict.alternatives = list(verdict.alternatives) + confirm_options
    trip_cost = total_cost(_itinerary_of(state, facts))
    gear_cost = sum(
        float((state.get("products") or {}).get(it.name, {}).get("price") or 0) * max(1, int(it.qty or 1))
        for it in items
        if it.status == "need_buy" and it.name in (state.get("products") or {})
    )
    await _emit_trace_card(
        runtime,
        "verify_audit",
        {
            "output": (
                f"确定性核验完成：行程 ¥{trip_cost:,.0f} + 商品 ¥{gear_cost:,.0f} = ¥{trip_cost + gear_cost:,.0f}"
                + (f" / 预算 ¥{float(facts.budget):,.0f}" if facts.budget else "")
                + f" · 结论 {verdict.state}（{len(issues)} 条问题）"
            ),
            "verdict": verdict.state,
            "checked": [
                "总预算与分配额度",
                "实时库存与到货时效（含自提窗口）",
                "槽位物理红线（民航 100Wh/20寸、低温温标、人数、白名单 _min/_max）",
                "行程天数与单日时间重叠/时长上限",
            ],
            "issues": [
                (
                    f"[{i.severity}] {i.constraint}"
                    + (f"（实际 {i.actual} / 要求 {i.limit}）" if (i.actual is not None or i.limit is not None) else "")
                    + (f" · {i.suggestion}" if getattr(i, "suggestion", None) else "")
                )
                for i in issues[:8]
            ],
        },
        step="verify",
    )
    await _notify(
        state, runtime, "verify",
        f"行程 ¥{trip_cost:,.0f}"
        + (f" / 预算 ¥{float(facts.budget):,.0f}" if facts.budget else "")
        + f" · 发现 {len(issues)} 个问题，{len(repair_options)} 个可修复动作 · 结论 {verdict.state}",
    )
    return {
        "issues": [issue.model_dump() for issue in issues],
        "constraints": [item.model_dump() for item in constraints],
        "repair_options": repair_options,
        "confirm_options": confirm_options,
        "verdict": verdict.model_dump(),
        "status": "verified",
    }


def after_verify(state: TripGearState) -> str:
    """三条出路：能修就修；缺的是信息就问；其余直接出结果。

    判断依据从"有没有预算问题"换成"结论是哪一种"：温标不够、无货这类
    修不动的问题不会再被送进修复空转两轮。
    """
    verdict = state.get("verdict") or {}
    state_name = verdict.get("state")

    if (
        state_name == "repairable"
        and int(state.get("revision", 0)) < int(state.get("max_repairs", 2))
        and state.get("repair_options")
    ):
        return "repair"

    # 自动修复只能动装备；改住宿这种会推翻用户明说的条件，必须问一次。
    # 摆一个具体方案比泛泛问"减哪一块"更有价值，所以排在追问之前。
    if state.get("confirm_options") and int(state.get("confirm_rounds", 0)) < MAX_REPAIR_CONFIRM_ROUNDS:
        return "repair_confirm"

    if state_name == "needs_input" and int(state.get("clarify_rounds", 0)) < MAX_VERIFY_CLARIFY_ROUNDS:
        return "verify_clarify"

    return "finalize"


def _accepts_confirm(text: str) -> bool:
    """识别"同意调整"的回复；否决词优先，免得"不要改"被当成"改"。"""
    value = str(text or "").strip().lower()
    if not value:
        return False
    if any(word in value for word in (
        "不用", "不要", "不改", "不换", "不调", "保持", "算了", "取消", "否", "别",
    )):
        return False
    return any(word in value for word in (
        "调整", "改", "可以", "行", "好", "确认", "同意", "换", "住", "是的", "对", "ok",
    ))


async def repair_confirm(state: TripGearState, runtime: Runtime[TurnContext]) -> Dict[str, Any]:
    """把"必须用户点头"的修复问出来：同意才执行，不同意就保留原方案。

    这类动作（典型是露营改住民宿）会推翻用户明说的条件，``repair`` 节点
    的 ``apply_action`` 默认拒绝执行；只有这里拿到明确同意才 ``force=True``。
    """
    options = list(state.get("confirm_options") or [])
    rounds = int(state.get("confirm_rounds", 0))
    if not options:
        return {"status": "confirm_skipped", "confirm_options": []}

    raw = options[0]
    action = RepairAction(
        kind=str(raw.get("kind") or "skip"),
        name=str(raw.get("name") or ""),
        saving=float(raw.get("saving") or 0),
        reason=str(raw.get("reason") or ""),
        replacement=raw.get("replacement"),
        meta=dict(raw.get("meta") or {}),
        requires_confirm=True,
    )
    answer = interrupt(
        {
            "type": "trip_gear_repair_confirm",
            "question": (
                f"{action.reason}。"
                "回复「调整」我就按这个方案改，回复「不用」就保留原样。"
            ),
            "action": action.as_dict(),
            "round": rounds,
        }
    )

    if not _accepts_confirm(answer):
        await _notify(state, runtime, "repair", "保留原方案，未做调整")
        return {
            "status": "confirm_declined",
            "confirm_options": [],
            "confirm_rounds": rounds + 1,
        }

    items = _gear_items(state)
    products = dict(state.get("products") or {})
    facts = TripFacts.model_validate(state["facts"])
    itinerary = Itinerary.model_validate(state["itinerary"])
    apply_action(action, items, products, itinerary=itinerary, facts=facts, force=True)
    await _notify(state, runtime, "repair", action.reason or f"已按你的确认调整 {action.name}")
    return {
        "gear": [item.model_dump() for item in items],
        "products": products,
        "itinerary": itinerary.model_dump(),
        "revision": int(state.get("revision", 0)) + 1,
        "confirm_options": [],
        "confirm_rounds": rounds + 1,
        "status": "confirmed",
    }


async def verify_clarify(state: TripGearState, runtime: Runtime[TurnContext]) -> Dict[str, Any]:
    """结论是"待确认"时发起一次有价值提问；补充后回校验复审。

    与 ``derive`` 后的 ``clarify`` 分工不同：那个补的是"能不能开始规划"的
    槽位（目的地、天数），这个补的是"方案到底行不行"的判断依据（温标、
    预算口径）。后者只有算过一遍方案才知道该问什么。
    """
    from app.services.clarify_questions import build_questions

    verdict = state.get("verdict") or {}
    ask = verdict.get("ask") or {}
    missing = list(ask.get("missing") or [])
    question = str(ask.get("question") or "还差一点信息才能判断，能补充一下吗？")
    rounds = int(state.get("clarify_rounds", 0))
    facts = TripFacts.model_validate(state["facts"])
    questions = build_questions(missing, facts)

    answer = interrupt(
        {
            "type": "trip_gear_verify_clarify",
            "missing": missing,
            "question": question,
            "verdict": verdict,
            "round": rounds,
            # 已知道的人数/预算/日期不能再问一遍：facts 传空时 build_questions
            # 会把这三项当"顺手补充"塞进来，用户刚说过预算又被问一次。
            "questions": questions,
        }
    )

    text = str(answer or "").strip()
    if not text:
        await _notify(state, runtime, "verify", "未收到补充信息，按当前结论输出")
        return {"status": "clarify_pending", "response": question}

    facts = TripFacts.model_validate(state["facts"])
    extra_facts, extra_constraints = derive_constraints(text)
    # 这一问是请用户改条件，所以补充可以覆盖原值。
    merged = _merge_facts(facts, extra_facts, overwrite=True)
    constraints = _merge_constraints(
        [Constraint.model_validate(item) for item in state.get("constraints", [])],
        extra_constraints,
    )
    # 这一问可能就是在改期，日期要跟着改，清单里的占位也要换掉。
    constraints = ensure_start_date(merged, constraints, source="追问补充")
    budget_changed = merged.budget is not None and merged.budget != facts.budget
    if budget_changed:
        constraints = ensure_budget(merged, constraints, source="追问补充")
        # 预算变了，原来的 90/10 额度和按旧额度排的行程都不再成立：
        # 清掉分成，回到 budget_split 重新问一次并重排，不能只改 facts。
        merged.trip_cap = None
        merged.gear_cap = None
        merged.budget_split_label = ""
        merged.budget_split_source = ""
        constraints = [item for item in constraints if item.key != "budget_split"]
    items = _gear_items(state)
    _apply_specs_from_text(items, text)

    await _notify(state, runtime, "verify", f"已收到补充，重新校验（第 {rounds + 1} 轮）")
    payload = {
        "facts": merged.model_dump(),
        "constraints": [item.model_dump() for item in constraints],
        "gear": [item.model_dump() for item in items],
        "clarify_rounds": rounds + 1,
        "status": "budget_changed" if budget_changed else "verify_clarified",
        "budget_split": {} if budget_changed else state.get("budget_split"),
    }
    if budget_changed:
        # 预算变了，旧商品/旧修复/旧结论全部作废：不清理的话新额度 700
        # 会沿用旧方案里 1106 的商品，shop 看到 name 已存在就不再校验额度。
        payload.update({
            "products": {},
            "spend": {},
            "issues": [],
            "verdict": {},
            "repair_options": [],
            "confirm_options": [],
        })
    return payload


def after_verify_clarify(state: TripGearState) -> str:
    """补充了就回校验复审；改了预算就重新分额度重排；没补充就结束本轮。"""
    status = state.get("status")
    if status == "budget_changed":
        return "budget_split"
    if status == "verify_clarified":
        return "verify"
    return "end"


async def repair(state: TripGearState, runtime: Runtime[TurnContext]) -> Dict[str, Any]:
    """执行一条修复动作：优先降档（保功能），其次省略可选件。"""
    items = _gear_items(state)
    products = dict(state.get("products") or {})
    options = list(state.get("repair_options") or [])
    if not options:
        return {"status": "no_repair"}

    raw = options[0]
    await _progress(
        state, runtime, "repair",
        f"正在自动修复：{raw.get('reason') or raw.get('name') or '按预算调整'}"
        f"（省 ¥{float(raw.get('saving') or 0):,.0f}）",
    )
    action = RepairAction(
        kind=str(raw.get("kind") or "skip"),
        name=str(raw.get("name") or ""),
        saving=float(raw.get("saving") or 0),
        reason=str(raw.get("reason") or ""),
        replacement=raw.get("replacement"),
        meta=dict(raw.get("meta") or {}),
        requires_confirm=bool(raw.get("requires_confirm")),
    )
    facts = TripFacts.model_validate(state["facts"])
    itinerary = Itinerary.model_validate(state["itinerary"])
    apply_action(action, items, products, itinerary=itinerary, facts=facts)
    await _emit_trace_card(
        runtime,
        "budget_optimize",
        {
            "mode": "repair",
            "output": f"自动修复执行 [{action.kind}] {action.name}，节省 ¥{action.saving:,.0f}",
            "rows": [action.reason or f"已执行 {action.kind}：{action.name}"],
        },
        step="repair",
    )
    await _notify(state, runtime, "repair", action.reason or f"已调整 {action.name}")
    return {
        "gear": [item.model_dump() for item in items],
        "products": products,
        "itinerary": itinerary.model_dump(),
        "revision": int(state.get("revision", 0)) + 1,
        "repair_options": options[1:],
        "status": "repaired",
    }


async def finalize(state: TripGearState, runtime: Runtime[TurnContext]) -> Dict[str, Any]:
    await _progress(state, runtime, "finalize", "正在整理约束清单、行程、装备与结论面板")
    with_gear = bool(state.get("with_gear", True))
    facts = TripFacts.model_validate(state["facts"])
    text = render(
        facts,
        [Constraint.model_validate(item) for item in state["constraints"]],
        _itinerary_of(state, facts),
        _gear_items(state),
        state.get("products") or {},
        [Issue.model_validate(item) for item in state.get("issues", [])],
        list(state.get("owned_ambiguous") or []),
        spend=state.get("spend") or {},
        with_gear=with_gear,
        with_itinerary=bool(state.get("itinerary")),
        verdict=state.get("verdict") or {},
    )
    await _notify(
        state, runtime, "finalize",
        f"已整理：{len(state.get('constraints') or [])} 条约束 · "
        f"{len(_itinerary_of(state, facts).days) if state.get('itinerary') else 0} 天行程 · "
        f"{len(_gear_items(state))} 项装备 · 结论 {(state.get('verdict') or {}).get('state', '—')}",
    )
    sink = runtime.context.sink_for(runtime)
    # 结构化结果单独发一条事件：正文照旧走 token 流，前端可用它渲染
    # 约束清单 / 逐日行程 / 装备清单 / 预算面板，而不必再解析 Markdown。
    try:
        await sink.emit("plan_result", {
            "facts": TripFacts.model_validate(state["facts"]).model_dump(),
            "constraints": [item.model_dump() for item in map(Constraint.model_validate, state["constraints"])],
            "itinerary": (
                _itinerary_of(state, TripFacts.model_validate(state["facts"])).model_dump()
                if state.get("itinerary") else
                {"destination": str((state.get("facts") or {}).get("destination") or ""), "days": []}
            ),
            "with_itinerary": bool(state.get("itinerary")),
            "gear": [item.model_dump() for item in _gear_items(state)],
            "products": state.get("products") or {},
            "issues": [item.model_dump() for item in map(Issue.model_validate, state.get("issues", []))],
            "owned_ambiguous": list(state.get("owned_ambiguous") or []),
            "verdict": state.get("verdict") or {},
            "revision": int(state.get("revision", 0)),
            # travel 复用同一份面板数据：前端据此隐藏装备相关分区。
            "with_gear": with_gear,
        }, step="finalize")
    except Exception:
        pass
    # 正文不再按 80 字切块冒充流式：这段文字是模板一次算出来的，没有等待价值，
    # 切块只会让界面先闪一遍裸 Markdown 再换成面板。正文由 done 事件带回，
    # 「查看 Markdown 原文」照旧能展开。
    return {"response": text, "status": "ok"}


MAX_VERIFY_CLARIFY_ROUNDS = 2
# 需要用户点头的改法只问一轮：问第二遍就是纠缠，不是帮忙。
MAX_REPAIR_CONFIRM_ROUNDS = 1


def _merge_facts(base: TripFacts, extra: TripFacts, overwrite: bool = False) -> TripFacts:
    """把补充信息并回事实。

    默认只填空槽位，不覆盖用户说过的话；``overwrite=True`` 用于"校验后追问"
    的回复——那一问本身就是请用户改条件（"放宽预算还是减内容"），
    这时新给的预算不是补充而是修正，必须采纳。
    """
    merged = base.model_copy(deep=True)
    if (not merged.origin or overwrite) and extra.origin:
        merged.origin = extra.origin
    if extra.cities and (not merged.cities or overwrite):
        merged.cities = list(extra.cities)
    # 之前给的是省份，这次答了具体城市：以具体城市为准
    if extra.destination and merged.destination in lexicon.PROVINCES:
        merged.destination = extra.destination
    if (not merged.destination or overwrite) and extra.destination:
        merged.destination = extra.destination
    if (not merged.days or overwrite) and extra.days:
        merged.days = extra.days
    if extra.people is not None and (merged.people is None or overwrite):
        merged.people = extra.people
    # 日期一直没合并：用户在追问里答了"11月20号出发"也会被静默丢掉。
    if extra.start_date and (not merged.start_date or overwrite):
        merged.start_date = extra.start_date
    if (merged.budget is None and extra.budget is not None) or (overwrite and extra.budget is not None):
        merged.budget = extra.budget
        merged.budget_scope = extra.budget_scope
    if (not merged.lodging or overwrite) and extra.lodging:
        merged.lodging = extra.lodging
    # 每晚住宿预算也是追问才有的：以前不合并，"酒店，每晚400元"进了图就只剩
    # lodging=hotel，预算还是空，估算又退回默认价——用户答了等于没答。
    if (
        merged.lodging_budget is None and extra.lodging_budget is not None
    ) or (overwrite and extra.lodging_budget is not None):
        merged.lodging_budget = extra.lodging_budget
    if merged.lodging == "camp":
        # 露营按人/晚计价，没有"每晚房价"这一说。把酒店预算带进露营，
        # 清单里会同时出现"住宿：露营"和"每晚住宿预算：≤400"，自相矛盾。
        merged.lodging_budget = None
    # "先不估算"不是锁死：用户后面又说了具体方式（"算了坐高铁"）要能改回来。
    if (not merged.transport or merged.transport == "undecided" or overwrite) and extra.transport:
        merged.transport = extra.transport
    if extra.with_kids and (not merged.with_kids or overwrite):
        merged.with_kids = True
    if extra.purchase_items:
        merged.purchase_items = list(dict.fromkeys([
            *(merged.purchase_items or []),
            *(extra.purchase_items or []),
        ]))
    return merged


def _merge_constraints(
    current: List[Constraint],
    extra: List[Constraint],
) -> List[Constraint]:
    """新约束按 key 去重后追加，保持原有顺序。"""
    known_keys = {item.key for item in current if item.key}
    merged = list(current)
    for constraint in extra:
        if constraint.key and constraint.key in known_keys:
            continue
        merged.append(constraint)
        if constraint.key:
            known_keys.add(constraint.key)
    return merged


def _apply_specs_from_text(gear: List[GearItem], text: str) -> None:
    """把用户补充的规格落到对应装备上。

    问"睡袋温标多少"，用户答"零下十度"，这段文本不会变成约束，
    只有挂回装备本身，下一轮校验才看得见。
    """
    raw = str(text or "")
    if not raw:
        return
    for item in gear:
        if not item.name or item.name not in raw:
            continue
        for key, value in parse_specs(raw, item.name).items():
            item.specs.setdefault(key, value)


def _blocking_gaps(facts: TripFacts) -> List[str]:
    """能不能开始规划：缺一样就先问，不许拿默认值顶上去当用户说的。

    人数和出发日期以前是"可见默认值"（按 1 人 / 按今天），结果是用户看着
    一份按 1 人算的预算和一份按今天算的天气，还得自己发现哪里被假设了。
    现在一起问，点选项就能补，补完照旧重写清单。

    交通、住宿同理：它们不是配菜，是总预算里的两大块。没出发地就没有大交通
    估算，没住宿类型就只能按"经济型 300"编一个每晚价——那条默认值正是用户
    没同意过的假设，所以改成问。
    """
    gaps: List[str] = []
    # 出发地决定机票/高铁估算，也决定"第 1 天从哪出发"；没有它只能不估算，
    # 而"预算还剩多少"一旦缺了大交通就是假的，所以要问，不能默认。
    if not facts.origin:
        gaps.append("出发地")
    if not facts.destination:
        gaps.append("目的地")
    elif facts.destination in lexicon.PROVINCES and len(facts.cities) < 2:
        gaps.append("具体城市")
    if not facts.days:
        gaps.append("天数")
    if facts.people is None:
        gaps.append("人数")
    if not facts.start_date:
        gaps.append("出发日期")
    # 交通和住宿是整趟花费里最大的两块：不问就只能按"未估算"输出，
    # 面板上会出现一个看着够用、实际没算机票住宿的预算。
    if not facts.transport:
        gaps.append("交通")
    if not facts.lodging and facts.lodging_budget is None:
        # 类型和每晚价都没有，才值得问一次。
        gaps.append("住宿")
    elif facts.lodging == "hotel" and facts.lodging_budget is None:
        # 住酒店但没说价：不拿 300 经济型替用户定，问一句。
        gaps.append("每晚住宿预算")
    return gaps


def _needs_commerce_confirm(state: TripGearState) -> bool:
    """活动类潜在缺口（commerce_trigger == 'confirm'）且尚未在开局追问中确认过。"""
    if state.get("commerce_confirmed"):
        return False
    classification = state.get("classification") or {}
    return str(classification.get("commerce_trigger") or "").strip().lower() == "confirm"


def _blocking_gaps_for(facts: TripFacts, state: TripGearState) -> List[str]:
    gaps = _blocking_gaps(facts)
    if _needs_commerce_confirm(state) and "穿搭/装备需求" not in gaps:
        gaps.append("穿搭/装备需求")
    return gaps


def _parse_commerce_confirm(text: str) -> Optional[bool]:
    """解析开局追问卡里的穿搭/装备确认回答：True=需要，False=不用，None=未回答。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    if any(tok in raw for tok in ("不用配装备", "不用，只排行程", "只排行程", "不需要配", "不需要装备", "不要装备", "不用配")):
        return False
    if any(tok in raw for tok in ("需要配穿搭装备", "一起配穿搭", "需要配", "配穿搭", "配装备", "算入总预算")):
        return True
    return None


def after_budget_split(state: TripGearState) -> str:
    """0% 行程（只买装备）直接跳过排行程。"""
    return "gear" if state.get("split_mode") == "gear_only" else "plan"


def after_plan(state: TripGearState) -> str:
    """100% 行程（不要装备）就不进装备段。"""
    return "gear" if bool(state.get("with_gear", True)) else "verify"


def after_derive(state: TripGearState) -> str:
    # 返回值是分支标签，不是节点名："plan" 在映射里被接到 budget_split。
    status = state.get("status")
    if status == "edited":
        return "verify"
    if status == "explored":
        return "end"
    return "clarify" if status == "needs_info" else "plan"


async def budget_split(state: TripGearState, runtime: Runtime[TurnContext]) -> Dict[str, Any]:
    """把预算拆成"行程额度 + 装备额度"，问用户一次。

    为什么放在 plan 之前：预算是规划的前提，不是事后核对。以前的做法是
    先排行程、再看剩多少钱、剩下的全给装备，结果"行程省下的钱"自动变成
    "更贵的装备"，用户没得选。

    只在 trip_gear 里问（travel 没有装备段，整笔预算就是行程预算）；
    用户已经明说"装备预算 1000"时也不问，直接按那个数分。
    """
    facts = TripFacts.model_validate(state["facts"])
    if not bool(state.get("with_gear", True)) or not facts.budget:
        # 不问比例：这个阶段等于没跑过，别播一条"正在拆分"再停在那儿。
        return {"status": "split_skipped"}

    # 默认取消开局强制预算滑块：让 Travel 与 Commerce 先各自一次成型，无冲突直接交付，
    # 真超预算再由双 Agent 统一代价裁判协商；仅在用户原话明说 gear_budget 或显式开启开关时才拆分。
    force_slider = os.environ.get("SMARTLIFE_FORCE_BUDGET_SPLIT", "0").strip() == "1"
    chosen = dict(state.get("budget_split") or {})
    if chosen.get("gear_cap") is None and facts.gear_budget is None and not force_slider:
        return {"status": "split_skipped"}

    await _progress(state, runtime, "budget_split", "正在按预算拆分行程额度与装备额度")
    if chosen.get("gear_cap") is None:
        if facts.gear_budget is not None:
            chosen = {
                "gear_cap": float(facts.gear_budget),
                "label": "自定义",
                "source": "用户原话（装备预算）",
            }
        else:
            from app.services.clarify_questions import (
                budget_split_questions,
                min_trip_pct_for_estimate,
            )

            nights = max(0, int(facts.days or 0) - 1)
            estimate = intercity_estimate(facts)[0] + lodging_estimate(facts, nights)[0]
            min_pct = min_trip_pct_for_estimate(float(facts.budget), estimate)
            if min_pct >= 100:
                chosen = {
                    "gear_cap": 0.0,
                    "label": "行程 100% / 装备 0%（交通与住宿估算已占满预算）",
                    "source": "规则推导",
                }
            else:
                question = f"预算 {float(facts.budget):g} 元：想怎么分给行程和装备？"
                await _progress(
                    state, runtime, "budget_split",
                    f"等你定比例：预算 {float(facts.budget):g} 元，行程 / 装备怎么分",
                    status="waiting",
                )
                answer = interrupt({
                    "type": "trip_gear_budget_split",
                    "missing": ["预算分配"],
                    "question": question,
                    "facts": facts.model_dump(),
                    "questions": budget_split_questions(float(facts.budget), estimate=estimate),
                })
                chosen = budget_split_util.parse(str(answer or ""), float(facts.budget)) or {
                    "gear_cap": round(float(facts.budget) * budget_split_util.GEAR_RATIOS[
                        budget_split_util.DEFAULT_LABEL], 2),
                    "label": budget_split_util.DEFAULT_LABEL,
                    "source": budget_split_util.DEFAULT_SOURCE,
                }
                if min_pct > 0:
                    min_trip_cap = round(float(facts.budget) * (min_pct / 100.0), 2)
                    cur_trip_cap, _ = budget_split_util.caps(float(facts.budget), chosen["gear_cap"])
                    if cur_trip_cap + 1e-6 < min_trip_cap:
                        clamped_gear = round(max(0.0, float(facts.budget) - min_trip_cap), 2)
                        chosen["gear_cap"] = clamped_gear
                        chosen["trip_pct"] = min_pct
                        chosen["label"] = f"行程 {min_pct}% / 装备 {100 - min_pct}%（按估算下限兜底）"

    trip_cap, gear_cap = budget_split_util.caps(float(facts.budget), chosen["gear_cap"])
    trip_pct = chosen.get("trip_pct")
    # 滑条两端不是"比例很小"，而是"不要另一边"：
    # 100% 行程 → 跳过装备段（等价 travel）；0% 行程 → 跳过行程段（只买装备）。
    split_mode = "split"
    if trip_pct is not None and int(trip_pct) >= 100:
        split_mode = "travel"
    elif trip_pct is not None and int(trip_pct) <= 0:
        split_mode = "gear_only"
    facts.trip_cap = trip_cap
    facts.gear_cap = gear_cap
    facts.budget_split_label = str(chosen.get("label") or "")
    facts.budget_split_source = str(chosen.get("source") or "")

    constraints = [Constraint.model_validate(item) for item in state.get("constraints", [])]
    if not any(item.key == "budget_split" for item in constraints):
        constraints.append(Constraint(
            text=(
                f"预算分配：行程 {trip_cap:g} 元 / 装备 {gear_cap:g} 元"
                f"（{facts.budget_split_label}，{facts.budget_split_source}）"
            ),
            source=facts.budget_split_source,
            key="budget_split",
        ))

    await _notify(
        state, runtime, "budget_split",
        f"预算 {facts.budget:g} 元分成 行程 {trip_cap:g} / 装备 {gear_cap:g}",
    )
    payload: Dict[str, Any] = {
        "facts": facts.model_dump(),
        "constraints": [item.model_dump() for item in constraints],
        "budget_split": {
            "budget": float(facts.budget),
            "trip_cap": trip_cap,
            "gear_cap": gear_cap,
            "label": facts.budget_split_label,
            "source": facts.budget_split_source,
            "mode": split_mode,
        },
        "split_mode": split_mode,
        "status": "split_ready",
    }
    if split_mode == "travel":
        # 只排行程：整段装备（gear/owned/shop）都不跑，输出等价 travel
        payload["with_gear"] = False
    return payload


async def clarify(state: TripGearState, runtime: Runtime[TurnContext]) -> Dict[str, Any]:
    """缺核心信息时中断并追问；恢复后把用户的补充并回事实，继续往下走。

    ``interrupt`` 在无 checkpointer 的场景下不会抛错，只是把本轮停下并返回
    ``__interrupt__``，所以这条路径对"不会有人恢复"的调用方也是安全的。
    """
    facts = TripFacts.model_validate(state["facts"])

    gaps = _blocking_gaps_for(facts, state)
    if not gaps:
        return {"status": "clarified"}

    if "具体城市" in gaps:
        question = (
            f"「{facts.destination}」是省份，不是城市：天气、路线和住宿都要按城市查。"
            "告诉我要去哪些城市（比如「广州、深圳、珠海」）。"
        )
    else:
        goal_text = "行程方案" if (not state.get("with_gear", True) or _needs_commerce_confirm(state)) else "行程和装备清单"
        question = f"为了生成{goal_text}，请先补充：{'、'.join(gaps)}。"
    from app.services.clarify_questions import build_questions

    trigger_reason = str((state.get("classification") or {}).get("trigger_reason") or "").strip()
    await _progress(
        state, runtime, "clarify",
        f"等你补充：{'、'.join(gaps)}（补齐就接着排）",
        status="waiting",
    )
    answer = interrupt(
        {
            "type": "trip_gear_clarify",
            "missing": gaps,
            "question": question,
            "facts": facts.model_dump(),
            # 一次问多个：每题可点选项 + 自定义
            "questions": build_questions(gaps, facts, trigger_reason=trigger_reason),
        }
    )

    text = str(answer or "").strip()
    if not text:
        # 用户没作答（关掉卡片/直接发空）：收尾，别拿同一张卡反复拦他。
        await _notify(state, runtime, "clarify", "未收到补充信息，本轮先停下")
        return {"status": "needs_info", "ask_continue": False, "response": question}

    commerce_choice = _parse_commerce_confirm(text)
    next_commerce_confirmed = bool(state.get("commerce_confirmed")) or (commerce_choice is not None)
    next_with_gear = bool(state.get("with_gear", True))
    if commerce_choice is not None:
        next_with_gear = bool(commerce_choice)

    # 用补充文本重新派生，只填空缺槽位，不覆盖用户已说过的信息
    extra_facts, extra_constraints = derive_constraints(text)
    merged = _merge_facts(facts, extra_facts)
    if merged.lodging == "camp":
        # 露营没有每晚房价：答案里那半句"每晚400元"是酒店档位的附属信息，
        # 不能变成露营行程的住宿预算约束。
        extra_constraints = [
            item for item in extra_constraints if item.key != "lodging_budget"
        ]

    constraints = [Constraint.model_validate(item) for item in state.get("constraints", [])]
    known_keys = {item.key for item in constraints if item.key}
    for constraint in extra_constraints:
        if constraint.key and constraint.key in known_keys:
            continue
        constraints.append(constraint)
    # "广东的很多城市"是授权我们挑，不是缺信息：点名城市保留，其余用常用城市补
    if (
        merged.destination in lexicon.PROVINCES
        and len(merged.cities) < 2
        and _vague_city_request(text)
    ):
        merged.cities = merge_province_cities(
            merged.destination, merged.cities, merged.days
        )
        if merged.cities and "cities" not in known_keys:
            constraints.append(Constraint(
                text=f"串联城市：{' → '.join(merged.cities)}",
                source="规则推导（省份常用城市）",
                key="cities",
            ))

    # 目的地可能从省份换成具体城市，日期可能从占位换成真实值：都要重写，不能并存。
    # 来源只在值真的变了时才写"追问补充"——用户这轮只回了人数，不该把目的地和
    # 日期一起记成追问得来的，面板上的"可回溯"会失真。
    def _source_of(key: str, changed: bool, default: str = "用户原话") -> str:
        if changed:
            return "追问补充"
        return next((item.source for item in constraints if item.key == key), default)

    constraints = ensure_destination(
        merged, constraints,
        source=_source_of("destination", merged.destination != facts.destination),
    )
    constraints = ensure_people(
        merged, constraints,
        source=_source_of("people", merged.people != facts.people),
    )
    constraints = ensure_start_date(
        merged, constraints,
        source=_source_of("start_date", merged.start_date != facts.start_date),
    )

    next_state_preview = {**state, "commerce_confirmed": next_commerce_confirmed, "with_gear": next_with_gear}
    remaining = _blocking_gaps_for(merged, next_state_preview)
    if remaining:
        rounds = int(state.get("ask_rounds", 0)) + 1
        await _notify(state, runtime, "clarify", f"仍缺 {'、'.join(remaining)}")
        # 一整轮下来一项都没读出来（典型：界面把选项标签当值拼回去）：不能只把
        # 同一张卡再摆一遍，得告诉用户"刚才那句没读懂"，否则他会以为点没生效。
        nothing_parsed = set(remaining) == set(gaps)
        note = (
            f"（刚才那条回答没读出：{'、'.join(remaining)}，再点一次，或直接写成"
            "「每晚450元」这样的话）"
            if nothing_parsed else ""
        )
        return {
            "facts": merged.model_dump(),
            "constraints": [item.model_dump() for item in constraints],
            "commerce_confirmed": next_commerce_confirmed,
            "with_gear": next_with_gear,
            "status": "needs_info",
            "ask_rounds": rounds,
            # 用户答了但没答全（"出发日期：1"这种解析不出来）：继续问，不设轮数上限。
            "ask_continue": True,
            "response": f"还需要补充：{'、'.join(remaining)}。{note}",
        }

    facts_bag = await _load_facts(runtime, merged)
    constraints = enrich_weather(merged, constraints, facts_bag.get("weather"))
    constraints = enrich_air_quality(merged, constraints, facts_bag.get("air_quality"))
    rate, currency = facts_bag.get("exchange_rate") or (None, None)
    constraints = enrich_exchange_rate(merged, constraints, rate, currency)
    constraints = enrich_holidays(merged, constraints, facts_bag.get("holidays"))
    constraints = enrich_timezone(merged, constraints, facts_bag.get("timezone"))
    await _emit_external_facts_card(runtime, merged, facts_bag, step="clarify")

    await _notify(state, runtime, "clarify", f"已补齐 {'、'.join(gaps)}，继续生成方案")
    return {
        "facts": merged.model_dump(),
        "constraints": [item.model_dump() for item in constraints],
        "commerce_confirmed": next_commerce_confirmed,
        "with_gear": next_with_gear,
        "status": "clarified",
        "response": "",
    }


def after_clarify(state: TripGearState) -> str:
    """补齐了就往下走；答了一半就继续问（只问还缺的）。

    两个出口的区别是"用户有没有在答"：
    - 答了但没答全（`ask_continue`）：继续问，不设轮数上限——他愿意补就一直补；
    - 根本没答（关掉卡片 / 空回答）：收尾，别拿同一张卡反复拦他。

    以前这里直接 ``end``：一句"人数：1 人；出发日期：1"里日期没解析出来，
    追问就停在正文里，界面上没有卡片可点，这一轮等于卡死。
    """
    if state.get("status") == "clarified":
        return "plan"
    return "clarify" if state.get("ask_continue") else "end"


def build_trip_gear_plan_graph(checkpointer: Optional[Any] = None, *, with_gear: bool = True):
    """组装行程链路。

    ``with_gear=True`` 是 trip_gear（行程 + 装备协同）；
    ``with_gear=False`` 是 travel（同一张图，剥掉 gear/owned/shop 三段）。
    """
    graph = StateGraph(TripGearState, context_schema=TurnContext)
    graph.add_node("derive", derive, timeout=NODE_TIMEOUTS["derive"])
    graph.add_node("clarify", clarify, timeout=NODE_TIMEOUTS["clarify"])
    graph.add_node("plan", plan, timeout=NODE_TIMEOUTS["plan"])
    graph.add_node("verify", verify_node, timeout=NODE_TIMEOUTS["verify"])
    graph.add_node("repair", repair, timeout=NODE_TIMEOUTS["repair"])
    graph.add_node("finalize", finalize, timeout=NODE_TIMEOUTS["finalize"])
    graph.add_edge(START, "derive")
    graph.add_node("budget_split", budget_split, timeout=NODE_TIMEOUTS["budget_split"])
    graph.add_conditional_edges(
        "derive",
        after_derive,
        {"clarify": "clarify", "plan": "budget_split", "verify": "verify", "end": END},
    )
    graph.add_conditional_edges(
        "clarify", after_clarify,
        {"clarify": "clarify", "plan": "budget_split", "end": END},
    )

    if with_gear:
        graph.add_node("gear", gear, timeout=NODE_TIMEOUTS["gear"])
        graph.add_node("owned", owned, timeout=NODE_TIMEOUTS["owned"])
        graph.add_node("shop", shop, timeout=NODE_TIMEOUTS["shop"])
        # 装备段是否走，看这一轮的分成（滑条两端各退化成一种纯形态）
        graph.add_conditional_edges(
            "budget_split", after_budget_split, {"plan": "plan", "gear": "gear"}
        )
        graph.add_conditional_edges("plan", after_plan, {"gear": "gear", "verify": "verify"})
        graph.add_edge("gear", "owned")
        graph.add_edge("owned", "shop")
        graph.add_edge("shop", "verify")
    else:
        graph.add_edge("budget_split", "plan")
        graph.add_edge("plan", "verify")
    graph.add_node("verify_clarify", verify_clarify, timeout=NODE_TIMEOUTS["verify_clarify"])
    graph.add_node("repair_confirm", repair_confirm, timeout=NODE_TIMEOUTS["repair_confirm"])
    graph.add_conditional_edges(
        "verify",
        after_verify,
        {
            "repair": "repair",
            "repair_confirm": "repair_confirm",
            "verify_clarify": "verify_clarify",
            "finalize": "finalize",
        },
    )
    graph.add_edge("repair_confirm", "verify")
    graph.add_conditional_edges(
        "verify_clarify",
        after_verify_clarify,
        {"verify": "verify", "budget_split": "budget_split", "end": END},
    )
    graph.add_edge("repair", "verify")
    graph.add_edge("finalize", END)
    return graph.compile(checkpointer=checkpointer)


async def prepare(
    state: TripGearState, runtime: Runtime[TurnContext], *, with_gear: bool = True
) -> Dict[str, Any]:
    """把父图的 user_message / chat_history 映射成行程子图需要的输入。"""
    ctx = runtime.context
    chat_history = state.get("chat_history")
    if chat_history is None:
        chat_history = ctx.services.get_chat_history(state.get("thread_id", ""))
    resolved_history = state.get("history_text")
    if not resolved_history:
        resolved_history = history_text(list(chat_history or []))
    return {
        "user_message": state.get("user_message", ""),
        "history_text": resolved_history,
        "max_repairs": int(state.get("max_repairs") or 2),
        "revision": int(state.get("revision") or 0),
        "with_gear": with_gear,
        "commerce_confirmed": False,
        "status": "started",
    }


def build_trip_gear_graph(checkpointer: Optional[Any] = None, *, with_gear: bool = True):
    """顶层挂载点：先映射输入，再跑行程子图。

    ``with_gear=False`` 时挂给 travel 节点：同一套链路、同一套面板，
    只是没有装备推导与商品检索。
    """
    plan_graph = build_trip_gear_plan_graph(with_gear=with_gear)

    graph = StateGraph(TripGearState, context_schema=TurnContext)
    graph.add_node("prepare", partial(prepare, with_gear=with_gear), timeout=5)
    graph.add_node("trip", plan_graph)
    graph.add_edge(START, "prepare")
    graph.add_edge("prepare", "trip")
    graph.add_edge("trip", END)
    return graph.compile(checkpointer=checkpointer)


def history_text(chat_history: Optional[List[Any]]) -> str:
    """只取用户说过的话：助手建议里出现“有帐篷”不能当成用户已有。"""
    lines = []
    for message in list(chat_history or [])[-10:]:
        if isinstance(message, dict):
            role = str(message.get("role", ""))
            content = message.get("content", "")
        else:
            role = str(getattr(message, "type", getattr(message, "role", "message")))
            content = getattr(message, "content", str(message))
        if role in {"user", "human"} and content:
            lines.append(str(content))
    return "\n".join(lines)
