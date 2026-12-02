"""统一开放域选品引擎（v2.0 架构）。"""
from app.selection.engine import SelectionEngine, get_selection_engine, reset_selection_engine
from app.selection.judge import judge_candidates
from app.selection.models import (
    CandidateItem,
    HardFilters,
    ItemDecision,
    ItemNeed,
    QueryPlan,
    SelectionResult,
)
from app.selection.planner import fallback_query_plan, plan_query
from app.selection.product_index import (
    PRODUCT_COLLECTION_NAME,
    ProductVectorIndex,
    build_product_document,
    build_product_metadata,
)
from app.selection.retriever import HybridProductRetriever

__all__ = [
    "CandidateItem",
    "HardFilters",
    "HybridProductRetriever",
    "ItemDecision",
    "ItemNeed",
    "PRODUCT_COLLECTION_NAME",
    "ProductVectorIndex",
    "QueryPlan",
    "SelectionEngine",
    "SelectionResult",
    "build_product_document",
    "build_product_metadata",
    "fallback_query_plan",
    "get_selection_engine",
    "judge_candidates",
    "plan_query",
    "reset_selection_engine",
]
