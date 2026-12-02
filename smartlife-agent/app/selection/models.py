"""统一选品引擎核心数据模型（v2.0 固定 Schema）。"""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field


class HardFilters(BaseModel):
    audience: Literal["adult_female", "adult_male", "adult_unisex", "kids", "any"] = "adult_unisex"
    in_stock: bool = True
    max_price: Optional[float] = None
    min_price: Optional[float] = None
    category_hints: List[str] = Field(default_factory=list)  # 软参考，绝不做硬 SQL 排斥


class ItemNeed(BaseModel):
    need_id: str
    name: str
    group_id: Optional[str] = None
    option_id: Optional[str] = None
    priority: Literal["user_requested", "required", "optional"] = "user_requested"
    qty: int = 1
    hard_filters: HardFilters = Field(default_factory=HardFilters)
    must_specs: Dict[str, Any] = Field(default_factory=dict)
    style_notes: str = ""
    exact_queries: List[str] = Field(min_length=1, max_length=2)
    relaxed_queries: List[str] = Field(default_factory=list, max_length=2)
    reason: str = ""


class QueryPlan(BaseModel):
    styling_plan_summary: str
    needs: List[ItemNeed] = Field(default_factory=list, max_length=12)
    total_budget: Optional[float] = None


class CandidateItem(BaseModel):
    product_id: int
    name: str
    brand: str = ""
    category: str = ""
    subcategory: str = ""
    price: float = 0.0
    stock: int = 0
    rating: float = 0.0
    lead_time_days: int = 3
    specs: Dict[str, Any] = Field(default_factory=dict)
    description: str = ""
    vector_score: Optional[float] = None
    fts_rank: Optional[int] = None
    rrf_score: float = 0.0
    rerank_score: Optional[float] = None
    retrieval_tier: Literal["exact", "relaxed"] = "exact"

    def to_product_dict(self) -> Dict[str, Any]:
        return {
            "id": self.product_id,
            "name": self.name,
            "brand": self.brand,
            "category": self.category,
            "subcategory": self.subcategory,
            "price": self.price,
            "stock": self.stock,
            "rating": self.rating,
            "lead_time_days": self.lead_time_days,
            "specs": self.specs,
            "description": self.description,
        }


class ItemDecision(BaseModel):
    need_id: str
    need_name: str
    match_status: Literal["exact", "substitute", "no_match"]
    selected_product_id: Optional[int] = None
    selected_product: Optional[Dict[str, Any]] = None
    match_reason: str = ""
    difference_note: str = ""
    external_advice: str = ""
    # 便于下游 trip_gear / UI 透传
    group_id: Optional[str] = None
    option_id: Optional[str] = None
    priority: Literal["user_requested", "required", "optional"] = "user_requested"
    qty: int = 1
    reason: str = ""


class SelectionResult(BaseModel):
    plan: QueryPlan
    decisions: List[ItemDecision] = Field(default_factory=list)
    unmet_needs: List[str] = Field(default_factory=list)
    trace: Dict[str, Any] = Field(default_factory=dict)
