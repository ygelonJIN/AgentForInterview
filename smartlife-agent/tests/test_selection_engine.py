"""统一选品引擎离线单元测试（零外网、零真实 LLM 调用）。"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import List

from app.selection.engine import SelectionEngine
from app.selection.product_index import ProductVectorIndex


class _FakeEmbeddings:
    AXES = ("粗花呢", "短外套", "半身裙", "连衣裙", "风衣", "立领", "翻领", "黑色", "毛衣", "睡袋", "儿童", "汉服")

    def _vec(self, text: str) -> List[float]:
        return [1.0 if kw in text else 0.05 for kw in self.AXES]

    def embed_documents(self, texts: List[str]) -> List[List[float]]:
        return [self._vec(t) for t in texts]

    def embed_query(self, text: str) -> List[float]:
        return self._vec(text)


class _StubLLM:
    def __init__(self, payload: dict) -> None:
        self.payload = payload

    async def ainvoke(self, messages):
        return SimpleNamespace(content=json.dumps(self.payload, ensure_ascii=False))


def _seed_db(db_path: Path) -> None:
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
        ("UR 米白色粗花呢短外套", "服装", "女装", 459.0, 0, "UR", 50, "粗花呢圆领编织短外套配珍珠扣", 4.8,
         json.dumps({"color": "米白色", "material": "粗花呢", "collar": "圆领", "audience": "adult_female", "is_kids": False}, ensure_ascii=False), 3),
        ("UR 黑色粗花呢高腰半身裙", "服装", "女装", 249.0, 0, "UR", 60, "粗花呢高腰A字半身裙", 4.7,
         json.dumps({"color": "黑色", "material": "粗花呢", "audience": "adult_female", "is_kids": False}, ensure_ascii=False), 3),
        ("ZARA 卡其色翻领长款风衣", "服装", "女装", 599.0, 1, "ZARA", 40, "防风防泼水翻领长款风衣", 4.6,
         json.dumps({"color": "卡其色", "collar": "翻领", "audience": "adult_female", "is_kids": False}, ensure_ascii=False), 3),
        ("巴拉巴拉 黑色儿童毛衣", "服装", "童装", 89.0, 0, "巴拉巴拉", 90, "黑色儿童针织毛衣", 4.7,
         json.dumps({"color": "黑色", "audience": "kids", "is_kids": True}, ensure_ascii=False), 2),
        ("优衣库 黑色美利奴羊毛毛衣", "服装", "男装", 299.0, 0, "优衣库", 70, "100%美利奴羊毛套头毛衣", 4.8,
         json.dumps({"color": "黑色", "material": "羊毛", "audience": "adult_male", "is_kids": False}, ensure_ascii=False), 2),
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


def test_selection_engine_outfit_mutex_and_substitute_and_no_match(tmp_path: Path) -> None:
    db_path = tmp_path / "products.db"
    chroma_dir = tmp_path / "chroma"
    _seed_db(db_path)

    emb = _FakeEmbeddings()
    vidx = ProductVectorIndex(persist_dir=chroma_dir, embeddings=emb)
    vidx.sync_from_sqlite(db_path, batch_size=10, max_workers=1)

    planner_payload = {
        "styling_plan_summary": "法式优雅风格推荐粗花呢短外套配高腰半身裙，或单穿粗花呢连衣裙。",
        "total_budget": 800,
        "needs": [
            {
                "need_id": "need_1",
                "name": "粗花呢连衣裙",
                "group_id": "outfit_1",
                "option_id": "onepiece",
                "priority": "user_requested",
                "qty": 1,
                "hard_filters": {"audience": "adult_female", "in_stock": True},
                "exact_queries": ["粗花呢 连衣裙"],
                "relaxed_queries": ["收腰 连衣裙"],
            },
            {
                "need_id": "need_2",
                "name": "粗花呢短外套",
                "group_id": "outfit_1",
                "option_id": "combo",
                "priority": "user_requested",
                "qty": 1,
                "hard_filters": {"audience": "adult_female", "in_stock": True},
                "exact_queries": ["粗花呢 圆领 短外套"],
                "relaxed_queries": ["毛呢 短外套"],
            },
            {
                "need_id": "need_3",
                "name": "粗花呢高腰半身裙",
                "group_id": "outfit_1",
                "option_id": "combo",
                "priority": "user_requested",
                "qty": 1,
                "hard_filters": {"audience": "adult_female", "in_stock": True},
                "exact_queries": ["粗花呢 高腰 半身裙"],
                "relaxed_queries": ["高腰 半身裙"],
            },
        ],
    }

    judge_payload = {
        "selected_options": {"outfit_1": "combo"},
        "decisions": [
            {"need_id": "need_1", "match_status": "no_match", "selected_product_id": None, "external_advice": "站外搜粗花呢连衣裙"},
            {"need_id": "need_2", "match_status": "exact", "selected_product_id": 1, "match_reason": "粗花呢短外套精准命中"},
            {"need_id": "need_3", "match_status": "exact", "selected_product_id": 2, "match_reason": "粗花呢高腰半身裙精准命中"},
        ],
    }

    engine = SelectionEngine(
        db_path=db_path,
        vector_index=vidx,
        embeddings=emb,
        planner_llm_factory=lambda: _StubLLM(planner_payload),
        judge_llm_factory=lambda: _StubLLM(judge_payload),
    )

    res = asyncio.run(engine.select("需要一套法式小香风，预算800"))
    # 互斥组只保留 combo 的两件
    assert len(res.decisions) == 2
    assert {d.selected_product_id for d in res.decisions} == {1, 2}
    assert all(d.match_status == "exact" for d in res.decisions)
    assert res.trace["exact_count"] == 2


def test_selection_engine_hallucinated_id_and_no_match_guard(tmp_path: Path) -> None:
    db_path = tmp_path / "products.db"
    chroma_dir = tmp_path / "chroma"
    _seed_db(db_path)

    emb = _FakeEmbeddings()
    vidx = ProductVectorIndex(persist_dir=chroma_dir, embeddings=emb)
    vidx.sync_from_sqlite(db_path, batch_size=10, max_workers=1)

    planner_payload = {
        "styling_plan_summary": "织金马面裙汉服适合配立领对襟衫。",
        "needs": [
            {
                "need_id": "need_1",
                "name": "织金马面裙汉服",
                "hard_filters": {"audience": "adult_female", "in_stock": True},
                "exact_queries": ["织金 马面裙 汉服"],
                "relaxed_queries": [],
            }
        ],
    }
    # 故意返回不存在的 product_id=9999 测试防幻觉兜底
    judge_payload = {
        "decisions": [
            {"need_id": "need_1", "match_status": "exact", "selected_product_id": 9999, "match_reason": "编造的id"}
        ]
    }

    engine = SelectionEngine(
        db_path=db_path,
        vector_index=vidx,
        embeddings=emb,
        planner_llm_factory=lambda: _StubLLM(planner_payload),
        judge_llm_factory=lambda: _StubLLM(judge_payload),
    )

    res = asyncio.run(engine.select("买一套织金马面裙汉服"))
    assert len(res.decisions) == 1
    assert res.decisions[0].match_status == "no_match"
    assert res.decisions[0].selected_product_id is None
    assert res.decisions[0].external_advice != ""
    assert res.unmet_needs == ["织金马面裙汉服"]


def test_selection_engine_adult_audience_blocks_kids_product(tmp_path: Path) -> None:
    db_path = tmp_path / "products.db"
    chroma_dir = tmp_path / "chroma"
    _seed_db(db_path)

    emb = _FakeEmbeddings()
    vidx = ProductVectorIndex(persist_dir=chroma_dir, embeddings=emb)
    vidx.sync_from_sqlite(db_path, batch_size=10, max_workers=1)

    planner_payload = {
        "styling_plan_summary": "黑色羊毛毛衣百搭保暖。",
        "needs": [
            {
                "need_id": "need_1",
                "name": "黑色毛衣",
                # 即使模型误填 kids，Planner 硬门禁也会在未提儿童时强行改回 adult_unisex
                "hard_filters": {"audience": "kids", "in_stock": True},
                "exact_queries": ["黑色 毛衣"],
                "relaxed_queries": [],
            }
        ],
    }
    judge_payload = {
        "decisions": [
            {"need_id": "need_1", "match_status": "exact", "selected_product_id": 5, "match_reason": "成人黑色羊毛毛衣"}
        ]
    }
    engine = SelectionEngine(
        db_path=db_path,
        vector_index=vidx,
        embeddings=emb,
        planner_llm_factory=lambda: _StubLLM(planner_payload),
        judge_llm_factory=lambda: _StubLLM(judge_payload),
    )
    res = asyncio.run(engine.select("想要一件黑色毛衣"))
    assert res.decisions[0].selected_product_id == 5
    assert res.decisions[0].selected_product["subcategory"] != "童装"
