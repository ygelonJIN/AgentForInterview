"""装备协同领域服务：模型生成行程、工具取天气、记忆判已有、商品库补缺口。

控制流在 ``app.graphs.subgraphs.trip_gear`` 的图里；本模块只提供能力。
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import date
from typing import Any, Dict, List, Optional

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.prompts import ChatPromptTemplate
from pydantic import BaseModel, Field, ValidationError

from app.config import create_llm
from app.memory.long_term import LongTermMemory
from app.llm_json import ainvoke_json, extract_json_object as _extract_json, message_text as _text_of
from app.nlu.transport import transport_label
from app.observability import extract_model_usage, log_exception, timed_span
from app.retrieval.repositories import ProductRepository
from app.tools.travel_executor import TravelToolExecutor
from app.trip_gear.catalog import catalog_digest
from app.trip_gear.estimates import (
    FLIGHT_PER_PERSON_LEG,
    RAIL_PER_PERSON_LEG,
    intercity_estimate,
    lodging_estimate,
)
from app.trip_gear.itinerary import assign_cities, fallback_itinerary
from app.trip_gear.models import (
    Constraint,
    DayPlan,
    GearItem,
    Itinerary,
    ItineraryItem,
    TripFacts,
)

_STEP_LABELS = {
    "derive": (1, "约束派生"),
    "plan": (2, "逐日行程"),
    "gear": (3, "装备推导"),
    "owned": (4, "已有装备"),
    "shop": (5, "缺口匹配"),
    "verify": (6, "预算与时间校验"),
    "repair": (7, "按预算调整"),
    "finalize": (7, "整理结果"),
}


class _PlanItem(BaseModel):
    time: str = Field(default="", description="开始时间，HH:MM")
    place: str = Field(
        default="",
        description="地图最常用的简短地名（2-10字，如 灵隐寺/西溪湿地/湖滨银泰/杭州东站/首都机场）；目的地车站或机场可填，出发地站点和酒店休息留空",
    )
    activity: str = Field(description="做什么（给人看的详细玩法或安排说明）")
    duration_min: int = Field(default=90, ge=0, le=600, description="时长（分钟）")
    cost: float = Field(default=0, ge=0, description="估算花费（元），免费写 0")
    indoor: Optional[bool] = Field(default=None, description="是否室内活动（true/false）")
    time_slot: str = Field(default="anytime", description="适宜时段：morning/afternoon/evening/anytime")
    category: str = Field(default="sight", description="类型：transport/sight/meal/fixed/shopping/rest")


class _PlanDay(BaseModel):
    day: int
    city: str = Field(default="", description="这天在哪个城市；单城市行程留空")
    items: List[_PlanItem]


class _GearSuggestion(BaseModel):
    name: str = Field(description="装备名称")
    qty: int = Field(default=1, ge=1, le=20, description="数量")
    reason: str = Field(default="", description="为什么带")


class _PlanOutput(BaseModel):
    days: List[_PlanDay]
    gear: List[_GearSuggestion] = Field(default_factory=list)


# 不用 response_format / with_structured_output：部分 OpenAI 兼容服务不支持
# json_schema 模式（会直接 400），因此改成"提示词要 JSON + 本地解析 + 一次重试"。
_JSON_SCHEMA_HINT = """只输出一个 JSON 对象，不要任何解释文字，不要 markdown 代码块。
结构如下：
{
  "days": [
    {
      "day": 1,
      "city": "城市名（多城市行程必填，单城市可留空）",
      "items": [
        {"time": "09:00", "place": "地图常用简短地名（如 西溪湿地/杭州东站；出发地站点和休息留空）", "activity": "具体玩法或活动描述", "duration_min": 120, "cost": 0, "indoor": false, "time_slot": "morning", "category": "sight"}
      ]
    }
  ],
  "gear": [
    {"name": "商品品类词", "qty": 1, "reason": "为什么带"}
  ]
}
要求：days 的数量必须等于给定天数；items 至少 3 条；cost 为整数元，免费或不确定写 0；
gear 的 name 必须取自【我们商品库里现有的品类】里出现过的词（如 帐篷、睡袋、羽绒服、T恤、登山鞋）；
目录里没有的品类不要写。也不要写身份证/手机/充电器这类通用物品。"""


_TRAVEL_ONLY_JSON_SCHEMA_HINT = """只输出一个 JSON 对象，不要任何解释文字，不要 markdown 代码块。
结构如下：
{
  "days": [
    {
      "day": 1,
      "city": "城市名（多城市行程必填，单城市可留空）",
      "items": [
        {"time": "09:00", "place": "地图常用简短地名（如 西溪湿地/杭州东站；出发地站点和休息留空）", "activity": "具体玩法或活动描述", "duration_min": 120, "cost": 0, "indoor": false, "time_slot": "morning", "category": "sight"}
      ]
    }
  ]
}
要求：days 的数量必须等于给定天数；items 至少 3 条；cost 为整数元，免费或不确定写 0。"""

_TRAVEL_ONLY_SYSTEM_PROMPT = """你是行程规划师。根据给定事实排一份逐日行程。

要求：
1. 只安排真实可执行的活动，不编造景点、票价或实时信息；
2. 每天 4-6 个安排，包含用餐和休息，活动时间在 08:00-21:00 之间；
3. time 用 HH:MM；duration_min 用分钟；cost 用整数元估算——免费才写 0，有价格但拿不准时按当地一般水平给一个整数，不要因为不确定就写 0；
4. 行程要贴合事实：住宿方式、天气、同行人、预算都要考虑；逐日花费（餐饮/门票/市内交通）合计要贴进【地面可花上限】（若给出）或行程预算，不低于七成、不超出；
4b. **大交通由你估算，并写成当天的一条条目**：去程写在第 1 天、返程写在最后一天、换城市写在换城那天，activity 按实际方式写成"机票/高铁/大巴/轮渡 上海→杭州（2 人）"，cost 写这一趟合计的整数元（含所有人、按常识估价，宁略高不省略）；
4c. **住宿不要写成条目**：系统会按用户给的每晚预算单独列一行，你写进条目就会重复计一遍；每晚预算在【事实】里，按它安排住宿档次即可；
5. 天数必须与给定天数一致；
6. 本次仅规划行程，不需要输出 gear 字段。"""


class _InferredConstraint(BaseModel):
    """模型补充的约束条目。"""

    text: str = Field(description="一句可执行的约束描述，例如：要能洗热水澡")
    key: str = Field(
        default="",
        description=(
            "若属于已知类型请复用：destination/days/people/budget/budget_scope/"
            "gear_budget/lodging/transport/with_kids；否则写 other"
        ),
    )
    hard: bool = Field(default=False, description="是否必须满足；不确定写 false")


class _InferredConstraints(BaseModel):
    constraints: List[_InferredConstraint] = Field(default_factory=list)


class TripGearService:
    """装备协同领域服务：行程生成、天气、记忆、商品检索。"""
    def __init__(
        self,
        model_name: Optional[str] = None,
        memory: Optional[LongTermMemory] = None,
        product_repository: Optional[ProductRepository] = None,
    ):
        self.model_name = model_name
        self.llm = create_llm(model_name)
        self._memory = memory
        self.product_repository = product_repository or ProductRepository()
        self.plan_prompt = ChatPromptTemplate.from_messages([
            ("system", """你是行程规划师。根据给定事实排一份逐日行程。

要求：
1. 只安排真实可执行的活动，不编造景点、票价或实时信息；
2. 每天 4-6 个安排，包含用餐和休息，活动时间在 08:00-21:00 之间；
3. time 用 HH:MM；duration_min 用分钟；cost 用整数元估算——免费才写 0，有价格但拿不准时按当地一般水平给一个整数，不要因为不确定就写 0；
4. 行程要贴合事实：住宿方式、天气、同行人、预算都要考虑；逐日花费（餐饮/门票/市内交通）合计要贴进【地面可花上限】（若给出）或行程预算，不低于七成、不超出；
4b. **大交通由你估算，并写成当天的一条条目**：去程写在第 1 天、返程写在最后一天、换城市写在换城那天，activity 按实际方式写成"机票/高铁/大巴/轮渡 上海→杭州（2 人）"，cost 写这一趟合计的整数元（含所有人、按常识估价，宁略高不省略）；
4c. **住宿不要写成条目**：系统会按用户给的每晚预算单独列一行，你写进条目就会重复计一遍；每晚预算在【事实】里，按它安排住宿档次即可；
5. 天数必须与给定天数一致；
6. 同时给出这次出行的装备建议（gear）：名称、数量、为什么带——**克制推荐、不强塞全套**：
   - 若【事实】里已有“点名购买”，围绕点名商品及强相关搭配/明确天气风险给少量建议（最多 1-3 件），**不要强行塞入日常换洗衣物（如速干短袖/速干长袖/速干长裤等）**；
   - 若无点名购买，再结合天气、场景、常备药品与出行配件合理建议，不要列身份证/手机/充电器；
7. 每条装备建议的 reason 必须写清**具体触发依据与来源**（例如“天气工具：第5天降水 91%，建议晴雨伞”“天气工具：最低 1℃，建议保暖外套”“行程：D3登山安排，建议防滑登山鞋”“用户点名：搭配西装的商务皮鞋”），严禁写空泛理由；
8. 装备只能从下面的商品库目录里选（用户点名购买的商品除外）；目录没有的品类不要硬写；
9. 命名尽量用目录示例里出现过的词（如“商务修身两件套西装”“超轻折叠晴雨两用伞”“出行常备感冒退热药盒”“全球通用多功能转换插头”）；
10. 目录是动态的，以它为准，不要凭常识补充目录外的品类。

{catalog}
"""),
            ("user", "{facts}"),
        ])

    @property
    def memory(self) -> Optional[LongTermMemory]:
        if self._memory is None:
            try:
                self._memory = LongTermMemory()
            except Exception:
                return None
        return self._memory

    async def _plan(
        self,
        facts: TripFacts,
        constraints: List[Constraint],
        *,
        with_gear: bool = True,
        timeout_seconds: float = 75.0,
    ) -> tuple[Itinerary, List[GearItem]]:
        nights = max(0, int(facts.days or 0) - 1)
        intercity, _ = intercity_estimate(facts)
        lodging, _ = lodging_estimate(facts, nights)
        effective_trip_cap = (
            float(facts.trip_cap)
            if facts.trip_cap is not None
            else (float(facts.budget) if facts.budget is not None else None)
        )
        ground_cap = None
        if effective_trip_cap is not None:
            ground_cap = max(0.0, effective_trip_cap - intercity - lodging)
        facts_text = "\n".join(
            [
                f"出发地：{facts.origin or '未指定'}",
                f"目的地：{facts.destination}",
                f"停留天数：{facts.days} 天",
                f"行程城市：{'、'.join(facts.cities) if len(facts.cities) >= 2 else facts.destination or '未指定'}",
                f"人数：{facts.people if facts.people is not None else '未指定（按 1 人计）'}",
                f"预算：{facts.budget if facts.budget is not None else '未指定'}"
                f"（{'含装备' if facts.budget_scope == 'all_in' else '不含装备'}）",
                *(
                    [f"行程预算上限：{facts.trip_cap:g} 元（装备另分 {facts.gear_cap:g} 元）"]
                    if facts.trip_cap is not None
                    else ([f"行程预算上限：{effective_trip_cap:g} 元"] if effective_trip_cap is not None else [])
                ),
                # 这两行是给规划模型看的"钱花在哪"，必须和面板同一口径：
                # 没估算出来就写"未估算"，不能写一个带默认价的假数字。
                *(
                    [f"参考单价：机票约 ¥{FLIGHT_PER_PERSON_LEG:g}/人/段，高铁约 ¥{RAIL_PER_PERSON_LEG:g}/人/段"
                     "（这是给你估价用的参考，不是报价；请按这条线路的常识估，并写进当天条目）"]
                    if facts.origin and facts.destination else []
                ),
                *(
                    [f"住宿：每晚 ¥{facts.lodging_budget:g} 元（{nights} 晚，两人一间，系统会单独列一行）"]
                    if facts.lodging_budget else
                    (["住宿：未给每晚预算（不要编，按 300 上下的普通酒店排）"] if nights else [])
                ),
                *(
                    [f"地面可花上限：{ground_cap:g} 元（= 行程预算上限 − 住宿 − 城际估算）"]
                    if ground_cap is not None else []
                ),
                *(
                    [
                        f"点名购买：{'；'.join(facts.purchase_items)}"
                        "（商品价格由装备模块单独核算，不要把商品购物款写进逐日行程费用；"
                        "若行程里安排逛街/到店，条目费用请写 0）"
                    ]
                    if facts.purchase_items else []
                ),
                f"住宿：{facts.lodging or '未指定'}",
                f"交通：{transport_label(facts.transport) or '未指定'}",
                *(
                    ["大交通：用户自己安排，不要写进逐日条目，也不要估算票价"]
                    if facts.transport == "undecided" else []
                ),
                f"同行儿童：{'有' if facts.with_kids else '无'}",
                f"天气：{facts.weather_summary or '未获取到可验证天气'}",
                "约束：\n" + "\n".join(f"- {item.text}" for item in constraints),
            ]
        )

        messages = (
            self._plan_messages(facts_text)
            if with_gear
            else self._plan_messages_travel_only(facts_text)
        )

        # 两轮：首轮直接要 JSON；失败后把错误回灌，要求只输出 JSON 再试一次。
        # 必须受总时间预算约束，避免拖垮外层图节点。
        deadline = time.monotonic() + max(5.0, float(timeout_seconds))
        last_error = ""
        for attempt in range(2):
            remaining = deadline - time.monotonic()
            if remaining < (10.0 if attempt > 0 else 1.0):
                break
            try:
                hint = (
                    messages
                    if attempt == 0
                    else messages + [
                        HumanMessage(
                            content=(
                                "上一次输出无法解析为要求的 JSON，错误：" + last_error +
                                "。请只输出一个 JSON 对象，不要解释、不要代码块标记。"
                            )
                        )
                    ]
                )
                with timed_span("model.trip_gear_plan") as measurement:
                    response = await asyncio.wait_for(
                        self.llm.ainvoke(hint),
                        timeout=remaining,
                    )
                    measurement.add_attributes(extract_model_usage(response))
                payload = _extract_json(_text_of(response))
                result = _PlanOutput.model_validate(payload)
                itinerary, suggestions = self._from_plan_output(facts, result)
                if itinerary is not None:
                    itinerary = await self._apply_spatial_schedule(facts, itinerary)
                    return itinerary, ([] if not with_gear else suggestions)
                last_error = "days 为空"
            except (ValidationError, ValueError, TypeError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"[:300]
            except asyncio.TimeoutError as exc:
                log_exception("trip_gear.plan.timeout", exc, {"attempt": attempt + 1, "timeout": timeout_seconds})
                return fallback_itinerary(facts), []
            except Exception as exc:  # 网络、鉴权、模型不支持等
                log_exception("trip_gear.plan", exc)
                return fallback_itinerary(facts), []

        log_exception(
            "trip_gear.plan.parse",
            ValueError(last_error or "JSON 解析失败"),
            {"attempts": 2},
        )
        return fallback_itinerary(facts), []

    def _plan_messages(self, facts_text: str) -> List[Any]:
        """拼提示词：只传事实，不再塞全量静态商品目录摘要（选品交由统一选品引擎做开放域检索）。"""
        catalog = "（商品选型由后续统一选品引擎做开放域混合检索，此处仅按行程、天气与活动客观建议可能需要的物品，不局限于特定目录）"
        system = self.plan_prompt.messages[0].prompt.template.replace("{catalog}", catalog)
        human = self.plan_prompt.messages[1].prompt.template.replace("{facts}", facts_text)
        return [
            SystemMessage(content=system),
            SystemMessage(content=_JSON_SCHEMA_HINT),
            HumanMessage(content=human),
        ]

    def _plan_messages_travel_only(self, facts_text: str) -> List[Any]:
        """纯旅行规划精简提示词：不注入商品目录、不要求 gear，降低长行程耗时。"""
        human = self.plan_prompt.messages[1].prompt.template.replace("{facts}", facts_text)
        return [
            SystemMessage(content=_TRAVEL_ONLY_SYSTEM_PROMPT),
            SystemMessage(content=_TRAVEL_ONLY_JSON_SCHEMA_HINT),
            HumanMessage(content=human),
        ]

    @staticmethod
    def _from_plan_output(
        facts: TripFacts,
        result: "_PlanOutput",
    ) -> tuple[Optional[Itinerary], List[GearItem]]:
        assignment = assign_cities(
            max(facts.days or 0, len(result.days)), facts.cities
        )
        days = [
            DayPlan(
                day=day.day,
                # 城市以事实里的分配为准：模型写别的城市（最常见的是把出发地
                # 当成第一站）一律改回 assign_cities 的分法，否则面板标题写广东、
                # 行程前半段却在上海。
                city=(assignment.get(day.day) or day.city or ""),
                items=[
                    ItineraryItem(
                        time=item.time,
                        place=(item.place or "").strip(),
                        activity=item.activity,
                        duration_min=item.duration_min,
                        cost=item.cost,
                        indoor=item.indoor,
                        time_slot=item.time_slot or "anytime",
                        category=item.category or "sight",
                    )
                    for item in day.items
                    if str(item.activity or "").strip()
                ],
                lodging=facts.lodging,
                # 住宿费统一交由下游 apply_estimates 按"两人一间 × (days - 1) 晚"估算，
                # 不在这里按人头预填，否则 apply_estimates 会误判为模型自估而跳过纠偏。
                lodging_cost=0.0,
            )
            for day in result.days
        ]
        days = [day for day in days if day.items]
        if not days:
            return None, []
        suggestions = [
            GearItem(
                name=item.name.strip(),
                qty=max(1, int(item.qty or 1)),
                reason=item.reason or "模型补充",
            )
            for item in result.gear
            if item.name and item.name.strip()
        ]
        return Itinerary(destination=facts.destination, days=days), suggestions

    @staticmethod
    async def _apply_spatial_schedule(facts: TripFacts, itinerary: Itinerary) -> Itinerary:
        """一次成型空间时间排程：0-Key Photon 定位 → 时间容量装箱 + 天气对齐 → 最小通勤耗时排序 → OSRM 通勤。"""
        import os

        if os.environ.get("SMARTLIFE_SPATIAL_SCHEDULE", "1").strip() == "0":
            return itinerary
        try:
            from app.travel_planner.locator import locate_places
            from app.travel_planner.scheduler import PlaceCandidate, schedule_itinerary
            from app.trip_gear.repair import _is_transport_item

            default_city = facts.destination or (facts.cities[0] if facts.cities else "")
            candidates: List[PlaceCandidate] = []
            locate_pairs: List[tuple[str, str]] = []

            for day in itinerary.days:
                city = day.city or default_city
                for item in day.items:
                    is_trans = item.category == "transport" or _is_transport_item(item)
                    act_text = str(item.activity or "")
                    is_meal_or_rest = (
                        item.category in {"meal", "rest"}
                        or any(w in act_text for w in ("早餐", "午餐", "晚餐", "早饭", "午饭", "晚饭", "入住", "退房", "寄存行李", "回房休息", "酒店休息"))
                    )
                    if is_trans:
                        cat = "transport"
                    elif is_meal_or_rest:
                        cat = "meal" if any(w in act_text for w in ("早餐", "午餐", "晚餐", "早饭", "午饭", "晚饭")) else "rest"
                    else:
                        cat = item.category or "sight"

                    # 只有核心游览点（sight/shopping）参与跨天空间装箱；
                    # 大交通、餐食、酒店入住/休息、已订固定活动一律锁在原天，绝不跨天乱跑！
                    pinned = 0 if cat in {"sight", "shopping"} else day.day
                    clean_place = str(item.place or "").strip()
                    cand = PlaceCandidate(
                        name=item.activity,
                        place=clean_place,
                        city=city,
                        duration_min=max(30, int(item.duration_min or 90)),
                        cost=float(item.cost or 0.0),
                        time_slot=item.time_slot or "anytime",
                        indoor=item.indoor,
                        category=cat,
                        pinned_day=pinned,
                        preferred_day=day.day,
                        fixed_time=item.time if pinned else "",
                        lat=item.lat,
                        lng=item.lng,
                    )
                    candidates.append(cand)
                    # 仅对目的地侧地名查定位；排除出发地城市站点（避免跨省拉爆地图视野）
                    origin_name = str(facts.origin or "").strip()
                    if origin_name and origin_name != city and origin_name in clean_place:
                        clean_place = ""
                    query_place = clean_place or (item.activity if cat in {"sight", "shopping"} else "")
                    if query_place and cand.point is None:
                        locate_pairs.append((city, query_place))

            if locate_pairs:
                located = await asyncio.wait_for(locate_places(locate_pairs), timeout=15.0)
                for cand in candidates:
                    origin_name = str(facts.origin or "").strip()
                    clean_p = "" if (origin_name and origin_name != cand.city and origin_name in cand.place) else cand.place
                    query_place = clean_p or (cand.name if cand.category in {"sight", "shopping"} else "")
                    pt = located.get((cand.city, query_place)) if query_place else None
                    if pt is not None:
                        cand.lat = pt.lat
                        cand.lng = pt.lng

            # 从 facts.weather_days 提取逐日降水概率供天气对齐
            day_precip: Dict[int, float] = {}
            day_weather_labels: Dict[int, str] = {}
            for idx, w in enumerate(getattr(facts, "weather_days", None) or [], 1):
                if isinstance(w, dict):
                    if w.get("precip_prob") is not None:
                        day_precip[idx] = float(w["precip_prob"])
                    cond = str(w.get("condition") or "")
                    tmin, tmax = w.get("temp_min"), w.get("temp_max")
                    if cond and tmin is not None and tmax is not None:
                        day_weather_labels[idx] = f"{cond} {tmin:.0f}–{tmax:.0f}°C"

            scheduled = await asyncio.wait_for(
                schedule_itinerary(
                    candidates,
                    facts,
                    day_precip=day_precip,
                    day_weather_labels=day_weather_labels,
                    use_osrm=True,
                ),
                timeout=10.0,
            )
            scheduled.itinerary.intercity_cost = itinerary.intercity_cost
            scheduled.itinerary.estimate_notes = list(itinerary.estimate_notes)
            return scheduled.itinerary
        except Exception as exc:
            log_exception("travel_planner.spatial_schedule", exc)
            return itinerary

    async def _infer_constraints(
        self,
        message: str,
        facts: TripFacts,
        constraints: List[Constraint],
    ) -> List[Dict[str, Any]]:
        """规则优先、模型补充：只找规则没覆盖到的语义约束。"""
        known = "\n".join(f"- {item.text}" for item in constraints) or "（无）"
        messages = [
            SystemMessage(content=(
                "你是出行约束抽取器。规则已经抽出的约束如下，不要重复它们。\n"
                "只找规则漏掉的、对行程或装备有实际影响的信息，例如：\n"
                "- 同行人：带老人、带婴儿、有孕妇\n"
                "- 身体与偏好：不吃海鲜、怕晒、晕车、要能洗热水澡\n"
                "- 行程要求：要宽松不赶路、博物馆优先、不去人多的地方\n"
                "每条写成一句可执行的话，不要编造用户没说的内容。\n"
                "没有就返回空的 constraints 数组。"
            )),
            HumanMessage(content=f"已抽取约束：\n{known}\n\n用户原话：{message}"),
        ]
        try:
            result = await ainvoke_json(self.llm, messages, _InferredConstraints, None)
        except Exception as exc:
            log_exception("trip_gear.infer_constraints", exc)
            return []
        return [item.model_dump() for item in result.constraints]

    async def _select_products(self, entries, facts, remaining):
        """模型挑款（候选已由打分器裁剪）；失败返回空字典，由打分兜底。"""
        from app.trip_gear.select_by_model import choose_products

        return await choose_products(entries, facts, remaining)

    async def _assist_slots(self, message: str, missing) -> Dict[str, Any]:
        """槽位补全兜底（默认关闭，见 app/services/slot_assist.py）。"""
        from app.services.slot_assist import assist_slots

        return await assist_slots(message, missing)

    async def _weather(self, destination: str, date_str: str) -> Optional[Dict[str, Any]]:
        try:
            executor = TravelToolExecutor()
            evidence = await executor.get_weather_evidence(
                destination, date.fromisoformat(date_str)
            )
        except Exception:
            return None
        return evidence if evidence.get("accepted") else None

    async def _weather_forecast(
        self,
        destination: str,
        start_date: str,
        days: int = 1,
    ) -> Optional[Dict[str, Any]]:
        """整段逐日天气；拿不到返回 None，交给单日接口兜底。"""
        try:
            executor = TravelToolExecutor()
            evidence = await executor.get_weather_forecast(
                destination, date.fromisoformat(start_date), days
            )
        except Exception:
            return None
        return evidence if evidence.get("accepted") else None

    @staticmethod
    async def _call_tool(tool, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """调用一个 LangChain 工具；失败返回 None，由上层决定降级。"""
        try:
            result = await tool.ainvoke(dict(payload))
        except Exception:
            return None
        return result if isinstance(result, dict) else None

    async def _air_quality(
        self,
        destination: str,
        start_date: str,
        days: int = 1,
    ) -> Optional[Dict[str, Any]]:
        from app.tools.weather import get_air_quality

        return await self._call_tool(
            get_air_quality,
            {"city": destination, "start_date": start_date, "days": max(1, int(days))},
        )

    async def _exchange_rate(self, base: str, quote: str) -> Optional[Dict[str, Any]]:
        from app.tools.travel_facts import get_exchange_rate

        return await self._call_tool(
            get_exchange_rate, {"base": base, "quote": quote}
        )

    async def _holidays(self, country: str, year: int) -> Optional[Dict[str, Any]]:
        from app.tools.travel_facts import get_public_holidays

        return await self._call_tool(
            get_public_holidays, {"country": country, "year": int(year)}
        )

    async def _purchases(self, user_id: str) -> List[Dict[str, Any]]:
        """历史订单里买过的东西，用于判断"这次还缺不缺"。"""
        from app.retrieval.order_repository import OrderRepository

        return await asyncio.to_thread(OrderRepository().purchased_items, user_id)

    async def _memories(self, user_id: str, query: str) -> List[Dict[str, Any]]:
        memory = self.memory
        if not memory:
            return []
        try:
            return memory.get_cross_scene_memories(user_id, "travel", query=query) or []
        except Exception:
            return []

    def _search(self, query: str = "", limit: int = 5) -> List[Dict[str, Any]]:
        try:
            return self.product_repository.search(query=query, limit=limit)
        except Exception:
            return []

    def _alternatives(
        self,
        subcategory: str = "",
        max_price: Optional[float] = None,
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        """同子品类、价格上限内的候选商品，供修复时降档。"""
        if not subcategory:
            return []
        try:
            return self.product_repository.search(
                query="",
                category=subcategory,
                max_price=max_price,
                limit=limit,
            )
        except Exception:
            return []


