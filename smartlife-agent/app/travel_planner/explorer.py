"""探索模式（Explore Mode）：用户有出行意图与偏好/预算但未定目的地时，不死板弹窗填城市。

全程 0 本地死表：
- 由 LLM 结合全球地理常识 + 预算/天数/出发地/偏好推荐 3 个高匹配候选目的地；
- 支持 `excluded_cities` 实现「换一批」与自然语言追问微调偏好；
- 并发拉取 0-Key Open-Meteo 实时天气，拼出可直接点选进规划的推荐卡片。
"""
from __future__ import annotations

import asyncio
from datetime import date
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from app.llm_json import extract_json_object, message_text
from app.trip_gear.models import TripFacts


class DestinationOption(BaseModel):
    city: str
    highlight: str = ""
    tags: List[str] = Field(default_factory=list)
    reason: str = ""
    transport_hint: str = ""
    estimated_total: float = 0.0
    weather_summary: str = ""
    match_score: int = 90


class ExploreResult(BaseModel):
    options: List[DestinationOption] = Field(default_factory=list)
    excluded_cities: List[str] = Field(default_factory=list)
    summary: str = ""


class _ExploreLLMOutput(BaseModel):
    options: List[DestinationOption] = Field(default_factory=list)


_EXPLORE_SYSTEM_PROMPT = """你是全球旅行目的地顾问。用户还没有定好去哪，请根据他的出发地、天数、预算、同行人和偏好，推荐 3 个最匹配、彼此风格有差异的真实目的地城市。

要求：
1. 绝不局限于固定列表，可覆盖全球任意真实城市，但必须符合用户的天数与预算现实（例如 2-3 天预算 2000 不推荐欧洲长途）；
2. 严禁推荐【已排除城市】里的任何城市；
3. 只输出一个 JSON 对象，不要解释、不要 markdown 代码块，结构如下：
{
  "options": [
    {
      "city": "城市名（单一标准城市名，如 苏州 / 南京 / 清迈）",
      "highlight": "一句话副标题（如 平江路+同里水乡慢游）",
      "tags": ["标签1", "标签2", "标签3"],
      "reason": "结合出发地、天数、预算和偏好的具体推荐理由（40-70字）",
      "transport_hint": "例如：高铁约 30 分钟，往返约 ¥160",
      "estimated_total": 2200,
      "match_score": 95
    }
  ]
}"""


def is_explore_request(user_message: str, facts: TripFacts) -> bool:
    """判定是否应进入探索模式：未指定目的地，且原话带有探索/推荐意图或明确偏好/预算约束。"""
    if facts.destination or facts.cities:
        return False
    text = str(user_message or "")
    explore_markers = (
        "推荐", "去哪", "去哪里", "去哪儿", "还没想好", "没想好", "不知道去哪",
        "换一批", "其他城市", "别的城市", "有什么地方", "适合去",
    )
    if any(m in text for m in explore_markers):
        return True
    # 给了预算或天数+偏好词（如海边/古镇/美食/看雪/避暑），同样直接走探索而非死板追问
    pref_markers = ("海边", "看海", "古镇", "美食", "看雪", "滑雪", "避暑", "亲子", "赏花", "爬山", "徒步", "露营")
    if (facts.budget is not None or facts.days is not None) and any(p in text for p in pref_markers):
        return True
    return False


WeatherLookupFn = Callable[[str, str, int], Any | Awaitable[Any]]


async def _fetch_city_weather(
    city: str,
    start_date: str,
    days: int,
    weather_fn: Optional[WeatherLookupFn] = None,
) -> str:
    try:
        if weather_fn is not None:
            res = weather_fn(city, start_date, days)
            if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                res = await res  # type: ignore[misc]
        else:
            from app.tools.weather import get_weather_forecast

            res = await asyncio.wait_for(
                asyncio.to_thread(
                    get_weather_forecast.invoke,
                    {"city": city, "start_date": start_date, "days": days},
                ),
                timeout=4.5,
            )
        if not isinstance(res, dict):
            return ""
        day_rows = res.get("days") or []
        if not day_rows:
            return str(res.get("summary") or "")
        temps_low = [r.get("temp_min") for r in day_rows if r.get("temp_min") is not None]
        temps_high = [r.get("temp_max") for r in day_rows if r.get("temp_max") is not None]
        conds = [str(r.get("condition") or "") for r in day_rows if r.get("condition")]
        cond_text = " / ".join(dict.fromkeys(conds[:2])) or "天气可用"
        if temps_low and temps_high:
            return f"{cond_text} {min(temps_low):.0f}–{max(temps_high):.0f}°C"
        return cond_text
    except Exception:
        return ""


async def explore_destinations(
    user_message: str,
    facts: TripFacts,
    *,
    llm: Any,
    excluded_cities: Sequence[str] = (),
    weather_fn: Optional[WeatherLookupFn] = None,
    timeout_seconds: float = 20.0,
) -> ExploreResult:
    """生成 3 个全球候选目的地并并发补充 0-Key 实时天气。"""
    excluded = [str(c).strip() for c in excluded_cities if str(c).strip()]
    user_prompt = "\n".join([
        f"用户原话：{user_message}",
        f"出发地：{facts.origin or '未指定'}",
        f"天数：{facts.days or '未指定（默认按 2-3 天参考）'}",
        f"人数：{facts.people if facts.people is not None else '未指定（按 1-2 人参考）'}",
        f"预算：{f'¥{facts.budget:g}' if facts.budget is not None else '未指定'}",
        f"同行儿童：{'有' if facts.with_kids else '无'}",
        f"已排除城市（严禁重复推荐）：{'、'.join(excluded) if excluded else '无'}",
    ])

    options: List[DestinationOption] = []
    try:
        resp = await asyncio.wait_for(
            llm.ainvoke([
                SystemMessage(content=_EXPLORE_SYSTEM_PROMPT),
                HumanMessage(content=user_prompt),
            ]),
            timeout=timeout_seconds,
        )
        payload = extract_json_object(message_text(resp))
        parsed = _ExploreLLMOutput.model_validate(payload)
        excluded_set = set(excluded)
        options = [
            opt for opt in parsed.options
            if opt.city and opt.city.strip() not in excluded_set
        ][:3]
    except Exception:
        options = []

    if options:
        start = facts.start_date or date.today().isoformat()
        span = max(1, min(7, int(facts.days or 3)))
        weathers = await asyncio.gather(
            *(_fetch_city_weather(opt.city, start, span, weather_fn=weather_fn) for opt in options)
        )
        for opt, w in zip(options, weathers):
            if w:
                opt.weather_summary = w

    summary_lines = []
    for idx, opt in enumerate(options, 1):
        w_part = f" · {opt.weather_summary}" if opt.weather_summary else ""
        cost_part = f" · 预估 ¥{opt.estimated_total:,.0f}" if opt.estimated_total else ""
        summary_lines.append(
            f"{idx}. **{opt.city}**（{opt.highlight or '精选推荐'}）{w_part}{cost_part} — {opt.reason}"
        )
    summary = (
        "为你筛选了 3 个匹配的目的地（点选任意城市即可直接生成空间顺路行程；都不满意可以说“换一批”或补充偏好）：\n"
        + "\n".join(summary_lines)
        if summary_lines
        else "暂时没有生成合适的候选目的地，请直接告诉我你想去的城市或补充一下预算/天数偏好。"
    )
    return ExploreResult(
        options=options,
        excluded_cities=list(dict.fromkeys([*excluded, *(opt.city for opt in options)])),
        summary=summary,
    )
