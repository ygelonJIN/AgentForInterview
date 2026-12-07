"""双 Agent 统一代价裁判（Arbiter）：Travel Agent × Commerce Agent 结构化黑板协商。

设计原则：
- 0 次额外 LLM 调用，纯确定性毫秒级收敛；
- 无预算/硬约束冲突时 0 轮静默交付，不打扰用户；
- 有冲突时合并 Travel 与 Commerce 双方让步候选池，按统一体验代价 cost(λ) 排序，
  两边交替采纳低代价自动让步；
- 自动让步用尽仍有缺口时，挑出净省最大且需用户点头的方案交由 LangGraph interrupt() 拍板。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from app.travel_planner.commerce_bridge import (
    propose_commerce_concessions,
    sync_gear_with_travel_action,
)
from app.travel_planner.concessions import propose_travel_concessions
from app.trip_gear.itinerary import total_cost as itinerary_total_cost
from app.trip_gear.models import GearItem, Itinerary, TripFacts
from app.trip_gear.repair import FindAlternatives, RepairAction, apply_action
from app.trip_gear.verify import gear_cost


# 每类让步的单位体验损失基准代价（越低越优先被裁判采纳）
ACTION_EXPERIENCE_COST = {
    "self_pickup": 0.05,
    "skip": 0.12,
    "downgrade": 0.18,
    "soften_activity": 0.25,
    "downgrade_lodging": 0.55,
    "downgrade_transport": 0.65,
    "change_lodging": 0.78,
}


@dataclass
class NegotiationStep:
    round_num: int
    agent: str  # "travel" | "commerce"
    kind: str
    name: str
    saving: float
    experience_cost: float
    reason: str
    status: str  # "applied" | "requires_confirm"


@dataclass
class NegotiationResult:
    converged: bool
    initial_gap: float
    remaining_gap: float
    rounds: int
    steps: List[NegotiationStep] = field(default_factory=list)
    travel_proposals: List[Dict[str, Any]] = field(default_factory=list)
    commerce_proposals: List[Dict[str, Any]] = field(default_factory=list)
    pending_confirm: List[RepairAction] = field(default_factory=list)
    synced_removed_gear: List[str] = field(default_factory=list)

    def as_trace_payload(self) -> Dict[str, Any]:
        rows = [
            f"[R{s.round_num} · {'Travel' if s.agent == 'travel' else 'Commerce'}] "
            f"{s.reason}（代价 {s.experience_cost:.2f}）"
            for s in self.steps
        ]
        if self.pending_confirm:
            top = self.pending_confirm[0]
            rows.append(f"[待确认 · Travel] {top.reason}（需用户拍板）")
        return {
            "output": (
                f"双 Agent 协商完成：初始缺口 ¥{self.initial_gap:.0f} → 剩余缺口 ¥{self.remaining_gap:.0f}"
                if self.initial_gap > 0
                else "无预算冲突，双方方案一次通过"
            ),
            "converged": self.converged,
            "initial_gap": self.initial_gap,
            "remaining_gap": self.remaining_gap,
            "rounds": self.rounds,
            "rows": rows,
        }


def _rank_key(action: RepairAction) -> tuple:
    base_cost = ACTION_EXPERIENCE_COST.get(action.kind, 0.5)
    # 不改用户原话条件优先；同为自动动作时，体验代价小优先，同代价省得多优先
    return (1 if action.requires_confirm else 0, base_cost, -float(action.saving or 0.0))


def _current_total(itinerary: Itinerary, gear: List[GearItem], products: Dict[str, Dict[str, Any]], with_gear: bool) -> float:
    t_cost = itinerary_total_cost(itinerary)
    g_cost = gear_cost(gear, products)[0] if with_gear else 0.0
    return round(t_cost + g_cost, 2)


def negotiate_plan(
    facts: TripFacts,
    itinerary: Itinerary,
    gear: List[GearItem],
    products: Dict[str, Dict[str, Any]],
    *,
    with_gear: bool = True,
    find_alternatives: Optional[FindAlternatives] = None,
    max_auto_steps: int = 6,
) -> NegotiationResult:
    """执行双 Agent 统一代价协商（原地更新 itinerary / gear / products）。"""
    if facts.budget is None:
        return NegotiationResult(converged=True, initial_gap=0.0, remaining_gap=0.0, rounds=0)

    budget = float(facts.budget)
    initial_total = _current_total(itinerary, gear, products, with_gear)
    initial_gap = round(max(0.0, initial_total - budget), 2)

    if initial_gap <= 0:
        return NegotiationResult(converged=True, initial_gap=0.0, remaining_gap=0.0, rounds=0)

    travel_pool = propose_travel_concessions(
        facts, itinerary, gear=gear if with_gear else None, products=products if with_gear else None
    )
    commerce_pool = (
        propose_commerce_concessions(
            gear, products, find_alternatives=find_alternatives, facts=facts, itinerary=itinerary
        )
        if with_gear
        else []
    )

    combined = sorted([*travel_pool, *commerce_pool], key=_rank_key)
    auto_actions = [a for a in combined if not a.requires_confirm and a.saving > 0]
    confirm_actions = [a for a in combined if a.requires_confirm and a.saving > 0]

    steps: List[NegotiationStep] = []
    synced_removed: List[str] = []
    remaining_gap = initial_gap
    round_num = 0

    for action in auto_actions[:max_auto_steps]:
        if remaining_gap <= 0:
            break
        round_num += 1
        apply_action(action, gear, products, itinerary=itinerary, facts=facts, force=False)
        synced_removed.extend(sync_gear_with_travel_action(action, gear, products))
        new_total = _current_total(itinerary, gear, products, with_gear)
        remaining_gap = round(max(0.0, new_total - budget), 2)
        steps.append(
            NegotiationStep(
                round_num=round_num,
                agent=str(action.meta.get("agent") or "commerce"),
                kind=action.kind,
                name=action.name,
                saving=action.saving,
                experience_cost=ACTION_EXPERIENCE_COST.get(action.kind, 0.5),
                reason=action.reason,
                status="applied",
            )
        )

    return NegotiationResult(
        converged=(remaining_gap <= 0),
        initial_gap=initial_gap,
        remaining_gap=remaining_gap,
        rounds=round_num,
        steps=steps,
        travel_proposals=[a.as_dict() for a in travel_pool],
        commerce_proposals=[a.as_dict() for a in commerce_pool],
        pending_confirm=confirm_actions if remaining_gap > 0 else [],
        synced_removed_gear=synced_removed,
    )
