"""一次成型确定性旅行排程器：时间容量装箱 + 天气自动对齐 + 最小通勤耗时排序 + 无重叠时间轴。

核心原则：
1. 绝不把经纬度喂回 LLM 二次重排；LLM 只负责选去哪、玩多久、早/午/晚属性、费用。
2. 不按固定点数卡死每天（迪士尼 1 天 1 个，Citywalk 1 天 5-6 个），而是按「真实时间容量」装箱。
3. 当天顺路排序的优化目标不是纯直线距离，而是受时段锁约束的「最小总通勤分钟数」。
4. 先去重再划分（Partition），保证任何地点绝不会在多天重复出现。
"""
from __future__ import annotations

import asyncio
import itertools
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.travel_planner.locator import (
    GeoPoint,
    TransitEstimate,
    TransitFn,
    estimate_transit,
    haversine_km,
    haversine_transit,
)
from app.trip_gear.itinerary import assign_cities, lodging_cost_for
from app.trip_gear.models import DayPlan, Itinerary, ItineraryItem, TripFacts

SLOT_ORDER = {"morning": 0, "anytime": 1, "afternoon": 2, "evening": 3}

# 每天用于核心游玩+通勤的合理时间容量（分钟），其余留给用餐和休息缓冲
NORMAL_DAY_CAPACITY_MIN = 480
TRAVEL_DAY_CAPACITY_MIN = 300
FULL_DAY_THRESHOLD_MIN = 330
BUFFER_MIN = 10


@dataclass
class PlaceCandidate:
    """LLM 输出的一张地点/活动卡。"""

    name: str
    city: str = ""
    place: str = ""  # 纯地图地名（与给人看的 name/activity 描述分离）
    duration_min: int = 120
    cost: float = 0.0
    time_slot: str = "anytime"  # morning / afternoon / evening / anytime
    indoor: Optional[bool] = None
    category: str = "sight"  # transport / sight / meal / fixed / shopping / rest
    pinned_day: int = 0  # >0 表示锁死在第几天（如大交通、餐食、已订票活动）
    preferred_day: int = 0  # >0 表示模型原本归属的天数（尊重各天骨架，不暴力抽空某天）
    fixed_time: str = ""  # HH:MM，固定时刻活动
    lat: Optional[float] = None
    lng: Optional[float] = None

    @property
    def point(self) -> Optional[GeoPoint]:
        if self.lat is not None and self.lng is not None:
            return GeoPoint(lat=float(self.lat), lng=float(self.lng), label=self.name)
        return None


@dataclass
class ScheduleResult:
    itinerary: Itinerary
    metrics: Dict[str, Any] = field(default_factory=dict)


def _norm_name(name: str) -> str:
    return re.sub(r"[\s·\-—_()（）【】]+", "", str(name or "").strip().lower())


def _deduplicate(candidates: Sequence[PlaceCandidate]) -> List[PlaceCandidate]:
    """按规范化名称与极近坐标去重，保证同一地点绝不在多天重复出现。"""
    kept: List[PlaceCandidate] = []
    seen_names: set[str] = set()
    for cand in candidates:
        key = _norm_name(cand.name)
        if not key:
            continue
        # 餐饮、酒店休息和大交通允许同名不同天（如“午餐”“回酒店休息”“高铁”）
        if cand.category not in {"transport", "meal", "rest"}:
            if key in seen_names:
                continue
            pt = cand.point
            if pt is not None:
                too_close = any(
                    other.category == cand.category
                    and other.point is not None
                    and haversine_km(pt.lat, pt.lng, other.point.lat, other.point.lng) < 0.08
                    and (_norm_name(other.name) in key or key in _norm_name(other.name))
                    for other in kept
                )
                if too_close:
                    continue
            seen_names.add(key)
        kept.append(cand)
    return kept


def _quick_transit_min(a: PlaceCandidate, b: PlaceCandidate) -> int:
    """分天装箱与排序内部使用的快速通勤估算（0ms 球面折算）。"""
    if a.point is None or b.point is None:
        return 15
    return haversine_transit(a.point, b.point).minutes


def _pack_into_days(
    items: List[PlaceCandidate],
    day_numbers: List[int],
    capacities: Dict[int, int],
) -> Dict[int, List[PlaceCandidate]]:
    """按「时间容量 + 地理临近度」把同城未锁定的核心地点划分到各天。"""
    buckets: Dict[int, List[PlaceCandidate]] = {d: [] for d in day_numbers}
    used_min: Dict[int, int] = {d: 0 for d in day_numbers}
    if not items or not day_numbers:
        return buckets

    # 1) 整日大项（如迪士尼、爬山、远郊一日游）优先独占容量最充裕的空天
    big_items = [c for c in items if c.duration_min >= FULL_DAY_THRESHOLD_MIN]
    regular_items = [c for c in items if c.duration_min < FULL_DAY_THRESHOLD_MIN]

    for big in big_items:
        target = max(day_numbers, key=lambda d: (len(buckets[d]) == 0, capacities[d] - used_min[d]))
        buckets[target].append(big)
        used_min[target] += big.duration_min

    # 2) 常规地点：按地理临近度贪心聚簇装箱
    remaining = list(regular_items)
    for day in day_numbers:
        if not remaining:
            break
        cap = capacities[day]
        # 如果该天已有整日大项且剩余容量不足 120min，不再硬塞
        if used_min[day] >= FULL_DAY_THRESHOLD_MIN and (cap - used_min[day]) < 120:
            continue

        # 选种子：优先选未分配中时长较长且有坐标的地点
        if not buckets[day]:
            seed = remaining.pop(0)
            buckets[day].append(seed)
            used_min[day] += seed.duration_min

        while remaining:
            anchor = next((x for x in reversed(buckets[day]) if x.point is not None), buckets[day][-1])
            # 找离当前簇最近、且塞进去不严重超时间容量的下一个点
            best_idx = -1
            best_score = float("inf")
            for idx, cand in enumerate(remaining):
                t_min = _quick_transit_min(anchor, cand)
                projected = used_min[day] + t_min + cand.duration_min
                if projected <= cap + 45:
                    if t_min < best_score:
                        best_score = t_min
                        best_idx = idx
            if best_idx < 0:
                break
            chosen = remaining.pop(best_idx)
            t_min = _quick_transit_min(anchor, chosen)
            buckets[day].append(chosen)
            used_min[day] += t_min + chosen.duration_min

    # 3) 若还有未装下的剩余点，分配到离它最近且当前最空闲的那天（不丢弃用户想去的点）
    for leftover in remaining:
        def _day_fit(d: int) -> Tuple[int, int]:
            if buckets[d]:
                nearest = min(_quick_transit_min(x, leftover) for x in buckets[d])
            else:
                nearest = 0
            return (used_min[d], nearest)

        target = min(day_numbers, key=_day_fit)
        buckets[target].append(leftover)
        used_min[target] += leftover.duration_min + 15

    return buckets


def _align_weather_buckets(
    buckets: Dict[int, List[PlaceCandidate]],
    day_numbers: List[int],
    day_precip: Dict[int, float],
    locked_days: set[int],
) -> Dict[int, List[PlaceCandidate]]:
    """一次成型天气对齐：下雨概率高的非锁定天，自动领走室内占比最高的地理簇。"""
    free_days = [d for d in day_numbers if d not in locked_days]
    if len(free_days) < 2 or not day_precip:
        return buckets

    def _indoor_ratio(items: List[PlaceCandidate]) -> float:
        if not items:
            return 0.0
        indoor_count = sum(1 for item in items if item.indoor is True)
        return indoor_count / len(items)

    # 仅在降水概率确有明显差异（>=25%）时才按室内占比对齐，避免无意义调换
    precips = [float(day_precip.get(d, 0.0)) for d in free_days]
    if (max(precips) - min(precips)) < 25.0:
        return buckets

    sorted_days = sorted(free_days, key=lambda d: float(day_precip.get(d, 0.0)), reverse=True)
    sorted_clusters = sorted(
        [buckets[d] for d in free_days],
        key=_indoor_ratio,
        reverse=True,
    )
    aligned = dict(buckets)
    for d, cluster in zip(sorted_days, sorted_clusters):
        aligned[d] = cluster
    return aligned


def _is_slot_valid(order: Sequence[PlaceCandidate]) -> bool:
    """校验排列是否遵守早/午/晚时段锁：
    - morning < afternoon < evening；
    - anytime 可灵活安排在白天，但不能排在 evening（夜景/夜市）之后。
    """
    last_strict = -1
    seen_evening = False
    for item in order:
        slot = str(item.time_slot or "anytime")
        if seen_evening and slot != "evening":
            return False
        if slot == "evening":
            seen_evening = True
        rank = SLOT_ORDER.get(slot, 1)
        if slot != "anytime":
            if rank < last_strict:
                return False
            last_strict = rank
    return True


def _route_transit_minutes(order: Sequence[PlaceCandidate]) -> int:
    if len(order) < 2:
        return 0
    return sum(_quick_transit_min(a, b) for a, b in zip(order, order[1:]))


def _optimize_day_order(items: List[PlaceCandidate]) -> Tuple[List[PlaceCandidate], int]:
    """在遵守时段锁的前提下，求当天「最小总通勤耗时」顺序；返回 (最优顺序, 相对原序节省的分钟数)。"""
    if len(items) <= 2:
        return list(items), 0

    original_cost = _route_transit_minutes(items)

    # 点数 <= 7 时直接精确穷举全局最优（7! = 5040，带时段剪枝 <2ms）
    if len(items) <= 7:
        best_order = list(items)
        best_cost = original_cost if _is_slot_valid(items) else 10**9
        for perm in itertools.permutations(items):
            if not _is_slot_valid(perm):
                continue
            cost = _route_transit_minutes(perm)
            if cost < best_cost:
                best_cost = cost
                best_order = list(perm)
        saved = max(0, original_cost - best_cost) if best_cost < 10**9 else 0
        return best_order, saved

    # 点数 > 7：先按时段桶稳定排序，再用 2-opt 局部优化
    best_order = sorted(items, key=lambda x: SLOT_ORDER.get(x.time_slot, 1))
    improved = True
    while improved:
        improved = False
        best_cost = _route_transit_minutes(best_order)
        for i in range(len(best_order) - 1):
            for j in range(i + 1, len(best_order)):
                cand = best_order[:i] + list(reversed(best_order[i : j + 1])) + best_order[j + 1 :]
                if not _is_slot_valid(cand):
                    continue
                c = _route_transit_minutes(cand)
                if c < best_cost:
                    best_order = cand
                    best_cost = c
                    improved = True
                    break
            if improved:
                break
    return best_order, max(0, original_cost - _route_transit_minutes(best_order))


def _fmt_hhmm(minutes_from_midnight: int) -> str:
    clamped = max(0, min(23 * 60 + 50, int(minutes_from_midnight)))
    return f"{clamped // 60:02d}:{clamped % 60:02d}"


def _parse_hhmm(text: str) -> Optional[int]:
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(text or ""))
    if not m:
        return None
    h, mn = int(m.group(1)), int(m.group(2))
    if h > 23 or mn > 59:
        return None
    return h * 60 + mn


async def schedule_itinerary(
    candidates: Sequence[PlaceCandidate],
    facts: TripFacts,
    *,
    day_precip: Optional[Dict[int, float]] = None,
    day_weather_labels: Optional[Dict[int, str]] = None,
    transit_fn: Optional[TransitFn] = None,
    use_osrm: bool = True,
) -> ScheduleResult:
    """将去重地点卡一次成型排成顺路、天气对齐、无重叠的逐日行程。"""
    days_count = max(1, int(facts.days or 1))
    city_of_day = assign_cities(days_count, facts.cities) if len(facts.cities) >= 2 else {}
    default_dest = facts.destination or (facts.cities[0] if facts.cities else "目的地")

    deduped = _deduplicate(candidates)
    # 计算原始输入顺序（仅含已定位自由点）的基准通勤耗时，用于度量空间排程实际省下的时间
    raw_free_located = [c for c in deduped if c.point is not None and not c.pinned_day]
    baseline_transit_min = _route_transit_minutes(raw_free_located)

    # 拆出：锁死天数的项（大交通/已订活动） vs 可自由分天的核心项
    pinned_by_day: Dict[int, List[PlaceCandidate]] = {d: [] for d in range(1, days_count + 1)}
    free_by_city: Dict[str, List[PlaceCandidate]] = {}

    for cand in deduped:
        target_city = cand.city or default_dest
        if cand.pinned_day and 1 <= cand.pinned_day <= days_count:
            pinned_by_day[cand.pinned_day].append(cand)
        else:
            free_by_city.setdefault(target_city, []).append(cand)

    # 按城市独立分天装箱 + 天气对齐（多城严格不混排）
    day_buckets: Dict[int, List[PlaceCandidate]] = {d: [] for d in range(1, days_count + 1)}
    city_to_days: Dict[str, List[int]] = {}
    for d in range(1, days_count + 1):
        c = city_of_day.get(d, default_dest)
        city_to_days.setdefault(c, []).append(d)

    for city, city_days in city_to_days.items():
        pool = list(free_by_city.pop(city, []))
        # 单城场景收拢未标 city 或别名微差异的候选
        if len(city_to_days) == 1 and free_by_city:
            for extra in free_by_city.values():
                pool.extend(extra)
            free_by_city.clear()

        capacities: Dict[int, int] = {}
        locked_days: set[int] = set()
        for d in city_days:
            pinned_dur = sum(x.duration_min for x in pinned_by_day[d])
            has_transport = any(x.category == "transport" for x in pinned_by_day[d])
            base_cap = TRAVEL_DAY_CAPACITY_MIN if (d in {1, days_count} and has_transport) else NORMAL_DAY_CAPACITY_MIN
            capacities[d] = max(150, base_cap - pinned_dur)
            if any(x.category == "fixed" for x in pinned_by_day[d]):
                locked_days.add(d)

        has_preferred = any(
            1 <= c.preferred_day <= days_count and c.preferred_day in city_days
            for c in pool
        )
        if has_preferred:
            # 模型已按到达日/全天日/返程日分好大骨架：保留原天归属避免把中间全天日抽空
            packed: Dict[int, List[PlaceCandidate]] = {d: [] for d in city_days}
            unassigned: List[PlaceCandidate] = []
            for c in pool:
                if c.preferred_day in packed:
                    packed[c.preferred_day].append(c)
                else:
                    unassigned.append(c)
            if unassigned:
                extra_packed = _pack_into_days(unassigned, city_days, capacities)
                for d in city_days:
                    packed[d].extend(extra_packed.get(d, []))
            # 仅在非首日、非末日完整天之间做天气对调，绝不把返程日和全天日混换
            if days_count > 1:
                locked_days.add(1)
                locked_days.add(days_count)
        else:
            packed = _pack_into_days(pool, city_days, capacities)
        aligned = _align_weather_buckets(packed, city_days, day_precip or {}, locked_days)
        for d in city_days:
            day_buckets[d].extend(aligned.get(d, []))

    # 若还有未归属到具体城市的候选，放入最空闲的天
    for leftover_list in free_by_city.values():
        for leftover in leftover_list:
            lightest = min(range(1, days_count + 1), key=lambda d: len(day_buckets[d]))
            day_buckets[lightest].append(leftover)

    # 逐天：顺路排序 + OSRM 真实通勤 + 无重叠时间轴铺设
    day_plans: List[DayPlan] = []
    total_km = 0.0
    total_transit_min = 0
    total_saved_min = 0
    total_items = 0
    located_items = 0
    osrm_hits = 0

    for d in range(1, days_count + 1):
        pinned = pinned_by_day[d]
        free = day_buckets[d]
        ordered_free, saved_min = _optimize_day_order(free)
        total_saved_min += saved_min

        # 严格区分去程/到达交通（置首）与返程/离开交通（绝对置尾，之后禁止排任何景点或餐食）
        transports = sorted(
            [x for x in pinned if x.category == "transport"],
            key=lambda x: _parse_hhmm(x.fixed_time) if _parse_hhmm(x.fixed_time) is not None else 12 * 60,
        )
        start_transports: List[PlaceCandidate] = []
        end_transports: List[PlaceCandidate] = []
        for tr in transports:
            is_explicit_return = any(w in tr.name for w in ("返程", "回程", "离开", "返沪", "返京"))
            t_min_val = _parse_hhmm(tr.fixed_time)
            if days_count > 1 and d == days_count:
                # 最后一天的大交通（去机场、候机、返程航班/高铁）一律绝对置尾
                end_transports.append(tr)
            elif d == 1 and not is_explicit_return:
                start_transports.append(tr)
            elif is_explicit_return or (t_min_val is not None and t_min_val >= 13 * 60):
                end_transports.append(tr)
            else:
                start_transports.append(tr)

        timed_anchors = sorted(
            [x for x in pinned if x.category != "transport"],
            key=lambda x: _parse_hhmm(x.fixed_time) if _parse_hhmm(x.fixed_time) is not None else 12 * 60,
        )

        # 按时间段自然穿插：早间锚点（08:00 早餐）→ 上午游览 → 午间锚点（午餐）→ 下午游览 → 晚间锚点 → 返程交通
        early_anchors = [x for x in timed_anchors if (_parse_hhmm(x.fixed_time) or 720) < 11 * 60]
        mid_anchors = [x for x in timed_anchors if 11 * 60 <= (_parse_hhmm(x.fixed_time) or 720) < 15 * 60]
        late_anchors = [x for x in timed_anchors if (_parse_hhmm(x.fixed_time) or 720) >= 15 * 60]

        split_idx = (len(ordered_free) + 1) // 2 if mid_anchors else len(ordered_free)
        morning_free = ordered_free[:split_idx]
        afternoon_free = ordered_free[split_idx:]
        sequence = (
            start_transports
            + early_anchors
            + morning_free
            + mid_anchors
            + afternoon_free
            + late_anchors
            + end_transports
        )

        # 并发计算当天相邻已定位点的真实通勤
        transit_jobs: Dict[int, asyncio.Task[TransitEstimate]] = {}
        for idx in range(1, len(sequence)):
            prev_pt = sequence[idx - 1].point
            curr_pt = sequence[idx].point
            if prev_pt is not None and curr_pt is not None:
                transit_jobs[idx] = asyncio.create_task(
                    estimate_transit(prev_pt, curr_pt, transit_fn=transit_fn, use_osrm=use_osrm)
                )
        transit_map: Dict[int, TransitEstimate] = {}
        if transit_jobs:
            resolved = await asyncio.gather(*transit_jobs.values())
            transit_map = dict(zip(transit_jobs.keys(), resolved))

        # 顺次铺出严格无重叠的时间轴
        cursor = 9 * 60  # 09:00 起步
        if sequence and _parse_hhmm(sequence[0].fixed_time) is not None:
            cursor = _parse_hhmm(sequence[0].fixed_time) or cursor

        built_items: List[ItineraryItem] = []
        for idx, cand in enumerate(sequence):
            est = transit_map.get(idx)
            t_min = est.minutes if est else 0
            t_km = est.distance_km if est else 0.0
            t_src = est.source if est else ""
            if est:
                total_km += t_km
                total_transit_min += t_min
                if t_src == "osrm":
                    osrm_hits += 1

            fixed_start = _parse_hhmm(cand.fixed_time) if cand.fixed_time else None
            if idx > 0:
                cursor += t_min + (BUFFER_MIN if t_min > 0 else 5)
            if fixed_start is not None and fixed_start >= cursor:
                cursor = fixed_start

            dur = max(15, int(cand.duration_min or 60))
            total_items += 1
            if cand.point is not None:
                located_items += 1

            built_items.append(
                ItineraryItem(
                    time=_fmt_hhmm(cursor),
                    place=cand.place,
                    activity=cand.name,
                    duration_min=dur,
                    cost=round(float(cand.cost or 0.0), 2),
                    lat=cand.lat,
                    lng=cand.lng,
                    located=cand.point is not None,
                    indoor=cand.indoor,
                    time_slot=cand.time_slot,
                    category=cand.category,
                    transit_min=t_min,
                    transit_km=t_km,
                    transit_source=t_src,
                )
            )
            cursor += dur

        nights_lodging = (
            lodging_cost_for(facts.lodging, facts.effective_people, nightly=facts.lodging_budget)
            if d < days_count and facts.lodging
            else 0.0
        )
        day_plans.append(
            DayPlan(
                day=d,
                city=city_of_day.get(d, ""),
                items=built_items,
                weather=(day_weather_labels or {}).get(d, ""),
                lodging=facts.lodging if d < days_count else "",
                lodging_cost=nights_lodging,
            )
        )

    metrics = {
        "total_items": total_items,
        "located_items": located_items,
        "total_transit_km": round(total_km, 2),
        "total_transit_min": total_transit_min,
        "saved_transit_min": max(total_saved_min, max(0, baseline_transit_min - total_transit_min)),
        "osrm_segments": osrm_hits,
    }
    itinerary = Itinerary(
        destination=default_dest,
        days=day_plans,
        schedule_metrics=metrics,
    )
    return ScheduleResult(itinerary=itinerary, metrics=metrics)
