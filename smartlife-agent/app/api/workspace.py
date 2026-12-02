"""ForYourTrip Web 工作台 API：SSE 对话流、会话归档、商品目录、记忆中心、Agent 与索引管理。

所有接口强制校验登录态（``get_current_account``），数据按 ``account["id"]`` 严格隔离；
``/v1/admin/*`` 仅 ``role == "admin"`` 可访问。
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from auth_service.deps import get_current_account

from app.agents import config as agent_config
from app.agents.specs import iter_specs
from app.graphs.orchestrator import get_turn_graph
from app.memory.conversation_store import ConversationStore
from app.session import build_thread_id
from app.tools.agent_capabilities import AGENT_TOOL_POLICIES, get_agent_tool_policy

router = APIRouter(prefix="/v1", tags=["workspace"])

_TRANSIENT_EVENTS = {"token", "thinking", "done", "reset", "execution_log"}


def _is_admin_account(account: dict) -> bool:
    roles = account.get("roles") or []
    if isinstance(roles, (list, tuple, set)):
        if any(str(r).lower() == "admin" for r in roles):
            return True
    return str(account.get("role") or "").lower() == "admin"


def _require_admin(account: dict = Depends(get_current_account)) -> dict:
    if not _is_admin_account(account):
        raise HTTPException(status_code=403, detail="仅管理员可访问此接口")
    return account


def _connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _parse_sse_json(chunk: str) -> Optional[Dict[str, Any]]:
    for line in str(chunk or "").splitlines():
        if line.startswith("data:"):
            raw = line[5:].strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
                return obj if isinstance(obj, dict) else None
            except json.JSONDecodeError:
                return None
    return None


def _filter_events_for_storage(events: List[Dict[str, Any]], max_bytes: int = 256 * 1024) -> List[Dict[str, Any]]:
    kept = [e for e in events if str(e.get("event") or "") not in _TRANSIENT_EVENTS]
    raw = json.dumps(kept, ensure_ascii=False).encode("utf-8")
    if len(raw) <= max_bytes:
        return kept
    # 超 256KB 时优先保留结构化结果事件
    compact = [
        e for e in kept
        if str(e.get("event") or "") in {"plan_result", "answer_blocks", "classify", "clarify", "interrupt"}
    ]
    return compact


# ---------------------------------------------------------------------------
# 1. 会话列表与消息历史
# ---------------------------------------------------------------------------

@router.get("/conversations")
def list_conversations(account: dict = Depends(get_current_account)) -> Dict[str, Any]:
    user_id = str(account["id"])
    store = ConversationStore()
    with sqlite3.connect(store.db_path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT thread_id,
                   COUNT(*) AS message_count,
                   MIN(created_at) AS first_at,
                   MAX(created_at) AS updated_at
            FROM conversation_messages
            WHERE thread_id LIKE ?
            GROUP BY thread_id
            ORDER BY updated_at DESC
            LIMIT 50
            """,
            (f"{user_id}:%",),
        ).fetchall()

        sessions: List[Dict[str, Any]] = []
        for row in rows:
            thread_id = str(row["thread_id"])
            parts = ConversationStore.split_thread_id(thread_id)
            if parts["user_id"] != user_id:
                continue
            first_user = conn.execute(
                """
                SELECT content FROM conversation_messages
                WHERE thread_id = ? AND role = 'user'
                ORDER BY id ASC LIMIT 1
                """,
                (thread_id,),
            ).fetchone()
            title = (str(first_user["content"])[:42] if first_user else parts["session_id"]).strip()
            sessions.append({
                "thread_id": thread_id,
                "session_id": parts["session_id"],
                "scene": parts["scene"] or "general",
                "title": title or "新对话",
                "message_count": int(row["message_count"]),
                "updated_at": row["updated_at"],
            })
    return {"conversations": sessions}


@router.get("/conversations/{session_id}/messages")
def get_conversation_messages(
    session_id: str,
    scene: str = Query(default="general"),
    account: dict = Depends(get_current_account),
) -> Dict[str, Any]:
    user_id = str(account["id"])
    thread_id = build_thread_id(user_id, scene, session_id)
    store = ConversationStore()
    messages = store.list_messages(thread_id)
    cursor = store.get_extraction_cursor(thread_id)
    pending_new = sum(1 for m in messages if m.get("role") == "user" and int(m.get("id") or 0) > cursor)
    return {
        "thread_id": thread_id,
        "session_id": session_id,
        "messages": messages,
        "extraction_cursor": cursor,
        "pending_memory_messages": pending_new,
    }


@router.delete("/conversations/{session_id}")
def delete_conversation(
    session_id: str,
    scene: str = Query(default="general"),
    account: dict = Depends(get_current_account),
) -> Dict[str, Any]:
    user_id = str(account["id"])
    thread_id = build_thread_id(user_id, scene, session_id)
    store = ConversationStore()
    deleted = store.delete_thread(thread_id)
    return {"deleted": deleted, "thread_id": thread_id}


# ---------------------------------------------------------------------------
# 2. 流式对话与人机中断恢复（SSE）
# ---------------------------------------------------------------------------

class ChatStreamRequest(BaseModel):
    message: str = Field(..., min_length=1)
    session_id: str = Field(..., min_length=1)
    scene: str = Field(default="general")


class ChatResumeRequest(BaseModel):
    answer: Any
    session_id: str = Field(..., min_length=1)
    scene: str = Field(default="general")


async def _wrap_sse_and_persist(
    stream: AsyncGenerator[str, None],
    thread_id: str,
    seed_events: Optional[List[Dict[str, Any]]] = None,
) -> AsyncGenerator[str, None]:
    collected: List[Dict[str, Any]] = list(seed_events or [])
    async for chunk in stream:
        parsed = _parse_sse_json(chunk)
        if parsed is not None:
            collected.append(parsed)
        yield chunk
    try:
        stored = _filter_events_for_storage(collected)
        if stored:
            ConversationStore().annotate_last_assistant(thread_id, {"process_events": stored})
    except Exception:
        pass


@router.post("/chat/stream")
async def chat_stream(
    body: ChatStreamRequest,
    account: dict = Depends(get_current_account),
):
    user_id = str(account["id"])
    thread_id = build_thread_id(user_id, body.scene, body.session_id)
    graph = get_turn_graph()
    raw_stream = graph.process_streaming(
        user_message=body.message,
        user_id=user_id,
        session_id=body.session_id,
        scene=body.scene,
    )
    return StreamingResponse(
        _wrap_sse_and_persist(raw_stream, thread_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/chat/resume")
async def chat_resume(
    body: ChatResumeRequest,
    account: dict = Depends(get_current_account),
):
    user_id = str(account["id"])
    thread_id = build_thread_id(user_id, body.scene, body.session_id)
    graph = get_turn_graph()
    raw_stream = graph.resume_streaming(
        answer=body.answer,
        user_id=user_id,
        session_id=body.session_id,
        scene=body.scene,
    )
    return StreamingResponse(
        _wrap_sse_and_persist(raw_stream, thread_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# 3. 全品类商品目录（6,000 SKUs）
# ---------------------------------------------------------------------------

@router.get("/catalog/stats")
def catalog_stats(request: Request, account: dict = Depends(get_current_account)) -> Dict[str, Any]:
    db_path = Path(request.app.state.products_db)
    with _connect(db_path) as conn:
        total = int(conn.execute("SELECT COUNT(*) FROM products").fetchone()[0])
        cat_rows = conn.execute(
            "SELECT category, COUNT(*) AS cnt FROM products GROUP BY category ORDER BY cnt DESC"
        ).fetchall()
    return {
        "total": total,
        "categories": [{"name": str(r["category"] or "其他"), "count": int(r["cnt"])} for r in cat_rows],
    }


@router.get("/catalog/products")
def catalog_products(
    request: Request,
    q: str = Query(default=""),
    category: str = Query(default=""),
    audience: str = Query(default="all"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=24, ge=1, le=100),
    account: dict = Depends(get_current_account),
) -> Dict[str, Any]:
    db_path = Path(request.app.state.products_db)
    where: List[str] = ["1=1"]
    params: List[Any] = []

    if q.strip():
        like = f"%{q.strip()}%"
        where.append("(name LIKE ? OR brand LIKE ? OR specs LIKE ? OR description LIKE ?)")
        params.extend([like, like, like, like])
    if category.strip() and category != "all":
        where.append("category = ?")
        params.append(category.strip())
    if audience == "kids":
        where.append("(category LIKE '%童%' OR subcategory LIKE '%童%' OR name LIKE '%儿童%' OR name LIKE '%童装%')")
    elif audience == "adult":
        where.append("NOT (category LIKE '%童%' OR subcategory LIKE '%童%' OR name LIKE '%儿童%' OR name LIKE '%童装%')")

    where_sql = " AND ".join(where)
    offset = (page - 1) * page_size

    with _connect(db_path) as conn:
        total = int(conn.execute(f"SELECT COUNT(*) FROM products WHERE {where_sql}", params).fetchone()[0])
        rows = conn.execute(
            f"""
            SELECT id, name, brand, category, subcategory, price, stock,
                   lead_time_days, specs, description, rating
            FROM products
            WHERE {where_sql}
            ORDER BY id ASC
            LIMIT ? OFFSET ?
            """,
            [*params, page_size, offset],
        ).fetchall()

    items: List[Dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        raw_specs = item.get("specs")
        if isinstance(raw_specs, str) and raw_specs.strip():
            try:
                item["specs"] = json.loads(raw_specs)
            except json.JSONDecodeError:
                item["specs"] = {}
        elif not isinstance(raw_specs, dict):
            item["specs"] = {}
        is_kids = any(
            kw in f"{item.get('category', '')}{item.get('subcategory', '')}{item.get('name', '')}"
            for kw in ("童", "儿童")
        )
        item["audience"] = "kids" if is_kids else "adult"
        items.append(item)

    return {"total": total, "page": page, "page_size": page_size, "items": items}


# ---------------------------------------------------------------------------
# 4. 长期记忆中心
# ---------------------------------------------------------------------------

@router.get("/memories")
def list_memories(account: dict = Depends(get_current_account)) -> Dict[str, Any]:
    user_id = str(account["id"])
    graph = get_turn_graph()
    repo = graph.services.memory_repository
    md = repo.md_memory
    records = md.get_all_memories(user_id) if hasattr(md, "get_all_memories") else []
    serialized: List[Dict[str, Any]] = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        mtype = str(rec.get("type") or rec.get("memory_type") or "preference")
        serialized.append({
            "id": str(rec.get("id") or ""),
            "type": mtype,
            "content": str(rec.get("content") or ""),
            "category": str(rec.get("category") or rec.get("event_type") or "general"),
            "created_at": str(rec.get("created_at") or rec.get("timestamp") or ""),
            "vector_synced": bool(rec.get("vector_synced", True)),
        })
    preferences = [m for m in serialized if m["type"] == "preference"]
    events = [m for m in serialized if m["type"] == "event"]
    preferences_md = ""
    events_md = ""
    if hasattr(md, "get_raw_document"):
        try:
            preferences_md = md.get_raw_document(user_id, "preferences") or ""
        except Exception:
            preferences_md = ""
        try:
            events_md = md.get_raw_document(user_id, "events") or ""
        except Exception:
            events_md = ""
    return {
        "memories": serialized,
        "preferences": preferences,
        "events": events,
        "preferences_md": preferences_md,
        "events_md": events_md,
    }


class ExtractMemoryRequest(BaseModel):
    session_id: str
    scene: str = "general"


@router.post("/memories/extract")
async def extract_memories(
    body: ExtractMemoryRequest,
    account: dict = Depends(get_current_account),
) -> Dict[str, Any]:
    user_id = str(account["id"])
    graph = get_turn_graph()
    window = graph.memory_extraction_window(user_id, body.session_id, body.scene)
    messages = window.get("messages") or []
    if not messages:
        return {"status": "no_new", "candidates": [], "remaining": 0}
    result = await asyncio.to_thread(
        graph.extract_candidate_memories_result,
        user_id,
        body.session_id,
        body.scene,
    )
    candidates = result.get("candidates") or []
    last_id = int(window.get("last_message_id") or 0)
    if last_id > 0:
        thread_id = build_thread_id(user_id, body.scene, body.session_id)
        graph.record_memory_extraction(thread_id, last_id)
    return {
        "status": "candidates" if candidates else "no_content",
        "candidates": candidates,
        "remaining": int(window.get("remaining") or 0),
    }


class SaveMemoriesRequest(BaseModel):
    candidates: List[Dict[str, Any]]
    selected_indices: Optional[List[int]] = None


@router.post("/memories/save")
def save_memories(
    body: SaveMemoriesRequest,
    account: dict = Depends(get_current_account),
) -> Dict[str, Any]:
    user_id = str(account["id"])
    graph = get_turn_graph()
    saved = graph.save_memory_candidates(user_id, body.candidates, body.selected_indices)
    return {"saved": saved}


@router.delete("/memories/{memory_id}")
def delete_memory(
    memory_id: str,
    account: dict = Depends(get_current_account),
) -> Dict[str, Any]:
    user_id = str(account["id"])
    graph = get_turn_graph()
    ok = graph.delete_memory(user_id, memory_id)
    return {"deleted": bool(ok), "id": memory_id}


# ---------------------------------------------------------------------------
# 5. Agent 配置（Admin Only）
# ---------------------------------------------------------------------------

@router.get("/admin/agents")
def list_agents(_admin: dict = Depends(_require_admin)) -> Dict[str, Any]:
    all_tools = sorted({t for p in AGENT_TOOL_POLICIES.values() for t in p.tool_names})
    items: List[Dict[str, Any]] = []
    for spec in iter_specs():
        policy = get_agent_tool_policy(spec.agent_id)
        default_policy = AGENT_TOOL_POLICIES.get(spec.agent_id)
        items.append({
            "agent_id": spec.agent_id,
            "display_name": spec.display_name,
            "description": spec.description,
            "enabled": agent_config.is_enabled(spec.agent_id, default=spec.enabled),
            "tools": sorted(policy.tool_names),
            "default_tools": sorted(default_policy.tool_names) if default_policy else [],
        })
    return {"agents": items, "available_tools": all_tools}


class UpdateAgentRequest(BaseModel):
    enabled: Optional[bool] = None
    tools: Optional[List[str]] = None


@router.put("/admin/agents/{agent_id}")
def update_agent(
    agent_id: str,
    body: UpdateAgentRequest,
    _admin: dict = Depends(_require_admin),
) -> Dict[str, Any]:
    if body.enabled is not None:
        agent_config.set_enabled(agent_id, body.enabled)
    if body.tools is not None:
        agent_config.set_tools(agent_id, body.tools)
    return {
        "agent_id": agent_id,
        "enabled": agent_config.is_enabled(agent_id),
        "tools": agent_config.tools_for(agent_id),
    }


# ---------------------------------------------------------------------------
# 6. 数据与双索引状态（Admin Only）
# ---------------------------------------------------------------------------

@router.get("/admin/data/status")
def data_status(request: Request, _admin: dict = Depends(_require_admin)) -> Dict[str, Any]:
    db_path = Path(request.app.state.products_db)
    products_count = 0
    fts_count = 0
    with _connect(db_path) as conn:
        products_count = int(conn.execute("SELECT COUNT(*) FROM products").fetchone()[0])
        try:
            fts_count = int(conn.execute("SELECT COUNT(*) FROM products_fts").fetchone()[0])
        except sqlite3.OperationalError:
            fts_count = 0

    vector_count = 0
    vector_status = "offline"
    try:
        from app.selection.product_index import ProductVectorIndex

        stats = ProductVectorIndex().stats()
        vector_count = int(stats.get("indexed_count", stats.get("count", 0)) or 0)
        vector_status = "online" if vector_count > 0 else "empty"
    except Exception:
        vector_status = "unavailable"

    return {
        "products_count": products_count,
        "fts_count": fts_count,
        "vector_count": vector_count,
        "vector_status": vector_status,
    }


@router.post("/admin/data/upload")
async def upload_document(
    file: UploadFile = File(...),
    _admin: dict = Depends(_require_admin),
) -> Dict[str, Any]:
    data = await file.read()
    upload_dir = Path(__file__).resolve().parents[2] / "data" / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    safe_name = Path(file.filename or "upload.txt").name
    dest = upload_dir / safe_name
    dest.write_bytes(data)
    return {"filename": safe_name, "size": len(data), "saved_path": str(dest)}
