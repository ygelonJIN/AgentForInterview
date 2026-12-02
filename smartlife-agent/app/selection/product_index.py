"""商品向量索引（ChromaDB `products_v1` collection，0 LLM Token 入库）。

设计要点：
1. 与现有 RAG 知识库共用 `chroma_db/` 持久化目录，但使用独立 collection `products_v1`
   与独立清单 `products_v1_manifest.json`，互不干扰；
2. 采用 `cosine` 距离，查询返回余弦相似度 `vector_score ∈ [0, 1]`；
3. metadata 固化 `product_id / category / subcategory / price / stock / is_kids / audience / content_hash`，
   召回阶段直接下推 `stock > 0` 与童装门禁 `is_kids == False`；
4. 基于 `content_hash`（MD5）实现增量同步与断点续跑，仅对新增或变更商品调 Embedding API。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import chromadb

from app.config import create_embeddings, get_embedding_identity

PRODUCT_COLLECTION_NAME = "products_v1"
_MANIFEST_FILENAME = "products_v1_manifest.json"
_KIDS_HINTS = ("童装", "儿童", "宝宝", "幼童", "亲子")

_DEFAULT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PERSIST_DIR = _DEFAULT_ROOT / "chroma_db"
DEFAULT_DB_PATH = _DEFAULT_ROOT / "data" / "products.db"


def parse_specs(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                return loaded
        except (TypeError, ValueError):
            pass
    return {}


def infer_kids_and_audience(row: Dict[str, Any], specs: Dict[str, Any]) -> Tuple[bool, str]:
    is_kids_raw = specs.get("is_kids")
    audience_raw = str(specs.get("audience") or "").strip()

    if isinstance(is_kids_raw, bool):
        is_kids = is_kids_raw
    else:
        haystack = f"{row.get('category', '')} {row.get('subcategory', '')} {row.get('name', '')}"
        is_kids = any(hint in haystack for hint in _KIDS_HINTS)

    if audience_raw in {"adult_female", "adult_male", "adult_unisex", "kids"}:
        audience = audience_raw
    elif is_kids:
        audience = "kids"
    else:
        sub = str(row.get("subcategory") or "")
        name = str(row.get("name") or "")
        if "女" in sub or "女士" in name or "连衣裙" in name or "半身裙" in name:
            audience = "adult_female"
        elif "男" in sub or "男士" in name:
            audience = "adult_male"
        else:
            audience = "adult_unisex"

    if audience == "kids":
        is_kids = True
    return is_kids, audience


def format_specs_kv(specs: Dict[str, Any]) -> str:
    ignored = {"is_kids", "audience"}
    parts = [
        f"{k}={v}"
        for k, v in sorted(specs.items())
        if k not in ignored and v not in (None, "")
    ]
    return " ".join(parts) if parts else "无"


def build_product_document(row: Dict[str, Any]) -> str:
    """0 LLM Token 入库文本拼接模板。"""
    specs = parse_specs(row.get("specs"))
    _, audience = infer_kids_and_audience(row, specs)
    brand = str(row.get("brand") or "").strip()
    name = str(row.get("name") or "").strip()
    category = str(row.get("category") or "").strip()
    subcategory = str(row.get("subcategory") or "").strip()
    description = str(row.get("description") or "").strip()
    specs_kv = format_specs_kv(specs)
    return (
        f"{brand} {name} | 类目:{category}/{subcategory} | "
        f"人群:{audience} | 属性:{specs_kv} | 描述:{description}"
    ).strip()


def build_product_metadata(row: Dict[str, Any], document: Optional[str] = None) -> Dict[str, Any]:
    specs = parse_specs(row.get("specs"))
    is_kids, audience = infer_kids_and_audience(row, specs)
    doc = document if document is not None else build_product_document(row)
    stock = int(row.get("stock") or 0)
    price = float(row.get("price") or 0.0)
    category = str(row.get("category") or "")
    subcategory = str(row.get("subcategory") or "")
    pid = int(row["id"])

    hash_src = json.dumps(
        {
            "doc": doc,
            "price": price,
            "stock": stock,
            "is_kids": is_kids,
            "audience": audience,
            "category": category,
            "subcategory": subcategory,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    content_hash = hashlib.md5(hash_src.encode("utf-8")).hexdigest()
    return {
        "product_id": pid,
        "category": category,
        "subcategory": subcategory,
        "price": price,
        "stock": stock,
        "is_kids": bool(is_kids),
        "audience": audience,
        "content_hash": content_hash,
    }


def _build_where_filter(
    *,
    in_stock: bool = True,
    audience: str = "adult_unisex",
    max_price: Optional[float] = None,
    min_price: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    clauses: List[Dict[str, Any]] = []
    if in_stock:
        clauses.append({"stock": {"$gt": 0}})
    if audience == "kids":
        clauses.append({"is_kids": True})
    elif audience != "any":
        clauses.append({"is_kids": False})
    if max_price is not None:
        clauses.append({"price": {"$lte": float(max_price)}})
    if min_price is not None:
        clauses.append({"price": {"$gte": float(min_price)}})

    if not clauses:
        return None
    if len(clauses) == 1:
        return clauses[0]
    return {"$and": clauses}


def _load_products_from_sqlite(db_path: Path) -> List[Dict[str, Any]]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT id, name, category, subcategory, price, waterproof,
                   brand, stock, description, rating, specs, lead_time_days
            FROM products
            ORDER BY id
            """
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


class ProductVectorIndex:
    """面向 6000–50 万级商品的 ChromaDB 向量索引。"""

    def __init__(
        self,
        persist_dir: Optional[str | Path] = None,
        collection_name: str = PRODUCT_COLLECTION_NAME,
        embeddings: Any = None,
    ) -> None:
        resolved_dir = Path(persist_dir) if persist_dir else DEFAULT_PERSIST_DIR
        resolved_dir.mkdir(parents=True, exist_ok=True)
        self.persist_dir = Path(os.path.realpath(str(resolved_dir)))
        self.collection_name = collection_name
        self._embeddings = embeddings
        self._client = chromadb.PersistentClient(path=str(self.persist_dir))
        self._collection = self._get_or_create_collection()

    def _get_or_create_collection(self):
        return self._client.get_or_create_collection(
            name=self.collection_name,
            metadata={"hnsw:space": "cosine"},
        )

    @property
    def manifest_path(self) -> Path:
        return self.persist_dir / _MANIFEST_FILENAME

    def _write_manifest(self, dimension: Optional[int] = None) -> None:
        payload = {
            **get_embedding_identity(),
            "collection_name": self.collection_name,
            "dimension": dimension,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        self.manifest_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def _get_embeddings(self):
        if self._embeddings is None:
            self._embeddings = create_embeddings()
        return self._embeddings

    def count(self) -> int:
        return int(self._collection.count())

    def stats(self, db_path: Optional[str | Path] = None) -> Dict[str, Any]:
        target_db = Path(db_path) if db_path else DEFAULT_DB_PATH
        db_total = 0
        missing = 0
        stale = 0
        if target_db.exists():
            rows = _load_products_from_sqlite(target_db)
            db_total = len(rows)
            existing = self._existing_hashes()
            expected_ids = set()
            for row in rows:
                sid = str(row["id"])
                expected_ids.add(sid)
                meta = build_product_metadata(row)
                if existing.get(sid) != meta["content_hash"]:
                    missing += 1
            stale = len(set(existing.keys()) - expected_ids)
        return {
            "collection": self.collection_name,
            "persist_dir": str(self.persist_dir),
            "indexed_count": self.count(),
            "db_total": db_total,
            "need_upsert": missing,
            "stale_ids": stale,
        }

    def _existing_hashes(self) -> Dict[str, str]:
        total = self.count()
        if total == 0:
            return {}
        result: Dict[str, str] = {}
        page = 2000
        for offset in range(0, total, page):
            chunk = self._collection.get(
                limit=page,
                offset=offset,
                include=["metadatas"],
            )
            ids = chunk.get("ids") or []
            metas = chunk.get("metadatas") or []
            for doc_id, meta in zip(ids, metas):
                result[str(doc_id)] = str((meta or {}).get("content_hash") or "")
        return result

    def _embed_with_retry(self, texts: List[str], retries: int = 3) -> List[List[float]]:
        emb = self._get_embeddings()
        last_exc: Optional[Exception] = None
        for attempt in range(retries):
            try:
                return emb.embed_documents(texts)
            except Exception as exc:
                last_exc = exc
                time.sleep(min(4.0, 0.8 * (attempt + 1)))
        raise RuntimeError(f"Embedding 批量请求失败（已重试 {retries} 次）：{last_exc}") from last_exc

    def sync_from_sqlite(
        self,
        db_path: Optional[str | Path] = None,
        *,
        full: bool = False,
        batch_size: int = 60,
        max_workers: int = 4,
        progress_cb: Optional[Callable[[int, int], None]] = None,
    ) -> Dict[str, Any]:
        """从 SQLite 同步商品到 ChromaDB（支持增量更新与断点续跑）。"""
        started = time.perf_counter()
        target_db = Path(db_path) if db_path else DEFAULT_DB_PATH
        rows = _load_products_from_sqlite(target_db)

        if full:
            try:
                self._client.delete_collection(self.collection_name)
            except Exception:
                pass
            self._collection = self._get_or_create_collection()
            existing: Dict[str, str] = {}
        else:
            existing = self._existing_hashes()

        to_upsert: List[Tuple[str, str, Dict[str, Any]]] = []
        current_ids: set[str] = set()
        for row in rows:
            sid = str(row["id"])
            current_ids.add(sid)
            doc = build_product_document(row)
            meta = build_product_metadata(row, document=doc)
            if existing.get(sid) != meta["content_hash"]:
                to_upsert.append((sid, doc, meta))

        stale_ids = sorted(set(existing.keys()) - current_ids)
        if stale_ids:
            for idx in range(0, len(stale_ids), 500):
                self._collection.delete(ids=stale_ids[idx : idx + 500])

        total_pending = len(to_upsert)
        written = 0
        dimension: Optional[int] = None

        if total_pending > 0:
            # 将待写入切分为每组 batch_size 条；内部每个子批最多 10 条（兼容 DashScope 限额）
            # 使用线程池并发调 Embedding，主线程有序 upsert 到 ChromaDB（保证线程安全与断点续跑）
            sub_chunk_size = 10
            for start in range(0, total_pending, batch_size):
                group = to_upsert[start : start + batch_size]
                sub_batches = [
                    group[i : i + sub_chunk_size]
                    for i in range(0, len(group), sub_chunk_size)
                ]
                vectors_by_idx: Dict[int, List[List[float]]] = {}
                workers = max(1, min(max_workers, len(sub_batches)))
                if workers == 1:
                    for b_idx, sb in enumerate(sub_batches):
                        vectors_by_idx[b_idx] = self._embed_with_retry([item[1] for item in sb])
                else:
                    with ThreadPoolExecutor(max_workers=workers) as pool:
                        futures = {
                            pool.submit(self._embed_with_retry, [item[1] for item in sb]): b_idx
                            for b_idx, sb in enumerate(sub_batches)
                        }
                        for fut in as_completed(futures):
                            b_idx = futures[fut]
                            vectors_by_idx[b_idx] = fut.result()

                ids_batch: List[str] = []
                docs_batch: List[str] = []
                metas_batch: List[Dict[str, Any]] = []
                embs_batch: List[List[float]] = []
                for b_idx, sb in enumerate(sub_batches):
                    vecs = vectors_by_idx[b_idx]
                    for (sid, doc, meta), vec in zip(sb, vecs):
                        ids_batch.append(sid)
                        docs_batch.append(doc)
                        metas_batch.append(meta)
                        embs_batch.append(vec)
                        if dimension is None and vec:
                            dimension = len(vec)

                self._collection.upsert(
                    ids=ids_batch,
                    documents=docs_batch,
                    metadatas=metas_batch,
                    embeddings=embs_batch,
                )
                written += len(ids_batch)
                if progress_cb:
                    progress_cb(written, total_pending)

        self._write_manifest(dimension=dimension)
        elapsed = time.perf_counter() - started
        return {
            "db_total": len(rows),
            "written": written,
            "skipped": len(rows) - total_pending,
            "deleted": len(stale_ids),
            "indexed_total": self.count(),
            "elapsed_seconds": round(elapsed, 2),
        }

    def query_by_vectors(
        self,
        query_vectors: Sequence[Sequence[float]],
        *,
        top_k: int = 20,
        in_stock: bool = True,
        audience: str = "adult_unisex",
        max_price: Optional[float] = None,
        min_price: Optional[float] = None,
    ) -> List[List[Dict[str, Any]]]:
        """按已计算的向量批量检索，返回每条查询的候选列表（含 vector_score）。"""
        if not query_vectors or self.count() == 0:
            return [[] for _ in query_vectors]

        where = _build_where_filter(
            in_stock=in_stock,
            audience=audience,
            max_price=max_price,
            min_price=min_price,
        )
        kwargs: Dict[str, Any] = {
            "query_embeddings": [list(v) for v in query_vectors],
            "n_results": max(1, min(top_k, self.count())),
            "include": ["metadatas", "distances"],
        }
        if where is not None:
            kwargs["where"] = where

        try:
            raw = self._collection.query(**kwargs)
        except Exception:
            # 当过滤后条数少于 n_results 时 Chroma 可能抛异常，保守回退
            return [[] for _ in query_vectors]

        all_ids = raw.get("ids") or []
        all_metas = raw.get("metadatas") or []
        all_dists = raw.get("distances") or []

        results: List[List[Dict[str, Any]]] = []
        for ids, metas, dists in zip(all_ids, all_metas, all_dists):
            hits: List[Dict[str, Any]] = []
            for doc_id, meta, dist in zip(ids or [], metas or [], dists or []):
                sim = max(0.0, min(1.0, 1.0 - float(dist)))
                pid = int((meta or {}).get("product_id", doc_id))
                hits.append(
                    {
                        "product_id": pid,
                        "vector_score": round(sim, 6),
                        "metadata": dict(meta or {}),
                    }
                )
            results.append(hits)
        return results

    def search_texts(
        self,
        queries: Sequence[str],
        *,
        top_k: int = 20,
        in_stock: bool = True,
        audience: str = "adult_unisex",
        max_price: Optional[float] = None,
        min_price: Optional[float] = None,
    ) -> List[List[Dict[str, Any]]]:
        """便捷文本检索接口：批量计算查询向量后召回。"""
        clean = [str(q or "").strip() for q in queries]
        if not clean:
            return []
        emb = self._get_embeddings()
        vectors = emb.embed_documents(clean)
        return self.query_by_vectors(
            vectors,
            top_k=top_k,
            in_stock=in_stock,
            audience=audience,
            max_price=max_price,
            min_price=min_price,
        )
