"""测试商品向量索引（app/selection/product_index.py）。"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import List

from app.selection.product_index import ProductVectorIndex, build_product_document


class _FakeEmbeddings:
    """确定性低维向量：按关键词映射到固定坐标轴，便于离线测 cosine 排序。"""

    AXES = ("毛衣", "黑色", "风衣", "立领", "粗花呢", "儿童", "睡袋", "帐篷")

    def __init__(self) -> None:
        self.calls: List[List[str]] = []

    def _vec(self, text: str) -> List[float]:
        vec = [1.0 if kw in text else 0.05 for kw in self.AXES]
        return vec

    def embed_documents(self, texts: List[str]) -> List[List[float]]:
        self.calls.append(list(texts))
        return [self._vec(t) for t in texts]

    def embed_query(self, text: str) -> List[float]:
        return self._vec(text)


def _create_mini_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            category TEXT NOT NULL,
            subcategory TEXT,
            price REAL NOT NULL,
            waterproof BOOLEAN DEFAULT 0,
            brand TEXT,
            stock INTEGER DEFAULT 100,
            description TEXT,
            rating REAL DEFAULT 0,
            specs TEXT,
            lead_time_days INTEGER DEFAULT 3
        );
        """
    )
    rows = [
        ("优衣库 黑色纯羊毛毛衣", "服装", "女装", 299.0, 0, "优衣库", 50, "黑色美利奴羊毛毛衣", 4.7,
         json.dumps({"color": "黑色", "material": "羊毛", "audience": "adult_female", "is_kids": False}, ensure_ascii=False), 3),
        ("巴拉巴拉 黑色儿童纯棉毛衣", "服装", "童装", 99.0, 0, "巴拉巴拉", 80, "黑色儿童针织毛衣", 4.6,
         json.dumps({"color": "黑色", "audience": "kids", "is_kids": True}, ensure_ascii=False), 2),
        ("ZARA 黑色立领防风长款风衣", "服装", "女装", 599.0, 1, "ZARA", 0, "立领防风风衣（缺货）", 4.8,
         json.dumps({"color": "黑色", "collar": "立领", "audience": "adult_female", "is_kids": False}, ensure_ascii=False), 3),
        ("UR 米白色粗花呢短外套", "服装", "女装", 499.0, 0, "UR", 40, "粗花呢圆领编织短外套", 4.7,
         json.dumps({"color": "米白色", "material": "粗花呢", "audience": "adult_female", "is_kids": False}, ensure_ascii=False), 3),
    ]
    conn.executemany(
        """
        INSERT INTO products (name, category, subcategory, price, waterproof, brand, stock, description, rating, specs, lead_time_days)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
        """,
        rows,
    )
    conn.commit()
    conn.close()


def test_sync_incremental_and_filters(tmp_path: Path) -> None:
    db_path = tmp_path / "products.db"
    chroma_dir = tmp_path / "chroma"
    _create_mini_db(db_path)

    emb = _FakeEmbeddings()
    index = ProductVectorIndex(persist_dir=chroma_dir, embeddings=emb)

    # 首次全量同步
    res1 = index.sync_from_sqlite(db_path, batch_size=10, max_workers=1)
    assert res1["written"] == 4
    assert res1["skipped"] == 0
    assert index.count() == 4
    assert len(emb.calls) == 1

    # 二次增量同步：无变化应 0 次 Embedding 调用
    res2 = index.sync_from_sqlite(db_path, batch_size=10, max_workers=1)
    assert res2["written"] == 0
    assert res2["skipped"] == 4
    assert len(emb.calls) == 1

    # 成人检索“黑色毛衣”：应命中成人黑色毛衣，绝不返回童装与缺货商品
    hits = index.search_texts(["黑色毛衣"], top_k=10, in_stock=True, audience="adult_female")[0]
    pids = [h["product_id"] for h in hits]
    assert 1 in pids
    assert 2 not in pids  # 童装被硬门禁拦下
    assert 3 not in pids  # stock=0 被硬过滤拦下
    assert hits[0]["product_id"] == 1
    assert hits[0]["vector_score"] > 0.9

    # 儿童检索：只返回童装
    kids_hits = index.search_texts(["黑色毛衣"], top_k=10, in_stock=True, audience="kids")[0]
    assert [h["product_id"] for h in kids_hits] == [2]


def test_build_product_document_contains_objective_fields() -> None:
    doc = build_product_document(
        {
            "id": 10,
            "brand": "UR",
            "name": "米白色粗花呢短外套",
            "category": "服装",
            "subcategory": "女装",
            "description": "粗花呢面料，圆领短款",
            "specs": json.dumps({"color": "米白色", "material": "粗花呢", "collar": "圆领", "audience": "adult_female", "is_kids": False}, ensure_ascii=False),
        }
    )
    assert "UR 米白色粗花呢短外套" in doc
    assert "类目:服装/女装" in doc
    assert "人群:adult_female" in doc
    assert "material=粗花呢" in doc
    assert "collar=圆领" in doc
