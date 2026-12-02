"""统一选品引擎主入口（`app/selection/engine.py`）。

串联 5 步漏斗：
  Query Planner（1 次 LLM）
    → 4 级混合召回（Vector Top20 + FTS5 Top20 + 自动放宽 → RRF Top15 → Rerank Top5）
    → 终审三态分级（1 次打包 LLM：exact / substitute / no_match）
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from app.retrieval.reranker import CrossEncoderReranker
from app.selection.judge import judge_candidates
from app.selection.models import ItemDecision, QueryPlan, SelectionResult
from app.selection.planner import plan_query
from app.selection.product_index import ProductVectorIndex
from app.selection.retriever import HybridProductRetriever


class SelectionEngine:
    """全系统唯一的开放域选品引擎（纯购物与出行装备共用）。"""

    def __init__(
        self,
        *,
        db_path: Optional[str | Path] = None,
        vector_index: Optional[ProductVectorIndex] = None,
        reranker: Optional[CrossEncoderReranker] = None,
        embeddings: Any = None,
        planner_llm_factory: Optional[Callable[[], Any]] = None,
        judge_llm_factory: Optional[Callable[[], Any]] = None,
    ) -> None:
        self.retriever = HybridProductRetriever(
            db_path=db_path,
            vector_index=vector_index,
            reranker=reranker,
            embeddings=embeddings,
        )
        self._planner_llm_factory = planner_llm_factory
        self._judge_llm_factory = judge_llm_factory

    async def select_for_plan(
        self,
        plan: QueryPlan,
        *,
        budget: Optional[float] = None,
        on_progress: Optional[Callable[[str], Any]] = None,
        on_stage: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ) -> SelectionResult:
        started = time.perf_counter()
        if on_progress:
            await on_progress(
                f"⚡ 正在双路并发召回（ChromaDB 向量 Top20 + SQLite FTS5 字面 Top20，共 {len(plan.needs)} 项需求）…"
            )
        candidates_by_need, retrieval_trace = await self.retriever.retrieve(plan.needs)
        per_need = retrieval_trace.get("per_need_stats") or {}

        # 留痕卡片 ②：双路混合召回明细（独立追加，不覆盖上一步）
        if on_stage:
            recall_rows = [
                {
                    "need_name": st.get("need_name") or nid,
                    "queries": st.get("exact_queries") or [],
                    "vec_count": st.get("vec_count", 0),
                    "fts_count": st.get("fts_count", 0),
                    "relaxed": bool(st.get("relaxed")),
                }
                for nid, st in per_need.items()
            ]
            await on_stage({
                "tool": "selection_recall",
                "status": "completed",
                "output": (
                    f"ChromaDB 向量 + SQLite FTS5 双路召回 {retrieval_trace.get('total_recalled', 0)} 件候选"
                    f"（放宽补捞 {retrieval_trace.get('relaxed_count', 0)} 项 · 耗时 {retrieval_trace.get('elapsed_ms', 0)}ms）"
                ),
                "hits": retrieval_trace.get("total_recalled", 0),
                "elapsed_ms": int(round(float(retrieval_trace.get("elapsed_ms") or 0))),
                "rows": recall_rows,
            })

            # 留痕卡片 ③：RRF 1:1 融合 + Rerank 精排得分明细
            rerank_mode = "Cross-Encoder Rerank" if retrieval_trace.get("reranker_enabled") else "轻量 RRF+关键词精排"
            rerank_rows = [
                {
                    "need_name": st.get("need_name") or nid,
                    "top_candidates": st.get("top_candidates") or [],
                }
                for nid, st in per_need.items()
            ]
            await on_stage({
                "tool": "selection_rerank",
                "status": "completed",
                "output": f"RRF 1:1 等权融合 Top15（k=60，精确层 +0.005）→ {rerank_mode} 裁至 Top5",
                "rrf_weights": "RRF = 1/(60 + 向量名次) + 1/(60 + FTS名次) + 0.005(精确层)",
                "rows": rerank_rows,
            })

        if on_progress:
            relaxed_note = f"，触发放宽 {retrieval_trace.get('relaxed_count', 0)} 项" if retrieval_trace.get("relaxed_count") else ""
            rerank_mode = "Cross-Encoder Rerank" if retrieval_trace.get("reranker_enabled") else "轻量 RRF+关键词精排"
            await on_progress(
                f"📊 已召回 {retrieval_trace.get('total_recalled', 0)} 件候选{relaxed_note} → "
                f"RRF 1:1 等权融合 Top15 → {rerank_mode} Top5；正在大模型三态终审…"
            )
        judge_started = time.perf_counter()
        decisions: List[ItemDecision] = await judge_candidates(
            plan,
            candidates_by_need,
            budget=budget,
            llm_factory=self._judge_llm_factory,
        )
        judge_ms = round((time.perf_counter() - judge_started) * 1000.0, 1)
        total_ms = round((time.perf_counter() - started) * 1000.0, 1)

        exact_cnt = sum(1 for d in decisions if d.match_status == "exact")
        sub_cnt = sum(1 for d in decisions if d.match_status == "substitute")
        no_match_cnt = sum(1 for d in decisions if d.match_status == "no_match")
        unmet = [d.need_name for d in decisions if d.match_status == "no_match"]

        item_traces: List[Dict[str, Any]] = []
        for dec in decisions:
            st = per_need.get(dec.need_id) or {}
            chosen_scores = next(
                (c for c in (st.get("top_candidates") or []) if c.get("product_id") == dec.selected_product_id),
                (st.get("top_candidates") or [None])[0],
            )
            item_traces.append({
                "need_name": dec.need_name,
                "queries": st.get("exact_queries") or [],
                "vec_count": st.get("vec_count", 0),
                "fts_count": st.get("fts_count", 0),
                "relaxed": bool(st.get("relaxed")),
                "match_status": dec.match_status,
                "selected_name": (dec.selected_product or {}).get("name") or "",
                "vector_score": (chosen_scores or {}).get("vector_score"),
                "fts_rank": (chosen_scores or {}).get("fts_rank"),
                "rrf_score": (chosen_scores or {}).get("rrf_score"),
                "rerank_score": (chosen_scores or {}).get("rerank_score"),
                "reason": dec.difference_note or dec.match_reason or dec.external_advice or "",
            })

        # 留痕卡片 ④：大模型三态终审结论
        if on_stage:
            await on_stage({
                "tool": "selection_judge",
                "status": "completed",
                "output": (
                    f"三态终审完成：精准 {exact_cnt} / 近似 {sub_cnt} / 本店暂无 {no_match_cnt}"
                    f"（耗时 {judge_ms}ms）"
                ),
                "elapsed_ms": int(round(judge_ms)),
                "rows": item_traces,
            })

        trace = {
            **retrieval_trace,
            "judge_ms": judge_ms,
            "total_ms": total_ms,
            "decisions_count": len(decisions),
            "exact_count": exact_cnt,
            "substitute_count": sub_cnt,
            "no_match_count": no_match_cnt,
            "item_traces": item_traces,
        }
        return SelectionResult(
            plan=plan,
            decisions=decisions,
            unmet_needs=unmet,
            trace=trace,
        )

    async def select(
        self,
        user_message: str,
        *,
        context: Optional[Dict[str, Any]] = None,
        budget: Optional[float] = None,
        on_progress: Optional[Callable[[str], Any]] = None,
        on_stage: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ) -> SelectionResult:
        t0 = time.perf_counter()
        if on_progress:
            await on_progress("🧠 Query Planner 正在结合场景与活动拆解客观物理查询词…")
        plan = await plan_query(
            user_message,
            context=context,
            llm_factory=self._planner_llm_factory,
        )
        planner_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        # 留痕卡片 ①：Query Planner 拆解结果与物理红线
        if on_stage:
            plan_rows = [
                {
                    "need_name": n.name,
                    "exact_queries": list(n.exact_queries),
                    "relaxed_queries": list(n.relaxed_queries),
                    "must_specs": dict(n.must_specs or {}),
                    "audience": n.hard_filters.audience,
                }
                for n in plan.needs
            ]
            await on_stage({
                "tool": "selection_planner",
                "status": "completed",
                "output": f"拆解出 {len(plan.needs)} 项需求（耗时 {planner_ms}ms）",
                "elapsed_ms": int(round(planner_ms)),
                "summary": plan.styling_plan_summary,
                "rows": plan_rows,
            })
        if on_progress and plan.needs:
            names = "、".join(n.name for n in plan.needs[:6])
            await on_progress(f"✅ Query Planner 拆出 {len(plan.needs)} 项需求：{names}")
        result = await self.select_for_plan(plan, budget=budget, on_progress=on_progress, on_stage=on_stage)
        result.trace["planner_ms"] = planner_ms
        result.trace["total_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
        return result


_default_engine: Optional[SelectionEngine] = None


def get_selection_engine() -> SelectionEngine:
    global _default_engine
    if _default_engine is None:
        _default_engine = SelectionEngine()
    return _default_engine


def reset_selection_engine() -> None:
    global _default_engine
    _default_engine = None
