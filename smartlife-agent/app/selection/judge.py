"""选品引擎节点 5：终审与三态分级（1 次打包 LLM 调用 + 代码硬兜底）。

三态口径：
- `exact`：核心品类、关键物理属性（颜色/材质/领型/温标等）与风格均精准匹配；
- `substitute`：品类接近但存在客观差异（如要立领但此款为翻领，或组合替代套装），`difference_note` 必填；
- `no_match`：候选与用户需求核心品类/风格明显不符（如要汉服/洛丽塔/单板护具但候选全是普通外套/冲锋衣），
  `selected_product_id` 必须为 `None`，`external_advice` 必填。

代码级硬兜底：
1. `selected_product_id` 必须出现在对应 need 的 Top 5 候选中，否则强制降级为 `no_match`；
2. 同一商品不重复分配给两个不同需求；
3. 互斥组（同 `group_id`、不同 `option_id`）按 `exact` 命中数与预算择优，丢弃落选方案；
4. 终审 LLM 异常/超时时，基于 `vector_score` / `fts_rank` 阈值保守降级（宁缺毋滥，绝不瞎塞）。
"""
from __future__ import annotations

import json
import logging
import os
import re
from collections import defaultdict
from typing import Any, Callable, Dict, List, Optional, Tuple

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI

from app.config import _get_effective_small, create_llm
from app.selection.models import CandidateItem, ItemDecision, ItemNeed, QueryPlan

logger = logging.getLogger("smartlife")

_JUDGE_SYSTEM_PROMPT = """你是一位极其诚实、严谨的电商选品终审裁判。
你会收到用户的需求拆解清单（`needs`），以及每个需求经检索精排后得到的最多 5 条站内候选商品。
请你一次性完成全部需求的终审，并对每一项给出严格三态分级：

1. **严格诚实，鼓励判 `no_match`**：
   - 如果 5 个候选在**核心品类、风格定位或关键属性**上与需求明显不符（例如用户要汉服/马面裙、哥特洛丽塔裙、单板滑雪护具，但候选全是普通裙子/冲锋衣/运动护具），**必须**判 `match_status: "no_match"`、`selected_product_id: null`，并在 `external_advice` 中写出具体的站外选购建议（材质、版型、关键参数、搜索词）。
   - 绝对禁止为了凑数把不相关商品判成 `exact` 或 `substitute`！
2. **`substitute`（近似/替代款）必须说清客观差异**：
   - 当核心品类正确，但某项非致命属性略有偏差（例如要立领风衣但候选是翻领风衣；要黑色毛衣但只有深灰；要小香风粗花呢短外套但候选是普通羊毛短外套）时，判 `match_status: "substitute"`，并在 `difference_note` 中用一句话直白说明差异。
3. **`exact`（精准命中）**：
   - 核心品类、关键物理特征（颜色/领型/材质/温标等）均贴合需求时判 `exact`，`match_reason` 写出命中依据。
4. **互斥方案组择优（`group_id` + `option_id`）**：
   - 若多个需求共享同一个 `group_id` 且有不同的 `option_id`（如 `onepiece` 连衣裙 vs `combo` 外套+半身裙），只需保留在站内匹配更好（优先 `exact` 且符合预算）的那一个 `option_id`，在 JSON 的 `selected_options` 中指明 `{group_id: option_id}`；落选方案的 `need_id` 仍可简单给出判定或留空，系统会自动过滤。
5. **预算与不重复**：
   - 若提供了总预算，尽量使总价不超预算；同一 `product_id` 不能重复分配给两个不同需求。
   - `selected_product_id` 必须严格取自该需求对应的候选列表中的 `id`！

只输出合法 JSON，格式如下：
{
  "selected_options": {"outfit_1": "combo"},
  "decisions": [
    {
      "need_id": "need_1",
      "match_status": "exact" | "substitute" | "no_match",
      "selected_product_id": 123 或 null,
      "match_reason": "命中依据（<=40字）",
      "difference_note": "substitute 时必填，说明客观差异",
      "external_advice": "no_match 时必填，给出站外选购参数/面料/搜索词建议"
    }
  ]
}"""

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def _create_judge_llm() -> ChatOpenAI:
    eff = _get_effective_small()
    try:
        timeout = max(5.0, float(os.environ.get("SMARTLIFE_SELECTION_JUDGE_TIMEOUT", "450")))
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


def _compact_candidate(c: CandidateItem) -> Dict[str, Any]:
    return {
        "id": c.product_id,
        "name": c.name,
        "brand": c.brand,
        "price": c.price,
        "category": f"{c.category}/{c.subcategory}",
        "specs": c.specs,
        "description": c.description[:80],
        "retrieval_tier": c.retrieval_tier,
    }


def _default_external_advice(need: ItemNeed) -> str:
    queries = " / ".join(need.exact_queries[:2])
    specs_hint = "、".join(f"{k}:{v}" for k, v in (need.must_specs or {}).items())
    extra = f"，重点核对参数（{specs_hint}）" if specs_hint else ""
    return f"建议在站外平台搜索「{queries}」{extra}，优先关注面料质感、尺码评价与发货时效。"


def _fallback_decision_for_need(
    need: ItemNeed,
    candidates: List[CandidateItem],
    used_ids: set[int],
) -> ItemDecision:
    available = [c for c in candidates if c.product_id not in used_ids]
    if not available:
        return ItemDecision(
            need_id=need.need_id,
            need_name=need.name,
            match_status="no_match",
            selected_product_id=None,
            selected_product=None,
            match_reason="站内暂无满足条件的在售商品",
            external_advice=_default_external_advice(need),
            group_id=need.group_id,
            option_id=need.option_id,
            priority=need.priority,
            qty=need.qty,
            reason=need.reason,
        )

    top = available[0]
    vscore = top.vector_score if top.vector_score is not None else 0.0
    # 宁缺毋滥：只有字面精准命中或高向量相似度才兜底选出
    name_overlap = any(tok in top.name for tok in re.split(r"[\s,，/]+", need.name) if len(tok) >= 2)
    if (top.fts_rank is not None and top.fts_rank <= 5 and name_overlap) or vscore >= 0.72:
        status = "exact" if top.retrieval_tier == "exact" and name_overlap else "substitute"
        used_ids.add(top.product_id)
        return ItemDecision(
            need_id=need.need_id,
            need_name=need.name,
            match_status=status,  # type: ignore[arg-type]
            selected_product_id=top.product_id,
            selected_product=top.to_product_dict(),
            match_reason=f"按多路混合检索 Top1 匹配（{top.brand} {top.name}）",
            difference_note="模型终审降级：请核对领型/颜色/细节与期望是否完全一致" if status == "substitute" else "",
            group_id=need.group_id,
            option_id=need.option_id,
            priority=need.priority,
            qty=need.qty,
            reason=need.reason,
        )
    if vscore >= 0.60 or (top.fts_rank is not None and top.fts_rank <= 8):
        used_ids.add(top.product_id)
        return ItemDecision(
            need_id=need.need_id,
            need_name=need.name,
            match_status="substitute",
            selected_product_id=top.product_id,
            selected_product=top.to_product_dict(),
            match_reason="站内近似款候选",
            difference_note="此为近似替代款，部分细节/属性可能与期望存在差异",
            group_id=need.group_id,
            option_id=need.option_id,
            priority=need.priority,
            qty=need.qty,
            reason=need.reason,
        )
    return ItemDecision(
        need_id=need.need_id,
        need_name=need.name,
        match_status="no_match",
        selected_product_id=None,
        selected_product=None,
        match_reason="站内候选与需求匹配度不足，不强行凑单",
        external_advice=_default_external_advice(need),
        group_id=need.group_id,
        option_id=need.option_id,
        priority=need.priority,
        qty=need.qty,
        reason=need.reason,
    )


def _resolve_mutually_exclusive_groups(
    decisions: List[ItemDecision],
    llm_selected_options: Dict[str, str],
    budget: Optional[float],
) -> List[ItemDecision]:
    """同一 group_id 下若有多个 option_id，择优保留一组，丢弃其余组。"""
    groups: Dict[str, Dict[str, List[ItemDecision]]] = defaultdict(lambda: defaultdict(list))
    for d in decisions:
        if d.group_id and d.option_id:
            groups[d.group_id][d.option_id].append(d)

    winning_options: Dict[str, str] = {}
    for gid, opt_map in groups.items():
        if len(opt_map) <= 1:
            winning_options[gid] = next(iter(opt_map.keys()))
            continue

        def _score_option(opt_id: str, items: List[ItemDecision]) -> Tuple[int, int, int, float]:
            exact_cnt = sum(1 for x in items if x.match_status == "exact")
            matched_cnt = sum(1 for x in items if x.match_status != "no_match")
            total_price = sum(
                float((x.selected_product or {}).get("price", 0.0)) * x.qty
                for x in items
                if x.selected_product
            )
            within_budget = 1 if (budget is None or total_price <= budget) else 0
            llm_pref = 1 if llm_selected_options.get(gid) == opt_id else 0
            # 优先全部命中且在预算内，其次 exact 数、llm 偏好、更低总价
            return (within_budget if matched_cnt > 0 else 0, exact_cnt, matched_cnt * 2 + llm_pref, -total_price)

        best_opt = max(opt_map.keys(), key=lambda oid: _score_option(oid, opt_map[oid]))
        winning_options[gid] = best_opt

    filtered: List[ItemDecision] = []
    for d in decisions:
        if d.group_id and d.option_id and d.group_id in winning_options:
            if d.option_id != winning_options[d.group_id]:
                continue
        filtered.append(d)
    return filtered


def _apply_budget_guardrail(
    decisions: List[ItemDecision],
    candidates_by_need: Dict[str, List[CandidateItem]],
    budget: Optional[float],
) -> List[ItemDecision]:
    """若总价超过预算，在不丢弃 user_requested 的前提下优先对 optional 项降档。"""
    if budget is None or budget <= 0:
        return decisions

    def _total() -> float:
        return sum(
            float((d.selected_product or {}).get("price", 0.0)) * d.qty
            for d in decisions
            if d.selected_product is not None
        )

    if _total() <= budget:
        return decisions

    used_ids = {d.selected_product_id for d in decisions if d.selected_product_id is not None}
    # 优先对非 user_requested 项尝试同候选内更便宜的替代款
    for priority_order in ("optional", "required", "user_requested"):
        if _total() <= budget:
            break
        for d in decisions:
            if _total() <= budget:
                break
            if d.priority != priority_order or d.selected_product is None:
                continue
            cur_price = float(d.selected_product.get("price", 0.0))
            cands = candidates_by_need.get(d.need_id) or []
            cheaper = [
                c
                for c in cands
                if c.price < cur_price and (c.product_id not in used_ids or c.product_id == d.selected_product_id)
            ]
            if cheaper:
                cheaper.sort(key=lambda c: (c.price, -(c.rerank_score or 0.0)))
                pick = cheaper[0]
                if d.selected_product_id is not None:
                    used_ids.discard(d.selected_product_id)
                used_ids.add(pick.product_id)
                d.selected_product_id = pick.product_id
                d.selected_product = pick.to_product_dict()
                if d.match_status == "exact":
                    d.match_status = "substitute"
                    d.difference_note = d.difference_note or f"为贴合预算 ¥{budget:.0f}，已切换为同候选中更平价款式"
    return decisions


def _post_validate_decisions(
    plan: QueryPlan,
    raw_decisions: List[Dict[str, Any]],
    candidates_by_need: Dict[str, List[CandidateItem]],
    llm_selected_options: Dict[str, str],
    budget: Optional[float],
) -> List[ItemDecision]:
    raw_by_need = {
        str(item.get("need_id") or ""): item
        for item in raw_decisions
        if isinstance(item, dict) and item.get("need_id")
    }
    used_ids: set[int] = set()
    validated: List[ItemDecision] = []

    for need in plan.needs:
        cands = candidates_by_need.get(need.need_id) or []
        cand_by_id = {c.product_id: c for c in cands}
        raw = raw_by_need.get(need.need_id)

        if raw is None:
            validated.append(_fallback_decision_for_need(need, cands, used_ids))
            continue

        status = str(raw.get("match_status") or "no_match").strip().lower()
        if status not in {"exact", "substitute", "no_match"}:
            status = "no_match"

        pid_raw = raw.get("selected_product_id")
        pid: Optional[int] = None
        if pid_raw is not None:
            try:
                pid = int(pid_raw)
            except (TypeError, ValueError):
                pid = None

        match_reason = str(raw.get("match_reason") or "").strip()
        diff_note = str(raw.get("difference_note") or "").strip()
        ext_advice = str(raw.get("external_advice") or "").strip()

        # 硬校验：防幻觉 + 防重复占用
        if status == "no_match" or pid is None or pid not in cand_by_id or pid in used_ids:
            if status != "no_match" and pid in used_ids:
                # 同一商品被别项占用，尝试同组剩余候选或回落 no_match
                alt = next((c for c in cands if c.product_id not in used_ids), None)
                if alt is not None:
                    pid = alt.product_id
                    status = "substitute"
                    diff_note = diff_note or "首选款已分配给其他需求，自动切换为候选次优款"
                else:
                    status = "no_match"
                    pid = None
            else:
                status = "no_match"
                pid = None

        if status == "no_match":
            validated.append(
                ItemDecision(
                    need_id=need.need_id,
                    need_name=need.name,
                    match_status="no_match",
                    selected_product_id=None,
                    selected_product=None,
                    match_reason=match_reason or "本店暂无同款",
                    difference_note="",
                    external_advice=ext_advice or _default_external_advice(need),
                    group_id=need.group_id,
                    option_id=need.option_id,
                    priority=need.priority,
                    qty=need.qty,
                    reason=need.reason,
                )
            )
            continue

        chosen = cand_by_id[pid]  # type: ignore[index]
        used_ids.add(chosen.product_id)
        if status == "substitute" and not diff_note:
            diff_note = "此款为站内近似替代款，部分款式/细节与原始描述略有差异"
        validated.append(
            ItemDecision(
                need_id=need.need_id,
                need_name=need.name,
                match_status=status,  # type: ignore[arg-type]
                selected_product_id=chosen.product_id,
                selected_product=chosen.to_product_dict(),
                match_reason=match_reason or f"匹配度高（{chosen.brand} {chosen.name}）",
                difference_note=diff_note if status == "substitute" else "",
                external_advice="",
                group_id=need.group_id,
                option_id=need.option_id,
                priority=need.priority,
                qty=need.qty,
                reason=need.reason,
            )
        )

    resolved = _resolve_mutually_exclusive_groups(validated, llm_selected_options, budget)
    return _apply_budget_guardrail(resolved, candidates_by_need, budget)


async def judge_candidates(
    plan: QueryPlan,
    candidates_by_need: Dict[str, List[CandidateItem]],
    *,
    budget: Optional[float] = None,
    llm_factory: Optional[Callable[[], Any]] = None,
) -> List[ItemDecision]:
    """执行 1 次打包 LLM 终审 + 代码级防幻觉与预算兜底。"""
    if not plan.needs:
        return []

    effective_budget = budget if budget is not None else plan.total_budget
    payload = {
        "styling_plan_summary": plan.styling_plan_summary,
        "total_budget": effective_budget,
        "items": [
            {
                "need_id": n.need_id,
                "name": n.name,
                "group_id": n.group_id,
                "option_id": n.option_id,
                "priority": n.priority,
                "qty": n.qty,
                "must_specs": n.must_specs,
                "style_notes": n.style_notes,
                "exact_queries": n.exact_queries,
                "candidates": [_compact_candidate(c) for c in (candidates_by_need.get(n.need_id) or [])],
            }
            for n in plan.needs
        ],
    }

    try:
        llm = llm_factory() if llm_factory else _create_judge_llm()
        resp = await llm.ainvoke(
            [
                SystemMessage(content=_JUDGE_SYSTEM_PROMPT),
                HumanMessage(content=json.dumps(payload, ensure_ascii=False)),
            ]
        )
        content = getattr(resp, "content", str(resp))
        parsed = _extract_json_object(content)
        if parsed and isinstance(parsed.get("decisions"), list):
            sel_opts = parsed.get("selected_options")
            if not isinstance(sel_opts, dict):
                sel_opts = {}
            return _post_validate_decisions(
                plan,
                parsed["decisions"],
                candidates_by_need,
                {str(k): str(v) for k, v in sel_opts.items()},
                effective_budget,
            )
        logger.warning("Judge LLM 输出无法解析为合法 JSON，启用保守降级")
    except Exception as exc:
        logger.warning("Judge LLM 调用失败，启用保守降级: %s", exc)

    used_ids: set[int] = set()
    fallback = [_fallback_decision_for_need(n, candidates_by_need.get(n.need_id) or [], used_ids) for n in plan.needs]
    resolved = _resolve_mutually_exclusive_groups(fallback, {}, effective_budget)
    return _apply_budget_guardrail(resolved, candidates_by_need, effective_budget)
