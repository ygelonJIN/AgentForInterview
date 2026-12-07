"""局部 Diff 修订（Local Edit）：会话已有行程后，只重排受影响的天，锁定其余天与已选商品。

支持三类高频局部修改（确定性快速路径优先，复杂替换交局部 LLM）：
1. 两天对调（“把第 1 天和第 3 天对调”）—— 纯确定性，0 次 LLM；
2. 某天改轻松 / 删减某项（“第 2 天太累了改轻松点”“去掉灵隐寺”）—— 纯确定性裁剪 + 顺次重铺时间轴；
3. 某天替换或新增地点（“把第 2 天的 X 换成 Y”）—— 只重算目标天，其余天锁定不动。
"""
from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from app.travel_planner.scheduler import _fmt_hhmm, _parse_hhmm
from app.trip_gear.itinerary import total_cost
from app.trip_gear.models import DayPlan, Itinerary, ItineraryItem


@dataclass
class EditInstruction:
    kind: str  # "swap_days" | "relax_day" | "remove_item" | "replace_item" | "none"
    target_days: List[int] = field(default_factory=list)
    remove_keyword: str = ""
    add_keyword: str = ""
    raw: str = ""


@dataclass
class EditDiff:
    applied: bool
    summary: str
    modified_days: List[int] = field(default_factory=list)
    locked_days: List[int] = field(default_factory=list)
    cost_before: float = 0.0
    cost_after: float = 0.0


_DAY_NUM_MAP = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _to_day_int(token: str) -> Optional[int]:
    t = str(token or "").strip()
    if t.isdigit():
        return int(t)
    return _DAY_NUM_MAP.get(t)


def _extract_day_numbers(text: str) -> List[int]:
    found: List[int] = []
    for m in re.finditer(r"(?:第\s*([0-9一二两三四五六七八九十]+)\s*天|[Dd]\s*([0-9]+))", text):
        raw = m.group(1) or m.group(2)
        val = _to_day_int(raw)
        if val and val not in found:
            found.append(val)
    return found


def parse_edit_instruction(user_message: str) -> EditInstruction:
    """识别用户是否在做局部行程修订，并解析目标天数与动作。"""
    text = str(user_message or "").strip()
    if not text:
        return EditInstruction(kind="none", raw=text)

    days = _extract_day_numbers(text)

    # 1) 两天对调
    if len(days) >= 2 and any(w in text for w in ("对调", "互换", "交换", "调换")):
        return EditInstruction(kind="swap_days", target_days=days[:2], raw=text)

    # 2) 把 A 换成 B
    rep = re.search(r"把(?:第\s*[0-9一二两三四五六七八九十]+\s*天(?:的)?)?([^\s，。,；;换改]+?)(?:换成|改成|替换为)([^\s，。,；;]+)", text)
    if rep:
        return EditInstruction(
            kind="replace_item",
            target_days=days,
            remove_keyword=rep.group(1).strip(),
            add_keyword=rep.group(2).strip(),
            raw=text,
        )

    # 3) 某天改轻松 / 减少安排
    if days and any(w in text for w in ("轻松", "太累", "太满", "太赶", "少排", "慢一点", "慢点", "休息")):
        return EditInstruction(kind="relax_day", target_days=[days[0]], raw=text)

    # 4) 删除/去掉某项
    rem = re.search(r"(?:去掉|删掉|删除|不想去|取消)(?:第\s*[0-9一二两三四五六七八九十]+\s*天(?:的)?)?([^\s，。,；;]+)", text)
    if rem:
        return EditInstruction(
            kind="remove_item",
            target_days=days,
            remove_keyword=rem.group(1).strip(),
            raw=text,
        )

    return EditInstruction(kind="none", raw=text)


def _reflow_day_times(day: DayPlan, *, start_min: int = 9 * 60 + 30) -> None:
    """局部修改某天后，重铺该天无重叠时间轴。"""
    if not day.items:
        return
    first_parsed = _parse_hhmm(day.items[0].time)
    cursor = max(start_min, first_parsed) if first_parsed is not None else start_min
    for idx, item in enumerate(day.items):
        if idx > 0:
            cursor += max(0, int(item.transit_min or 0)) + 15
        item.time = _fmt_hhmm(cursor)
        cursor += max(30, int(item.duration_min or 60))


def apply_local_edit(
    itinerary: Itinerary,
    instruction: EditInstruction,
) -> Tuple[Itinerary, EditDiff]:
    """执行确定性局部 Diff 修订：仅改目标天，其余天保持锁定不变。"""
    updated = copy.deepcopy(itinerary)
    all_days = [d.day for d in updated.days]
    before_cost = total_cost(updated)

    if instruction.kind == "none" or not updated.days:
        return updated, EditDiff(applied=False, summary="未识别到局部修订指令", locked_days=all_days, cost_before=before_cost, cost_after=before_cost)

    by_day = {d.day: d for d in updated.days}

    if instruction.kind == "swap_days" and len(instruction.target_days) >= 2:
        d1, d2 = instruction.target_days[0], instruction.target_days[1]
        if d1 in by_day and d2 in by_day and d1 != d2:
            by_day[d1].items, by_day[d2].items = by_day[d2].items, by_day[d1].items
            modified = [d1, d2]
            locked = [d for d in all_days if d not in modified]
            after_cost = total_cost(updated)
            return updated, EditDiff(
                applied=True,
                summary=f"已对调第 {d1} 天与第 {d2} 天日程，其余 {len(locked)} 天保持锁定。",
                modified_days=modified,
                locked_days=locked,
                cost_before=before_cost,
                cost_after=after_cost,
            )

    if instruction.kind == "relax_day" and instruction.target_days:
        target = instruction.target_days[0]
        day = by_day.get(target)
        if day and len(day.items) > 2:
            # 保留大交通和固定活动，裁剪掉最后一个非必要普通景点，并把起步时间推晚到 10:00
            removable = [
                item for item in day.items
                if item.category not in {"transport", "fixed"}
            ]
            removed_name = ""
            if len(removable) > 1:
                victim = removable[-1]
                removed_name = victim.activity
                day.items.remove(victim)
            _reflow_day_times(day, start_min=10 * 60)
            locked = [d for d in all_days if d != target]
            after_cost = total_cost(updated)
            return updated, EditDiff(
                applied=True,
                summary=(
                    f"已将第 {target} 天调整为轻松节奏（起步顺延至 10:00"
                    + (f"，精简「{removed_name}」" if removed_name else "")
                    + f"），其余 {len(locked)} 天锁定不变。"
                ),
                modified_days=[target],
                locked_days=locked,
                cost_before=before_cost,
                cost_after=after_cost,
            )

    if instruction.kind == "remove_item" and instruction.remove_keyword:
        kw = instruction.remove_keyword
        scope = [by_day[d] for d in instruction.target_days if d in by_day] or updated.days
        modified: List[int] = []
        for day in scope:
            hits = [item for item in day.items if kw in item.activity]
            if hits:
                for h in hits:
                    day.items.remove(h)
                _reflow_day_times(day)
                modified.append(day.day)
        if modified:
            locked = [d for d in all_days if d not in modified]
            after_cost = total_cost(updated)
            return updated, EditDiff(
                applied=True,
                summary=f"已从第 {', '.join(map(str, modified))} 天移除「{kw}」，其余 {len(locked)} 天锁定不变。",
                modified_days=modified,
                locked_days=locked,
                cost_before=before_cost,
                cost_after=after_cost,
            )

    if instruction.kind == "replace_item" and instruction.remove_keyword and instruction.add_keyword:
        kw, new_name = instruction.remove_keyword, instruction.add_keyword
        scope = [by_day[d] for d in instruction.target_days if d in by_day] or updated.days
        modified = []
        for day in scope:
            for item in day.items:
                if kw in item.activity:
                    item.activity = new_name
                    item.located = False
                    item.lat = None
                    item.lng = None
                    modified.append(day.day)
                    break
        if modified:
            locked = [d for d in all_days if d not in modified]
            after_cost = total_cost(updated)
            return updated, EditDiff(
                applied=True,
                summary=f"已将第 {', '.join(map(str, modified))} 天的「{kw}」替换为「{new_name}」，其余 {len(locked)} 天锁定不变。",
                modified_days=modified,
                locked_days=locked,
                cost_before=before_cost,
                cost_after=after_cost,
            )

    return updated, EditDiff(
        applied=False,
        summary="未在当前行程中找到可局部修改的目标项",
        locked_days=all_days,
        cost_before=before_cost,
        cost_after=before_cost,
    )
