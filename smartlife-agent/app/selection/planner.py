"""选品引擎节点 1：Query Planner（1 次 LLM 调用，开放域概念 → 客观物理特征多路查询）。

核心约束：
1. 绝不向 prompt 塞商品目录摘要：Planner 只懂人类世界和客观物理属性；
2. 两层分离：先写 styling_plan_summary（不受库存局限的专业穿搭/装备方案），再拆 needs；
3. 套装互斥方案：遇到“一套法式小香风”等套装请求，拆出同 group_id 的互斥方案
   （如 option_id="onepiece" 连衣裙 vs option_id="combo" 短外套+半身裙）；
4. 概念→物理特征翻译：将抽象风格词翻译成材质/颜色/领型/版型/细节等客观物理检索词；
5. 人群门禁：未提儿童且上下文无同行儿童时，audience 绝不放开 kids。
"""
from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Callable, Dict, List, Optional

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI

from app.config import _get_effective_small, create_llm
from app.selection.models import HardFilters, ItemNeed, QueryPlan

logger = logging.getLogger("smartlife")

_PLANNER_SYSTEM_PROMPT = """你是一位资深的穿搭顾问与出行装备规划专家（Query Planner）。
你的任务是把用户的自然语言需求（可能包含抽象风格词、活动场景、套装需求或具体单品）拆解为结构化的采购需求清单，并将抽象概念实时翻译为**客观物理属性**的检索词。

必须严格遵守以下规则：
1. **两层分离**：
   - 先在 `styling_plan_summary` 中给出专业、完整的整体穿搭/装备建议（2–4 句，不受任何商品库限制）。
   - 再在 `needs` 中拆解具体需求项（1–12 项）。
2. **套装与互斥方案**：
   - 当用户要“一套穿搭/一套风格衣服”（如“一套法式小香风”“一套音乐节穿搭”）时，可以提供同一 `group_id`（如 `"outfit_1"`）下的两种互斥方案：
     - `option_id: "onepiece"`（如粗花呢连衣裙，1 件）
     - `option_id: "combo"`（如粗花呢圆领短外套 + 高腰半身裙，2 件）
   - 若用户点名具体单品（如“黑色毛衣”“立领风衣”），不需要拆互斥组，`group_id` 和 `option_id` 留 null。
3. **概念 → 客观物理特征翻译（核心）**：
   - 商品库只记录品牌、品名、材质、颜色、领型、版型、细节、数值规格，**没有**流行风格标签。
   - `exact_queries`（1–2 条）：最贴合用户核心要求的客观物理短语。例如：
     - “法式小香风短外套” → `["粗花呢 圆领 短外套 珍珠扣", "编织 毛呢 短外套"]`
     - “立领风衣” → `["立领 风衣 长款", "立领 防风外套"]`
     - “黑色毛衣” → `["黑色 羊毛 毛衣", "黑色 针织 毛衣"]`
     - “零下10度露营睡袋” → `["羽绒 睡袋 -10℃", "高寒 保暖 睡袋"]`
   - `relaxed_queries`（0–2 条）：当精准特征缺货时的客观近似替代短语。例如：
     - 立领风衣 → `["翻领 长款 风衣", "防风 中长款 风衣"]`
     - 粗花呢短外套 → `["羊毛 短款 外套", "毛呢 短夹克"]`
4. **人群门禁（硬规则）**：
   - 除非用户明确提到儿童/小孩/亲子，或上下文注明 `with_kids=true`，否则 `hard_filters.audience` **绝对不能**是 `"kids"`！
   - 女装/裙装/女士穿搭填 `"adult_female"`；男装/男士填 `"adult_male"`；通用装备/配件/未指定性别填 `"adult_unisex"`。
5. **通用物理红线（`must_specs`，仅在确有法规/安全/容量硬门槛时填写，普通场景一律留空 `{}`）**：
   - 可用数值边界键名（后缀 `_max` 表示商品实际值必须 ≤ 红线，`_min` 表示必须 ≥ 红线）：
     - `wh_max`：电池瓦时上限（如坐飞机随身充电宝 `100`；不坐飞机不填）
     - `cabin_size_inch_max`：登机箱尺寸上限（如不托运随身登机 `20`）
     - `comfort_temp_c_max`：睡袋/保暖温标上限（如户外过夜 `最低温 - 5`）
     - `r_value_min`：防潮垫保温热阻下限（如低温过夜 `2.0`）
     - `capacity_persons_min`：帐篷容纳人数下限（如多人过夜填人数；白天遮阳可不填）
     - `volume_l_min`：背包容量下限（如多日负重徒步 `30`）
     - `load_kg_min`：折叠凳/椅承重下限（如 `100`）
     - `waterproof_mm_min`：静水压防水下限（如暴雨户外过夜 `3000`）
     - `lumen_min`：头灯/手电亮度下限（如夜间户外 `200`）
     - `weight_g_max`：轻量化重量上限（克）
   - 若无物理/法规硬门槛（如日常买毛衣、小香风、自驾/室内用充电宝、公园遮阳），`must_specs` 留空 `{}`，不要硬填。
6. **已有物品扣除**：
   - 若上下文提供 `owned_items`（用户已有物品），不要再把同一物品列入 `needs`。
7. **只输出合法 JSON**，不要输出 Markdown 代码块以外的多余解释。JSON 结构：
{
  "styling_plan_summary": "整体穿搭/装备方案说明...",
  "total_budget": null 或数字,
  "needs": [
    {
      "need_id": "need_1",
      "name": "需求展示名（如 粗花呢短外套 / 黑色羊毛毛衣）",
      "group_id": null,
      "option_id": null,
      "priority": "user_requested" | "required" | "optional",
      "qty": 1,
      "hard_filters": {
        "audience": "adult_female" | "adult_male" | "adult_unisex" | "kids" | "any",
        "in_stock": true,
        "max_price": null,
        "min_price": null,
        "category_hints": []
      },
      "must_specs": {},
      "style_notes": "风格或场景说明",
      "exact_queries": ["精确物理词1", "精确物理词2"],
      "relaxed_queries": ["放宽近似词1"],
      "reason": "为什么需要这件"
    }
  ]
}"""

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
_BUDGET_RE = re.compile(r"(?:预算|不超过|以内|封顶|最多)[^\d]{0,4}(\d+(?:\.\d+)?)")
_PRICE_UNIT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:元|块|rmb|RMB)")
_KIDS_WORDS = ("儿童", "小孩", "孩子", "宝宝", "童装", "亲子")
_FEMALE_WORDS = ("女", "裙", "小香风", "连衣裙", "半身裙", "高跟", "玛丽珍", "闺蜜", "女友", "妈妈")
_MALE_WORDS = ("男", "男士", "西装", "中山装", "领带", "男友", "爸爸")


def _create_planner_llm() -> ChatOpenAI:
    eff = _get_effective_small()
    try:
        timeout = max(5.0, float(os.environ.get("SMARTLIFE_SELECTION_PLANNER_TIMEOUT", "450")))
    except ValueError:
        timeout = 450.0
    if eff.get("api_key") and eff.get("model"):
        kwargs: Dict[str, Any] = {
            "model": eff["model"],
            "temperature": 0,
            "max_tokens": 1800,
            "api_key": eff["api_key"],
            "timeout": timeout,
            "max_retries": 0,
        }
        if eff.get("base_url"):
            kwargs["base_url"] = eff["base_url"]
        return ChatOpenAI(**kwargs)
    return create_llm(temperature=0, max_tokens=1800)


def _extract_json_object(text: str) -> Optional[Dict[str, Any]]:
    raw = str(text or "").strip()
    if not raw:
        return None
    m = _JSON_BLOCK_RE.search(raw)
    if m:
        raw = m.group(1).strip()
    try:
        loaded = json.loads(raw)
        if isinstance(loaded, dict):
            return loaded
    except ValueError:
        pass
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        try:
            loaded = json.loads(raw[start : end + 1])
            if isinstance(loaded, dict):
                return loaded
        except ValueError:
            pass
    return None


def _detect_audience(text: str, with_kids: bool = False) -> str:
    if with_kids or any(w in text for w in _KIDS_WORDS):
        return "kids" if any(w in text for w in ("童装", "给孩子", "给小孩", "儿童")) else "adult_unisex"
    if any(w in text for w in _FEMALE_WORDS):
        return "adult_female"
    if any(w in text for w in _MALE_WORDS):
        return "adult_male"
    return "adult_unisex"


def _extract_budget(text: str, context: Optional[Dict[str, Any]]) -> Optional[float]:
    if context and context.get("budget") is not None:
        try:
            return float(context["budget"])
        except (TypeError, ValueError):
            pass
    m = _BUDGET_RE.search(text)
    if m:
        return float(m.group(1))
    m2 = _PRICE_UNIT_RE.search(text)
    if m2:
        return float(m2.group(1))
    return None


def _enforce_audience_gate(plan: QueryPlan, user_message: str, context: Optional[Dict[str, Any]]) -> QueryPlan:
    with_kids = bool((context or {}).get("with_kids"))
    mentions_kids = any(w in user_message for w in _KIDS_WORDS)
    if with_kids or mentions_kids:
        return plan
    for need in plan.needs:
        if need.hard_filters.audience in {"kids", "any"}:
            need.hard_filters.audience = "adult_unisex"
    return plan


def fallback_query_plan(
    user_message: str,
    context: Optional[Dict[str, Any]] = None,
) -> QueryPlan:
    """LLM 不可用或超时时的确定性兜底计划。"""
    text = str(user_message or "").strip()
    ctx = context or {}
    with_kids = bool(ctx.get("with_kids"))
    budget = _extract_budget(text, ctx)
    audience = _detect_audience(text, with_kids=with_kids)

    # 清理常见口语前缀作为检索短语
    cleaned = re.sub(r"^(?:我想要|我想买|帮我找|帮我挑|需要一套|想要一套|想买|想要|需要|推荐|找一下|买一件|买一套)\s*", "", text)
    cleaned = re.sub(r"[，,。！？!?\s]*预算.*$", "", cleaned).strip() or text

    need = ItemNeed(
        need_id="need_1",
        name=cleaned[:24] or "目标商品",
        priority="user_requested",
        qty=1,
        hard_filters=HardFilters(
            audience=audience,  # type: ignore[arg-type]
            in_stock=True,
            max_price=budget,
        ),
        style_notes=text[:60],
        exact_queries=[cleaned[:32] or text[:32]],
        relaxed_queries=[],
        reason="根据用户原话直接提取需求（兜底模式）",
    )
    return QueryPlan(
        styling_plan_summary=f"围绕「{cleaned[:30]}」为你筛选最匹配的在售商品，并标注匹配度与选购建议。",
        needs=[need],
        total_budget=budget,
    )


def _normalize_plan_payload(
    payload: Dict[str, Any],
    user_message: str,
    context: Optional[Dict[str, Any]],
) -> QueryPlan:
    raw_needs = payload.get("needs")
    if not isinstance(raw_needs, list) or not raw_needs:
        return fallback_query_plan(user_message, context)

    normalized_needs: List[ItemNeed] = []
    for idx, item in enumerate(raw_needs[:12], start=1):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        exact_q = [str(q).strip() for q in (item.get("exact_queries") or []) if str(q).strip()][:2]
        if not exact_q:
            exact_q = [name]
        relaxed_q = [str(q).strip() for q in (item.get("relaxed_queries") or []) if str(q).strip()][:2]

        hf_raw = item.get("hard_filters") if isinstance(item.get("hard_filters"), dict) else {}
        aud = str(hf_raw.get("audience") or "adult_unisex")
        if aud not in {"adult_female", "adult_male", "adult_unisex", "kids", "any"}:
            aud = "adult_unisex"
        hf = HardFilters(
            audience=aud,  # type: ignore[arg-type]
            in_stock=bool(hf_raw.get("in_stock", True)),
            max_price=hf_raw.get("max_price"),
            min_price=hf_raw.get("min_price"),
            category_hints=[str(c) for c in (hf_raw.get("category_hints") or []) if str(c).strip()],
        )

        priority = str(item.get("priority") or "user_requested")
        if priority not in {"user_requested", "required", "optional"}:
            priority = "user_requested"

        qty = 1
        try:
            qty = max(1, int(item.get("qty") or 1))
        except (TypeError, ValueError):
            qty = 1

        normalized_needs.append(
            ItemNeed(
                need_id=str(item.get("need_id") or f"need_{idx}"),
                name=name,
                group_id=(str(item["group_id"]).strip() or None) if item.get("group_id") else None,
                option_id=(str(item["option_id"]).strip() or None) if item.get("option_id") else None,
                priority=priority,  # type: ignore[arg-type]
                qty=qty,
                hard_filters=hf,
                must_specs=item.get("must_specs") if isinstance(item.get("must_specs"), dict) else {},
                style_notes=str(item.get("style_notes") or ""),
                exact_queries=exact_q,
                relaxed_queries=relaxed_q,
                reason=str(item.get("reason") or ""),
            )
        )

    if not normalized_needs:
        return fallback_query_plan(user_message, context)

    summary = str(payload.get("styling_plan_summary") or "").strip()
    if not summary:
        summary = f"围绕你的需求共拆解 {len(normalized_needs)} 项建议单品，下面优先匹配站内同款与近似款。"

    budget = payload.get("total_budget")
    if budget is None:
        budget = _extract_budget(user_message, context)
    else:
        try:
            budget = float(budget)
        except (TypeError, ValueError):
            budget = _extract_budget(user_message, context)

    plan = QueryPlan(
        styling_plan_summary=summary,
        needs=normalized_needs,
        total_budget=budget,
    )
    return _enforce_audience_gate(plan, user_message, context)


def _build_user_prompt(user_message: str, context: Optional[Dict[str, Any]]) -> str:
    parts = [f"用户原话：{user_message}"]
    if context:
        ctx_lines = []
        for key, label in (
            ("destination", "目的地"),
            ("days", "天数"),
            ("people", "人数"),
            ("weather_summary", "天气概况"),
            ("activities", "活动摘要"),
            ("budget", "总预算/装备预算"),
            ("with_kids", "是否同行儿童"),
            ("owned_items", "用户已有物品（不要重复推荐）"),
            ("requested_items", "明确点名需求"),
        ):
            val = context.get(key)
            if val not in (None, "", [], False):
                ctx_lines.append(f"- {label}：{val}")
        if ctx_lines:
            parts.append("场景上下文：\n" + "\n".join(ctx_lines))
    return "\n\n".join(parts)


async def plan_query(
    user_message: str,
    context: Optional[Dict[str, Any]] = None,
    *,
    llm_factory: Optional[Callable[[], Any]] = None,
) -> QueryPlan:
    """执行 1 次 LLM 调用，输出固定 Schema 的 QueryPlan。"""
    prompt = _build_user_prompt(user_message, context)
    try:
        llm = llm_factory() if llm_factory else _create_planner_llm()
        resp = await llm.ainvoke(
            [
                SystemMessage(content=_PLANNER_SYSTEM_PROMPT),
                HumanMessage(content=prompt),
            ]
        )
        content = getattr(resp, "content", str(resp))
        payload = _extract_json_object(content)
        if payload:
            return _normalize_plan_payload(payload, user_message, context)
        logger.warning("QueryPlanner 输出无法解析为 JSON，启用确定性兜底")
    except Exception as exc:
        logger.warning("QueryPlanner 调用失败，启用确定性兜底: %s", exc)
    return fallback_query_plan(user_message, context)
