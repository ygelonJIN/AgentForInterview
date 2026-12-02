"""选品引擎节点 2–4：4 级混合检索漏斗（向量 + FTS5 + 自动放宽 + RRF + Rerank Top5）。

流程：
1. 第 1 级（双路并发召回）：
   - 将所有 ItemNeed 的 exact_queries 打包为 1 次 batch Embedding API 调用；
   - 向量路（ChromaDB products_v1 Top 20）+ 字面路（SQLite FTS5 2-gram Top 20）；
   - 硬过滤：stock > 0、童装门禁（is_kids == False，除非 audience in {kids, any}）；
   - 自动放宽补捞：精确路有效候选（vector_score >= RELAX_SIM_THRESHOLD 或命中 FTS5）< 5 且 relaxed_queries 非空时，
     把需放宽项的 relaxed_queries 打包成最多 1 次额外 batch Embedding + FTS5 补捞，标记 retrieval_tier="relaxed"。
2. 第 2 级（RRF 倒数排名融合，< 1ms）：
   - RRF(d) = sum 1 / (60 + rank) + (0.005 if exact else 0)，去重后截断至 Top 15。
3. 第 3 级（Cross-Encoder Rerank 精排 + 硬规格预保护）：
   - 复用 app/retrieval/reranker.py 压缩至 Top 5 / ItemNeed；
   - 对含数值硬规格（如温标 comfort_temp_c / 防水 waterproof_mm）的户外需求，优先保送达标候选进 Top 5。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.retrieval import search_index
from app.retrieval.reranker import CrossEncoderReranker, create_reranker
from app.selection.models import CandidateItem, ItemNeed
from app.selection.product_index import (
    DEFAULT_DB_PATH,
    ProductVectorIndex,
    format_specs_kv,
    infer_kids_and_audience,
    parse_specs,
)

K_VEC = 20
K_FTS = 20
RRF_K = 60
RRF_TOP_N = 15
RERANK_TOP_N = 5
EXACT_PRIOR_BONUS = 0.005
RELAX_SIM_THRESHOLD = float(os.environ.get("SMARTLIFE_RELAX_SIM_THRESHOLD", "0.45"))
MIN_EXACT_GOOD_HITS = 5

_SPLIT_RE = re.compile(r"[\s,，、/|+]+")


def _fts_recall_single_query(
    conn: sqlite3.Connection,
    db_path: str,
    query: str,
    *,
    in_stock: bool,
    audience: str,
    max_price: Optional[float],
    min_price: Optional[float],
    top_k: int = K_FTS,
) -> List[int]:
    """基于 SQLite FTS5 2-gram 的字面精确召回（带硬过滤）。"""
    terms = [t.strip() for t in _SPLIT_RE.split(str(query or "").strip()) if len(t.strip()) >= 2]
    if not terms:
        raw = str(query or "").strip()
        if not raw:
            return []
        terms = [raw]

    has_fts = search_index.ensure(conn, db_path, auto=True)

    where_clauses: List[str] = []
    params: List[Any] = []
    if in_stock:
        where_clauses.append("p.stock > 0")
    if audience == "kids":
        where_clauses.append("(p.subcategory LIKE '%童%' OR p.name LIKE '%儿童%' OR p.name LIKE '%童装%')")
    elif audience != "any":
        where_clauses.append("NOT (p.subcategory LIKE '%童%' OR p.name LIKE '%儿童%' OR p.name LIKE '%童装%')")
    if max_price is not None:
        where_clauses.append("p.price <= ?")
        params.append(float(max_price))
    if min_price is not None:
        where_clauses.append("p.price >= ?")
        params.append(float(min_price))
    extra_where = (" AND " + " AND ".join(where_clauses)) if where_clauses else ""

    def _run_fts(sub_terms: Sequence[str], limit: int) -> List[int]:
        if not has_fts:
            return []
        expr = search_index.match_expression(sub_terms)
        if not expr:
            return []
        sql = (
            f"SELECT p.id FROM {search_index._FTS_TABLE} f "
            f"JOIN products p ON p.id = f.rowid "
            f"WHERE {search_index._FTS_TABLE} MATCH ?{extra_where} "
            f"ORDER BY bm25({search_index._FTS_TABLE}) ASC, p.rating DESC "
            f"LIMIT ?"
        )
        try:
            rows = conn.execute(sql, [expr, *params, limit]).fetchall()
            return [int(r[0]) for r in rows]
        except sqlite3.DatabaseError:
            return []

    # 1. 先跑全词 AND
    hits = _run_fts(terms, top_k)
    if len(hits) >= 5 or len(terms) == 1:
        return hits[:top_k]

    # 2. 多词 AND 命中不足时，按单 token 补捞（按命中 token 数排序），避免“粗花呢 圆领 短外套 珍珠扣”过严导致 0 命中
    seen = set(hits)
    token_hit_counts: Dict[int, int] = {}
    for tok in terms:
        for pid in _run_fts([tok], top_k):
            if pid not in seen:
                token_hit_counts[pid] = token_hit_counts.get(pid, 0) + 1
    ranked_extra = sorted(token_hit_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    for pid, _ in ranked_extra:
        hits.append(pid)
        if len(hits) >= top_k:
            break
    return hits[:top_k]


def _load_products_by_ids(conn: sqlite3.Connection, ids: Sequence[int]) -> Dict[int, Dict[str, Any]]:
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"""
        SELECT id, name, category, subcategory, price, waterproof,
               brand, stock, description, rating, specs, lead_time_days
        FROM products
        WHERE id IN ({placeholders})
        """,
        list(ids),
    ).fetchall()
    result: Dict[int, Dict[str, Any]] = {}
    for row in rows:
        result[int(row["id"])] = dict(row)
    return result


def _passes_hard_specs(candidate: CandidateItem, must_specs: Dict[str, Any]) -> bool:
    """通用数值型物理红线核对（_max 表示实际值 <= 红线，_min 表示实际值 >= 红线）。"""
    if not must_specs:
        return False
    specs = candidate.specs or {}
    checked = 0
    for key, target in must_specs.items():
        if not isinstance(target, (int, float)):
            continue
        k = str(key).strip()
        if k.endswith("_max"):
            field = k[:-4]
            if field == "temp_c":
                field = "comfort_temp_c"
            val = specs.get(field)
            if not isinstance(val, (int, float)):
                return False
            checked += 1
            if float(val) > float(target):
                return False
        elif k.endswith("_min"):
            field = k[:-4]
            val = specs.get(field)
            if not isinstance(val, (int, float)):
                return False
            checked += 1
            if float(val) < float(target):
                return False
        elif k in {"comfort_temp_c", "wh", "cabin_size_inch", "weight_g"}:
            val = specs.get(k)
            if not isinstance(val, (int, float)):
                return False
            checked += 1
            if float(val) > float(target):
                return False
        elif k in {"waterproof_mm", "capacity_persons", "volume_l", "r_value", "load_kg", "lumen"}:
            val = specs.get(k)
            if not isinstance(val, (int, float)):
                return False
            checked += 1
            if float(val) < float(target):
                return False
    return checked > 0


def _fuse_and_rerank_need(
    need: ItemNeed,
    vec_hits_exact: List[Dict[str, Any]],
    fts_ids_exact: List[int],
    vec_hits_relaxed: List[Dict[str, Any]],
    fts_ids_relaxed: List[int],
    product_map: Dict[int, Dict[str, Any]],
    reranker: Optional[CrossEncoderReranker],
) -> List[CandidateItem]:
    # 聚合每个 product_id 的各路排名与分数
    merged: Dict[int, Dict[str, Any]] = {}

    def _ensure(pid: int, tier: str) -> Dict[str, Any]:
        entry = merged.get(pid)
        if entry is None:
            entry = {
                "vector_score": None,
                "vec_rank": None,
                "fts_rank": None,
                "tier": tier,
            }
            merged[pid] = entry
        elif tier == "exact":
            entry["tier"] = "exact"
        return entry

    for rank, hit in enumerate(vec_hits_exact, start=1):
        pid = int(hit["product_id"])
        entry = _ensure(pid, "exact")
        if entry["vec_rank"] is None or rank < entry["vec_rank"]:
            entry["vec_rank"] = rank
        score = float(hit["vector_score"])
        if entry["vector_score"] is None or score > entry["vector_score"]:
            entry["vector_score"] = score

    for rank, pid in enumerate(fts_ids_exact, start=1):
        entry = _ensure(int(pid), "exact")
        if entry["fts_rank"] is None or rank < entry["fts_rank"]:
            entry["fts_rank"] = rank

    for rank, hit in enumerate(vec_hits_relaxed, start=1):
        pid = int(hit["product_id"])
        entry = _ensure(pid, "relaxed")
        offset_rank = rank + K_VEC
        if entry["vec_rank"] is None or offset_rank < entry["vec_rank"]:
            entry["vec_rank"] = offset_rank
        score = float(hit["vector_score"])
        if entry["vector_score"] is None or score > entry["vector_score"]:
            entry["vector_score"] = score

    for rank, pid in enumerate(fts_ids_relaxed, start=1):
        entry = _ensure(int(pid), "relaxed")
        offset_rank = rank + K_FTS
        if entry["fts_rank"] is None or offset_rank < entry["fts_rank"]:
            entry["fts_rank"] = offset_rank

    # 计算 RRF 分数并加载商品详情，同时复核人群硬门禁
    candidates: List[CandidateItem] = []
    for pid, meta in merged.items():
        row = product_map.get(pid)
        if not row:
            continue
        specs = parse_specs(row.get("specs"))
        is_kids, _ = infer_kids_and_audience(row, specs)
        if need.hard_filters.audience not in {"kids", "any"} and is_kids:
            continue
        if need.hard_filters.in_stock and int(row.get("stock") or 0) <= 0:
            continue

        rrf = 0.0
        if meta["vec_rank"] is not None:
            rrf += 1.0 / (RRF_K + meta["vec_rank"])
        if meta["fts_rank"] is not None:
            rrf += 1.0 / (RRF_K + meta["fts_rank"])
        if meta["tier"] == "exact":
            rrf += EXACT_PRIOR_BONUS

        candidates.append(
            CandidateItem(
                product_id=pid,
                name=str(row.get("name") or ""),
                brand=str(row.get("brand") or ""),
                category=str(row.get("category") or ""),
                subcategory=str(row.get("subcategory") or ""),
                price=float(row.get("price") or 0.0),
                stock=int(row.get("stock") or 0),
                rating=float(row.get("rating") or 0.0),
                lead_time_days=int(row.get("lead_time_days") or 3),
                specs=specs,
                description=str(row.get("description") or ""),
                vector_score=meta["vector_score"],
                fts_rank=meta["fts_rank"],
                rrf_score=round(rrf, 6),
                retrieval_tier=meta["tier"],
            )
        )

    candidates.sort(
        key=lambda c: (
            -c.rrf_score,
            -(c.vector_score or 0.0),
            -c.rating,
            c.product_id,
        )
    )
    top15 = candidates[:RRF_TOP_N]
    if not top15:
        return []

    # 第 3 级：Cross-Encoder Rerank 精排（若启用）
    rerank_query = f"{need.name} {need.style_notes} {' '.join(need.exact_queries)}".strip()
    if reranker is not None and getattr(reranker, "model", None) is not None:
        docs = [
            {
                "product_id": c.product_id,
                "content": f"{c.brand} {c.name} {c.category}/{c.subcategory} {c.description} {format_specs_kv(c.specs)}",
                "score": 1.0 - (c.vector_score or 0.0),
            }
            for c in top15
        ]
        reranked = reranker.rerank(rerank_query, docs, top_n=len(top15))
        by_id = {c.product_id: c for c in top15}
        ordered: List[CandidateItem] = []
        for item in reranked:
            cand = by_id[int(item["product_id"])]
            cand.rerank_score = float(item.get("rerank_score") or 0.0)
            ordered.append(cand)
        top15 = ordered
    else:
        # 确定性轻量精排：在 RRF 基础上对 exact_queries 关键词命中做微调
        query_tokens = [t for t in _SPLIT_RE.split(rerank_query) if len(t) >= 2]
        for c in top15:
            blob = f"{c.brand} {c.name} {c.subcategory} {c.description} {format_specs_kv(c.specs)}"
            kw_hit = sum(1 for t in query_tokens if t in blob) / max(1, len(query_tokens))
            c.rerank_score = round(c.rrf_score * 10.0 + kw_hit * 0.35 + (c.vector_score or 0.0) * 0.25, 6)
        top15.sort(key=lambda c: (-(c.rerank_score or 0.0), -c.rrf_score, c.product_id))

    # 硬规格预保护：若有数值硬指标，把达标候选优先保留进 Top 5（但不删光）
    if need.must_specs:
        passing = [c for c in top15 if _passes_hard_specs(c, need.must_specs)]
        if passing:
            passing_ids = {c.product_id for c in passing}
            others = [c for c in top15 if c.product_id not in passing_ids]
            return (passing + others)[:RERANK_TOP_N]

    return top15[:RERANK_TOP_N]


class HybridProductRetriever:
    """4 级混合召回漏斗（Vector + FTS5 + Auto-Relax + RRF + Rerank）。"""

    def __init__(
        self,
        *,
        db_path: Optional[str | Path] = None,
        vector_index: Optional[ProductVectorIndex] = None,
        reranker: Optional[CrossEncoderReranker] = None,
        embeddings: Any = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self._vector_index = vector_index
        self._reranker = reranker
        self._embeddings = embeddings
        self._reranker_loaded = reranker is not None

    def _get_vector_index(self) -> ProductVectorIndex:
        if self._vector_index is None:
            self._vector_index = ProductVectorIndex(embeddings=self._embeddings)
        return self._vector_index

    def _get_reranker(self) -> Optional[CrossEncoderReranker]:
        if not self._reranker_loaded:
            self._reranker_loaded = True
            try:
                self._reranker = create_reranker()
            except Exception:
                self._reranker = None
        return self._reranker

    def _batch_embed(self, texts: List[str]) -> Optional[List[List[float]]]:
        if not texts:
            return []
        try:
            vidx = self._get_vector_index()
            emb = self._embeddings or vidx._get_embeddings()
            return emb.embed_documents(texts)
        except Exception:
            return None

    def retrieve_sync(
        self,
        needs: Sequence[ItemNeed],
    ) -> Tuple[Dict[str, List[CandidateItem]], Dict[str, Any]]:
        started = time.perf_counter()
        if not needs:
            return {}, {"needs_count": 0, "total_recalled": 0, "relaxed_count": 0, "elapsed_ms": 0.0}

        vidx = self._get_vector_index()
        has_vectors = vidx.count() > 0

        # 1. 打包所有 exact_queries → 1 次 batch Embedding
        exact_texts: List[str] = []
        exact_spans: List[Tuple[int, int]] = []
        for need in needs:
            s = len(exact_texts)
            exact_texts.extend(need.exact_queries)
            exact_spans.append((s, len(exact_texts)))

        exact_vecs = self._batch_embed(exact_texts) if has_vectors else None

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            vec_exact_by_need: Dict[str, List[Dict[str, Any]]] = {}
            fts_exact_by_need: Dict[str, List[int]] = {}
            need_relax_indices: List[int] = []

            for idx, need in enumerate(needs):
                s, e = exact_spans[idx]
                hf = need.hard_filters
                # 向量路
                v_hits: List[Dict[str, Any]] = []
                if exact_vecs is not None and e > s:
                    batch_res = vidx.query_by_vectors(
                        exact_vecs[s:e],
                        top_k=K_VEC,
                        in_stock=hf.in_stock,
                        audience=hf.audience,
                        max_price=hf.max_price,
                        min_price=hf.min_price,
                    )
                    best_by_pid: Dict[int, Dict[str, Any]] = {}
                    for q_hits in batch_res:
                        for h in q_hits:
                            pid = int(h["product_id"])
                            prev = best_by_pid.get(pid)
                            if prev is None or h["vector_score"] > prev["vector_score"]:
                                best_by_pid[pid] = h
                    v_hits = sorted(best_by_pid.values(), key=lambda h: -h["vector_score"])[:K_VEC]
                vec_exact_by_need[need.need_id] = v_hits

                # 字面路 FTS5
                f_ids: List[int] = []
                seen_f: set[int] = set()
                for q in need.exact_queries:
                    for pid in _fts_recall_single_query(
                        conn,
                        str(self.db_path),
                        q,
                        in_stock=hf.in_stock,
                        audience=hf.audience,
                        max_price=hf.max_price,
                        min_price=hf.min_price,
                        top_k=K_FTS,
                    ):
                        if pid not in seen_f:
                            seen_f.add(pid)
                            f_ids.append(pid)
                fts_exact_by_need[need.need_id] = f_ids[:K_FTS]

                # 判断是否需要触发自动放宽补捞
                good_ids = {int(h["product_id"]) for h in v_hits if float(h["vector_score"]) >= RELAX_SIM_THRESHOLD}
                good_ids.update(f_ids)
                if len(good_ids) < MIN_EXACT_GOOD_HITS and need.relaxed_queries:
                    need_relax_indices.append(idx)

            # 2. 最多 1 次额外 batch Embedding 跑放宽补捞
            vec_relaxed_by_need: Dict[str, List[Dict[str, Any]]] = {n.need_id: [] for n in needs}
            fts_relaxed_by_need: Dict[str, List[int]] = {n.need_id: [] for n in needs}

            if need_relax_indices:
                relax_texts: List[str] = []
                relax_spans: Dict[int, Tuple[int, int]] = {}
                for idx in need_relax_indices:
                    s = len(relax_texts)
                    relax_texts.extend(needs[idx].relaxed_queries)
                    relax_spans[idx] = (s, len(relax_texts))
                relax_vecs = self._batch_embed(relax_texts) if has_vectors else None

                for idx in need_relax_indices:
                    need = needs[idx]
                    hf = need.hard_filters
                    s, e = relax_spans[idx]
                    if relax_vecs is not None and e > s:
                        batch_res = vidx.query_by_vectors(
                            relax_vecs[s:e],
                            top_k=K_VEC,
                            in_stock=hf.in_stock,
                            audience=hf.audience,
                            max_price=hf.max_price,
                            min_price=hf.min_price,
                        )
                        best_by_pid = {}
                        for q_hits in batch_res:
                            for h in q_hits:
                                pid = int(h["product_id"])
                                prev = best_by_pid.get(pid)
                                if prev is None or h["vector_score"] > prev["vector_score"]:
                                    best_by_pid[pid] = h
                        vec_relaxed_by_need[need.need_id] = sorted(
                            best_by_pid.values(), key=lambda h: -h["vector_score"]
                        )[:K_VEC]

                    f_ids = []
                    seen_f = set()
                    for q in need.relaxed_queries:
                        for pid in _fts_recall_single_query(
                            conn,
                            str(self.db_path),
                            q,
                            in_stock=hf.in_stock,
                            audience=hf.audience,
                            max_price=hf.max_price,
                            min_price=hf.min_price,
                            top_k=K_FTS,
                        ):
                            if pid not in seen_f:
                                seen_f.add(pid)
                                f_ids.append(pid)
                    fts_relaxed_by_need[need.need_id] = f_ids[:K_FTS]

            # 3. 一次性加载所有召回商品详情
            all_pids: set[int] = set()
            for need in needs:
                nid = need.need_id
                all_pids.update(int(h["product_id"]) for h in vec_exact_by_need[nid])
                all_pids.update(fts_exact_by_need[nid])
                all_pids.update(int(h["product_id"]) for h in vec_relaxed_by_need[nid])
                all_pids.update(fts_relaxed_by_need[nid])
            product_map = _load_products_by_ids(conn, sorted(all_pids))
        finally:
            conn.close()

        # 4. RRF + Rerank Top 5
        reranker = self._get_reranker()
        candidates_by_need: Dict[str, List[CandidateItem]] = {}
        per_need_stats: Dict[str, Dict[str, Any]] = {}
        relax_set = {needs[i].need_id for i in need_relax_indices}
        for need in needs:
            nid = need.need_id
            fused = _fuse_and_rerank_need(
                need,
                vec_exact_by_need[nid],
                fts_exact_by_need[nid],
                vec_relaxed_by_need[nid],
                fts_relaxed_by_need[nid],
                product_map,
                reranker,
            )
            candidates_by_need[nid] = fused
            per_need_stats[nid] = {
                "need_name": need.name,
                "exact_queries": list(need.exact_queries),
                "relaxed_queries": list(need.relaxed_queries),
                "vec_count": len(vec_exact_by_need[nid]) + len(vec_relaxed_by_need[nid]),
                "fts_count": len(fts_exact_by_need[nid]) + len(fts_relaxed_by_need[nid]),
                "relaxed": nid in relax_set,
                "top_candidates": [
                    {
                        "product_id": c.product_id,
                        "name": c.name,
                        "price": c.price,
                        "vector_score": round(float(c.vector_score), 3) if c.vector_score is not None else None,
                        "fts_rank": c.fts_rank,
                        "rrf_score": round(float(c.rrf_score), 4),
                        "rerank_score": round(float(c.rerank_score), 3) if c.rerank_score is not None else None,
                        "tier": c.retrieval_tier,
                    }
                    for c in fused[:3]
                ],
            }

        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 1)
        trace = {
            "needs_count": len(needs),
            "total_recalled": len(all_pids),
            "relaxed_count": len(need_relax_indices),
            "relaxed_needs": [needs[i].name for i in need_relax_indices],
            "vector_enabled": has_vectors and exact_vecs is not None,
            "reranker_enabled": bool(reranker is not None and getattr(reranker, "model", None) is not None),
            "elapsed_ms": elapsed_ms,
            "per_need_stats": per_need_stats,
        }
        return candidates_by_need, trace

    async def retrieve(
        self,
        needs: Sequence[ItemNeed],
    ) -> Tuple[Dict[str, List[CandidateItem]], Dict[str, Any]]:
        return await asyncio.to_thread(self.retrieve_sync, needs)
