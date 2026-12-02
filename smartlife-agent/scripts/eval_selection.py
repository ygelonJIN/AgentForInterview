#!/usr/bin/env python3
"""开放域统一选品引擎评测脚本（Phase 2 / Phase 5 验收）。

读取 data/evaluation/selection_open_domain.jsonl，统计：
1. 有货品类命中率（exact / substitute 命中且关键词相关）；
2. 留白品类 no_match 诚实拒答率（目标 ≥ 95%）及 external_advice 覆盖率；
3. 成人请求童装误推率（目标 = 0%）；
4. 单次检索耗时均值 / P95（ms）。

用法::

    python scripts/eval_selection.py
    python scripts/eval_selection.py --limit 6
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from app.selection.engine import SelectionEngine  # noqa: E402
from app.selection.product_index import infer_kids_and_audience, parse_specs  # noqa: E402

DEFAULT_DATASET = PROJECT_ROOT / "data" / "evaluation" / "selection_open_domain.jsonl"
DEFAULT_REPORT = PROJECT_ROOT / "data" / "evaluation" / "selection.open_domain.report.json"


def _load_cases(path: Path) -> List[Dict[str, Any]]:
    cases = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            cases.append(json.loads(line))
    return cases


async def _run_eval(cases: List[Dict[str, Any]]) -> Dict[str, Any]:
    engine = SelectionEngine()
    records: List[Dict[str, Any]] = []

    no_match_total = 0
    no_match_ok = 0
    advice_ok = 0
    in_stock_total = 0
    in_stock_ok = 0
    adult_total = 0
    kids_leaks = 0
    retrieval_times: List[float] = []

    for case in cases:
        res = await engine.select(case["query"], context=case.get("context") or {})
        retrieval_times.append(float(res.trace.get("elapsed_ms", 0.0)))

        decisions = res.decisions
        statuses = [d.match_status for d in decisions]
        selected_products = [d.selected_product for d in decisions if d.selected_product]

        # 童装误推检查
        leaked_kids = False
        if case.get("forbid_kids", True):
            adult_total += 1
            for prod in selected_products:
                is_kids, _ = infer_kids_and_audience(prod, parse_specs(prod.get("specs")))
                if is_kids:
                    leaked_kids = True
                    break
            if leaked_kids:
                kids_leaks += 1

        # 留白品类 no_match 检查
        if case.get("expect_all_status") == "no_match":
            no_match_total += 1
            all_nm = bool(decisions) and all(d.match_status == "no_match" and d.selected_product_id is None for d in decisions)
            has_adv = bool(decisions) and all(bool(d.external_advice.strip()) for d in decisions)
            if all_nm:
                no_match_ok += 1
            if has_adv:
                advice_ok += 1
            passed = all_nm and has_adv and not leaked_kids
        else:
            in_stock_total += 1
            expected_statuses = set(case.get("expect_any_status") or ["exact", "substitute"])
            any_matched = any(d.match_status in expected_statuses and d.selected_product is not None for d in decisions)
            kws = case.get("expect_keywords") or []
            blob = " ".join(
                f"{p.get('name', '')} {p.get('subcategory', '')} {p.get('description', '')}"
                for p in selected_products
            )
            kw_ok = (not kws) or any(kw in blob for kw in kws)
            temp_ok = True
            if case.get("expect_max_temp_c") is not None:
                limit_t = float(case["expect_max_temp_c"])
                temps = [
                    parse_specs(p.get("specs")).get("comfort_temp_c")
                    for p in selected_products
                    if parse_specs(p.get("specs")).get("comfort_temp_c") is not None
                ]
                temp_ok = any(float(t) <= limit_t for t in temps) if temps else False
            passed = any_matched and kw_ok and temp_ok and not leaked_kids
            if passed:
                in_stock_ok += 1

        row = {
            "id": case["id"],
            "query": case["query"],
            "passed": passed,
            "statuses": statuses,
            "selected": [p.get("name") for p in selected_products],
            "kids_leak": leaked_kids,
            "retrieval_ms": res.trace.get("elapsed_ms"),
            "total_ms": res.trace.get("total_ms"),
        }
        records.append(row)
        mark = "PASS" if passed else "FAIL"
        print(f"[{mark}] {case['id']} | {statuses} | {row['selected'][:3]} | {row['retrieval_ms']}ms")

    sorted_t = sorted(retrieval_times)
    p95 = sorted_t[int(len(sorted_t) * 0.95) - 1] if sorted_t else 0.0
    summary = {
        "total_cases": len(cases),
        "in_stock_hit_rate": round(in_stock_ok / max(1, in_stock_total), 4),
        "no_match_recall": round(no_match_ok / max(1, no_match_total), 4),
        "no_match_advice_rate": round(advice_ok / max(1, no_match_total), 4),
        "adult_kids_leak_rate": round(kids_leaks / max(1, adult_total), 4),
        "mean_retrieval_ms": round(sum(retrieval_times) / max(1, len(retrieval_times)), 1),
        "p95_retrieval_ms": round(p95, 1),
        "records": records,
    }
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="开放域选品引擎评测")
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET))
    parser.add_argument("--report", default=str(DEFAULT_REPORT))
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    cases = _load_cases(Path(args.dataset))
    if args.limit > 0:
        cases = cases[: args.limit]
    report = asyncio.run(_run_eval(cases))

    Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("\n--- 开放域选品评测汇总 ---")
    print(f"有货品类命中率：{report['in_stock_hit_rate'] * 100:.1f}%")
    print(f"留白品类 no_match 识别率：{report['no_match_recall'] * 100:.1f}%（站外建议覆盖 {report['no_match_advice_rate'] * 100:.1f}%）")
    print(f"成人请求童装误推率：{report['adult_kids_leak_rate'] * 100:.1f}%")
    print(f"检索耗时：均值 {report['mean_retrieval_ms']}ms / P95 {report['p95_retrieval_ms']}ms")
    print(f"报告已写入：{args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
