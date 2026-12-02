"""Phase 3 & Phase 4 回归测试：三级商品触发、路由收敛、两层三态 UI 卡片与结构化 SQL 边界。"""
from __future__ import annotations

from app.classifier import ClassificationResult
from app.graphs.nodes import _route_target
from app.services.turn_services import _format_selection_markdown, _is_structured_sql_query
from app.ui.blocks import shopping_blocks
from app.ui.theme import answer_blocks_html


def test_classification_commerce_trigger_defaults_and_explicit() -> None:
    shop_res = ClassificationResult(intent="shopping", route="react", retrieval="mixed")
    assert shop_res.commerce_trigger == "explicit"

    gear_res = ClassificationResult(intent="travel", sub_intent="gear_plan", route="plan_and_execute")
    assert gear_res.commerce_trigger == "explicit"

    movie_res = ClassificationResult(
        intent="general",
        route="react",
        commerce_trigger="none",
        trigger_reason="日常室内观影无商品缺口",
    )
    assert movie_res.commerce_trigger == "none"

    fest_res = ClassificationResult(
        intent="travel",
        sub_intent="plan_trip",
        route="plan_and_execute",
        commerce_trigger="confirm",
        trigger_reason="户外音乐节可能涉及防晒、雨具或穿搭需求",
    )
    assert fest_res.commerce_trigger == "confirm"


def test_route_target_respects_commerce_trigger() -> None:
    # 音乐节/演唱会：confirm 进 trip_gear 统一图，在开局追问卡前置确认是否配穿搭/装备并算入预算
    state_confirm = {
        "user_message": "周末去杭州参加户外音乐节",
        "classification": {
            "intent": "travel",
            "intents": ["travel"],
            "route": "plan_and_execute",
            "sub_intent": "plan_trip",
            "commerce_trigger": "confirm",
            "trigger_reason": "户外音乐节可能涉及防晒和便携装备",
        },
    }
    assert _route_target(state_confirm) == "trip_gear"

    from app.graphs.subgraphs.trip_gear import _blocking_gaps_for, _parse_commerce_confirm
    from app.services.clarify_questions import build_questions
    from app.trip_gear.models import TripFacts

    facts = TripFacts(destination="杭州", days=2, people=1, start_date="2026-12-10", origin="上海", transport="train", lodging="hotel", lodging_budget=400)
    assert "穿搭/装备需求" in _blocking_gaps_for(facts, state_confirm)
    assert "穿搭/装备需求" not in _blocking_gaps_for(facts, {**state_confirm, "commerce_confirmed": True})

    qs = build_questions(["穿搭/装备需求"], facts, trigger_reason="户外音乐节可能涉及防晒和便携装备")
    assert any(q["key"] == "commerce_confirm" and q["allow_custom"] is False for q in qs)
    assert _parse_commerce_confirm("穿搭装备：需要配穿搭装备") is True
    assert _parse_commerce_confirm("穿搭装备：不用配装备") is False

    # 显式购买 + 出行：走 trip_gear
    state_explicit = {
        "user_message": "去海边玩3天顺便买一套法式小香风",
        "classification": {
            "intent": "travel",
            "intents": ["travel", "shopping"],
            "route": "plan_and_execute",
            "sub_intent": "plan_trip",
            "commerce_trigger": "explicit",
            "trigger_reason": "明确要求购买穿搭",
        },
    }
    assert _route_target(state_explicit) == "trip_gear"

    # 日常看电影：none 不触发商品
    state_none = {
        "user_message": "周末去看电影",
        "classification": {
            "intent": "general",
            "intents": ["general"],
            "route": "react",
            "sub_intent": "chat",
            "commerce_trigger": "none",
        },
    }
    assert _route_target(state_none) == "general"


def test_structured_sql_boundary() -> None:
    assert _is_structured_sql_query("查一下我的订单状态") is True
    assert _is_structured_sql_query("统计各品牌平均价和最贵的商品") is True
    assert _is_structured_sql_query("想要一件黑色羊毛毛衣") is False
    assert _is_structured_sql_query("需要一套法式小香风，预算800") is False


def test_two_layer_three_state_blocks_and_html() -> None:
    selection_result = {
        "plan": {
            "styling_plan_summary": "法式优雅风格建议粗花呢短外套配高腰半身裙，若需汉服建议站外选购。",
            "needs": [],
            "total_budget": 1000,
        },
        "decisions": [
            {
                "need_id": "need_1",
                "need_name": "粗花呢短外套",
                "match_status": "exact",
                "selected_product_id": 1,
                "selected_product": {
                    "id": 1,
                    "name": "UR 米白色粗花呢短外套",
                    "brand": "UR",
                    "category": "服装",
                    "subcategory": "女装",
                    "price": 459.0,
                    "stock": 50,
                    "lead_time_days": 3,
                },
                "match_reason": "材质与版型精准命中",
                "qty": 1,
            },
            {
                "need_id": "need_2",
                "need_name": "立领风衣",
                "match_status": "substitute",
                "selected_product_id": 2,
                "selected_product": {
                    "id": 2,
                    "name": "ZARA 卡其色翻领长款风衣",
                    "brand": "ZARA",
                    "category": "服装",
                    "subcategory": "女装",
                    "price": 599.0,
                    "stock": 30,
                    "lead_time_days": 3,
                },
                "match_reason": "同为防风长款风衣",
                "difference_note": "暂无立领款，此款为翻领长款",
                "qty": 1,
            },
            {
                "need_id": "need_3",
                "need_name": "织金马面裙汉服",
                "match_status": "no_match",
                "selected_product_id": None,
                "selected_product": None,
                "match_reason": "本店暂无同款",
                "external_advice": "建议站外搜索「织金马面裙 明制汉服」，关注腰围与裙长。",
                "qty": 1,
            },
        ],
        "unmet_needs": ["织金马面裙汉服"],
        "trace": {
            "total_recalled": 42,
            "relaxed_count": 1,
            "exact_count": 1,
            "substitute_count": 1,
            "no_match_count": 1,
            "total_ms": 320.5,
        },
    }

    md = _format_selection_markdown(selection_result)
    assert "整体方案建议" in md
    assert "[精准命中]" in md
    assert "[近似替代]" in md
    assert "差异提示：暂无立领款" in md
    assert "[本店暂无同款]" in md
    assert "站外选购建议" in md

    blocks = shopping_blocks({"selection_result": selection_result}, md, query="小香风+风衣+汉服")
    html = answer_blocks_html(blocks)
    assert "精准命中" in html
    assert "近似替代" in html
    assert "本店暂无同款" in html
    assert "差异提示：暂无立领款" in html
    assert "站外选购建议" in html
