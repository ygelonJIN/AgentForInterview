"""领域服务层。

这里只放**无编排**的能力：分类、检索、生成、校验、记忆读写、压缩。
控制流、路由、并行、重试、流式全部在 ``app/graphs`` 里由 LangGraph 承担。

旧 ``OrchestratorV2`` 的编排方法（process_streaming / run_*_turn / _do_process）
已删除；任何调用方都应改为驱动图。
"""
import asyncio
import os
import re
import sys
import uuid
from typing import Any, Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder

from app.config import create_llm
from app.services.travel_service import TravelService
from app.classifier import ClassificationResult, get_classifier, keyword_display
from app.memory.short_term import ShortTermMemory

# 记忆提取窗口：只取游标之后的用户消息，按条数和字数双重封顶。
MEMORY_WINDOW_MAX_MESSAGES = 20
MEMORY_WINDOW_MAX_CHARS = 4000
MEMORY_WINDOW_PER_MESSAGE_CHARS = 800
from app.memory.conversation_store import ConversationStore
from app.memory.long_term import LongTermMemory
from app.memory.compressor import MemoryCompressor
from app.memory.md_memory import MDMemory
from app.memory.extractor import MemoryExtractor, MemoryExtractionResult
from app.memory.approval_graph import MemoryApprovalGraph
from app.memory.repository import MemoryRepository
from app.evaluation.ab_logging import ExperimentLogger
from app.retrieval.reranker import create_reranker
from app.retrieval.order_repository import OrderRepository
from app.session import build_thread_id
from app.tools import get_safe_tools
from app.graphs.events import EventSink
from app.streaming import EventType
from app.nlu import lexicon, signals
from app.trip_gear.intent import is_gear_request
from app.observability import extract_model_usage, log_exception, timed_span


# 检索选择的人话文案。事件里存的是 strategy 枚举（mixed / rag_only / …），
# 界面直接显示枚举等于让用户读代码；"选了 RAG"必须能一眼看出来。
_DECISION_SOURCE_LABEL = {
    'keyword': '关键词（本句原话）',
    'prior': '分类器的检索先验',
    'none': '无检索需求',
}

_RETRIEVAL_TEXT = {
    "unified_selection": "统一选品引擎（向量 + FTS5 + Rerank + 三态终审）",
    "mixed": "混合检索（商品属性 + 评价/攻略）",
    "sql_only": "SQL（商品属性）",
    "rag_only": "RAG（评价/攻略）",
    "none": "无需检索（纯对话）",
}

_STRUCTURED_SQL_HINTS = (
    "订单", "物流", "平均价", "均价", "最高价", "最低价", "最贵", "最便宜",
    "统计", "汇总", "总数", "有多少件", "多少个商品", "按品牌", "按类目", "销量", "库存总",
)


def _is_structured_sql_query(query: str) -> bool:
    text = str(query or "")
    return any(hint in text for hint in _STRUCTURED_SQL_HINTS)


def _format_selection_markdown(selection_dict: Dict[str, Any]) -> str:
    """将 SelectionResult 渲染为两层三态 Markdown 正文（零额外模型调用）。"""
    plan = selection_dict.get("plan") or {}
    decisions = selection_dict.get("decisions") or []
    summary = str(plan.get("styling_plan_summary") or "").strip()

    lines: List[str] = []
    if summary:
        lines.append("### 整体方案建议")
        lines.append(summary)
        lines.append("")

    lines.append("### 站内履约清单")
    if not decisions:
        lines.append("暂未拆解出具体采购需求，请补充您想要的品类或场景。")
        return "\n".join(lines)

    status_label = {
        "exact": "精准命中",
        "substitute": "近似替代",
        "no_match": "本店暂无同款",
    }
    total_price = 0.0
    matched_count = 0

    for d in decisions:
        st = str(d.get("match_status") or "no_match")
        badge = status_label.get(st, st)
        need_name = str(d.get("need_name") or "商品需求")
        qty = int(d.get("qty") or 1)
        prod = d.get("selected_product")
        if prod and st != "no_match":
            matched_count += 1
            price = float(prod.get("price") or 0.0)
            total_price += price * qty
            brand = str(prod.get("brand") or "")
            pname = str(prod.get("name") or "")
            stock = prod.get("stock")
            lead = prod.get("lead_time_days")
            meta_parts = [f"¥{price:.0f}"]
            if qty > 1:
                meta_parts.append(f"×{qty}")
            if brand:
                meta_parts.append(brand)
            if stock is not None:
                meta_parts.append(f"库存 {stock}")
            if lead is not None:
                meta_parts.append(f"预计 {lead} 天到货")
            lines.append(f"- **[{badge}] {need_name}** → **{pname}**（{' · '.join(meta_parts)}）")
            if d.get("match_reason"):
                lines.append(f"  - 匹配说明：{d['match_reason']}")
            if st == "substitute" and d.get("difference_note"):
                lines.append(f"  - 差异提示：{d['difference_note']}")
        else:
            lines.append(f"- **[{badge}] {need_name}**")
            if d.get("external_advice"):
                lines.append(f"  - 站外选购建议：{d['external_advice']}")

    lines.append("")
    if matched_count > 0:
        lines.append(f"**站内已匹配 {matched_count} 项，预估合计 ¥{total_price:,.0f}**（以上商品价格与库存来自平台数据库）。")
    else:
        lines.append("当前需求项在本店暂无同款，已按严格诚实原则提供站外选购建议，不强行凑单。")
    return "\n".join(lines)


def describe_retrieval(strategy: Any) -> str:
    text = str(strategy or "")
    return _RETRIEVAL_TEXT.get(text, text or "——")


async def _emit_tool_event(queue: Any, payload: Dict[str, Any], step: str = "retrieval") -> None:
    """发一条带细节的工具事件；只有"名字 + 一句话"的工具出口也能用。

    ``EventSink`` 有 ``emit``，测试里的轻量队列往往只实现了
    ``emit_tool_call``。细节字段（命中数、耗时）在这些队列上没地方放，
    就退回原来的一句话写法——展示层永远不该成为调用链的硬依赖。
    """
    emit = getattr(queue, "emit", None)
    if callable(emit):
        await emit(EventType.TOOL_CALL, payload, step=step)
        return
    detail = payload.get("input") or payload.get("output") or ""
    await queue.emit_tool_call(payload.get("tool", ""), detail, step=step)


def _ms(value: Any) -> Optional[float]:
    """耗时字段可能是 None、字符串或 float；只把能用的数交给界面。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return round(number, 1)


def describe_needs(needs: Dict[str, Any]) -> str:
    """`需要商品 / 需要评价` 两个布尔 → 一句能读的话。"""
    parts = []
    if needs.get("needs_product"):
        parts.append("查商品库")
    if needs.get("needs_review"):
        parts.append("查评价库")
    return " + ".join(parts) if parts else "两库都不查"


class TurnServices:
    """一轮对话可用的领域能力集合（无状态编排）。

    图节点通过 ``runtime.context.services`` 拿到它；它自己不决定下一步做什么。
    """

    def __init__(self, model_name: str = None):
        self.model_name = model_name
        self.llm = create_llm(model_name)
        self.classifier = get_classifier()

        # 子服务
        self._travel_service = None
        self._order_repository = None
        self._trip_gear_service = None

        # 记忆
        self._short_term_memory = None
        self._conversation_store = None
        self._long_term_memory = None
        self._compressor = None
        self._md_memory = None
        self._extractor = None
        self._rag_retriever = None
        self._nl2sql_chain = None
        self._retrieval_service = None
        self._reranker = create_reranker()
        self._experiment_logger = (
            ExperimentLogger()
            if os.environ.get("SMARTLIFE_AB_LOGGING", "").strip().lower() in {"1", "true", "yes", "on"}
            else None
        )
        self._memory_approval_graph = None
        self._memory_repository = None
        self._last_classifications = {}

        # 通用对话 prompt
        self.general_prompt = ChatPromptTemplate.from_messages([
            ("system", "你是 SmartLife Agent 智能助手，帮助用户购物和旅行规划。用中文回复。友好、专业、简洁。"),
            MessagesPlaceholder(variable_name="chat_history"),
            ("user", "{input}")
        ])

    @property
    def conversation_store(self):
        if self._conversation_store is None:
            self._conversation_store = ConversationStore()
        return self._conversation_store

    @property
    def short_term_memory(self):
        if self._short_term_memory is None:
            self._short_term_memory = ShortTermMemory(
                conversation_store=self.conversation_store,
            )
        return self._short_term_memory

    @property
    def long_term_memory(self):
        if self._long_term_memory is None:
            try:
                self._long_term_memory = LongTermMemory()
            except Exception:
                pass
        return self._long_term_memory

    @property
    def compressor(self):
        if self._compressor is None:
            try:
                self._compressor = MemoryCompressor()
            except Exception:
                pass
        return self._compressor

    @property
    def md_memory(self):
        if self._md_memory is None:
            try:
                self._md_memory = MDMemory()
            except Exception:
                pass
        return self._md_memory

    @property
    def extractor(self):
        if self._extractor is None:
            try:
                self._extractor = MemoryExtractor()
            except Exception:
                pass
        return self._extractor

    @property
    def rag_retriever(self):
        if getattr(self, "_rag_retriever", None) is None:
            from app.retrieval.rag import RAGRetriever
            self._rag_retriever = RAGRetriever()
        return self._rag_retriever

    @property
    def nl2sql_chain(self):
        if getattr(self, "_nl2sql_chain", None) is None:
            from app.retrieval.nl2sql import NL2SQLChain
            self._nl2sql_chain = NL2SQLChain()
        return self._nl2sql_chain

    @property
    def retrieval_service(self):
        if getattr(self, "_retrieval_service", None) is None:
            from app.retrieval.service import RetrievalService
            self._retrieval_service = RetrievalService(
                nl2sql_chain=self.nl2sql_chain,
                rag_retriever=self.rag_retriever,
                reranker=getattr(self, "_reranker", None),
            )
        return self._retrieval_service

    @property
    def travel_service(self) -> TravelService:
        """旅行上下文与规划能力的服务入口（不承担编排）。"""
        if self._travel_service is None:
            self._travel_service = TravelService(self.model_name)
        return self._travel_service

    @property
    def trip_gear_service(self):
        """行程约束派生 + 装备协同规划服务入口。"""
        if self._trip_gear_service is None:
            from app.trip_gear.service import TripGearService

            self._trip_gear_service = TripGearService(model_name=self.model_name)
        return self._trip_gear_service

    @property
    def order_repository(self):
        if self._order_repository is None:
            self._order_repository = OrderRepository()
        return self._order_repository

    def tools_for(self, actor_id: str, agent_id: str = "general"):
        """按 Actor 绑定的工具集；工具越权校验在工具注册表里完成。"""
        return get_safe_tools(actor_id=actor_id, agent_id=agent_id)

    @property
    def memory_approval_graph(self):
        if getattr(self, "_memory_approval_graph", None) is None:
            self._memory_approval_graph = MemoryApprovalGraph(
                persist=self.save_user_selected_memories
            )
        return self._memory_approval_graph

    @property
    def memory_repository(self):
        if getattr(self, "_memory_repository", None) is None:
            self._memory_repository = MemoryRepository(
                self.md_memory,
                self.long_term_memory,
            )
        return self._memory_repository

    async def begin_turn(self, user_message: str, thread_id: str) -> None:
        """记录用户消息；由 prepare 节点调用。"""
        self.short_term_memory.add_message(thread_id, "user", user_message)

    async def finish_turn(
        self,
        thread_id: str,
        response_text: str,
        classification: ClassificationResult,
        queue: EventSink,
    ) -> None:
        """保存助手回复并发送统一完成事件；由 finalize 节点调用。"""
        self.short_term_memory.add_message(thread_id, "assistant", response_text)
        payload = {
            "response": response_text,
            "classification": classification.model_dump(),
            "agent_used": getattr(classification, "agent_label", classification.intent),
            "memories": {
                "short_term_count": len(self.short_term_memory.get_history(thread_id)),
            },
        }
        if hasattr(queue, "emit_done"):
            await queue.emit_done(payload)
        else:
            await queue.emit(EventType.DONE, payload, step="done")

    async def classify(
        self,
        user_message: str,
        thread_id: str,
        queue: EventSink,
    ) -> ClassificationResult:
        """执行统一分类和产品关键词安全网。"""
        await queue.emit(EventType.STEP, {
            "step": 1, "total": 4,
            "name": "统一分类",
            # 这里只描述"将要走的判定顺序"，定案方法等分类结束由
            # `_emit_classify_step` 回写——关键词直通的轮次不该写着"小模型分析"。
            "description": "关键词层打分 → 小模型判定（证据不够硬时）→ 主模型仲裁（低置信时）"
        }, step="classify")

        history_for_classification = self.short_term_memory.get_history(thread_id, last_n=11)[:-1]
        previous_classification = self._last_classifications.get(thread_id)
        with timed_span(
            "classify.turn",
            trace_id=getattr(queue, "trace_id", ""),
            attributes={"thread_id": thread_id},
        ):
            classification = await self.classifier.aclassify_streaming(
                user_message,
                queue,
                history=history_for_classification,
                previous=previous_classification,
            )
        self._last_classifications[thread_id] = classification

        if classification.intent == "general":
            # 只认实义品类/品牌词；不能再让"预算3000"这种钱数把闲聊判成购物。
            if signals.has_strong_shopping_signal(user_message):
                classification.intent = "shopping"
                classification.sub_intent = "search"
                classification.retrieval = "mixed"
                await queue.emit(EventType.CLASSIFY, {
                    "route": classification.route,
                    "intent": "shopping",
                    "sub_intent": "search",
                    "retrieval": "mixed",
                    "confidence": classification.confidence,
                    "reason": "安全网：检测到产品关键词",
                    "method": "keyword",
                    **keyword_display(user_message),
                }, step="classify")
                self._last_classifications[thread_id] = classification

        # 装备清单安全网：露营/出差/带什么这类请求要走行程+装备链路，
        # 不能被“帐篷/睡袋”等商品词带到购物子图。
        if classification.intent != "customer_service" and is_gear_request(user_message):
            classification.intent = "travel"
            classification.primary_intent = "travel"
            classification.intents = ["travel"]
            classification.route = "plan_and_execute"
            classification.sub_intent = "gear_plan"
            classification.retrieval = "mixed"
            classification.reason = f"{classification.reason} | 装备清单安全网".strip(" |")
            self._last_classifications[thread_id] = classification
            await queue.emit(EventType.CLASSIFY, {
                "route": classification.route,
                "intent": "travel",
                "sub_intent": "gear_plan",
                "retrieval": classification.retrieval,
                "confidence": classification.confidence,
                "reason": classification.reason,
                "commerce_trigger": classification.commerce_trigger,
                "trigger_reason": classification.trigger_reason,
                "method": "policy",
            }, step="classify")

        return classification

    def get_chat_history(self, thread_id: str) -> List[Any]:
        return self.short_term_memory.get_langchain_messages(thread_id, last_n=10)

    async def plan_shopping_retrieval(
        self,
        user_message: str,
        classification: ClassificationResult,
        queue: EventSink,
    ):
        """购物子图节点：确定走统一选品引擎还是结构化 SQL/RAG 检索。"""
        needs = self._classify_data_needs(user_message, classification)
        if needs.get("needs_product") and not _is_structured_sql_query(user_message):
            planned_strategy = "unified_selection"
            needs["strategy"] = "unified_selection"
            needs["decision_source_label"] = "统一选品引擎"
        else:
            planned_strategy = needs["strategy"]
        # 卡片上写"选了哪条检索"以及"凭什么选它"：RAG 还是 SQL 是这一轮最关键
        # 的一个决定，用户看不到就说不清"为什么只给了评价没有价格"。
        await queue.emit(EventType.STEP, {
            "step": 2, "total": 4,
            "name": "数据检索",
            "description": (f"策略 {describe_retrieval(planned_strategy)}"
                            f"｜{describe_needs(needs)}"
                            f"｜依据 {needs.get('decision_source_label', '规则')}"),
        }, step="retrieval")
        return needs, planned_strategy

    async def retrieve_shopping_context(
        self,
        user_message: str,
        planned_strategy: str,
        needs: Dict[str, Any],
        queue: EventSink,
        user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """购物子图节点：执行统一选品引擎或结构化 SQL/RAG 检索。"""
        if planned_strategy == "unified_selection":
            from app.selection.engine import get_selection_engine

            async def _on_progress(msg: str) -> None:
                await queue.emit_thinking(msg, step="retrieval")

            async def _on_stage(payload: Dict[str, Any]) -> None:
                await _emit_tool_event(queue, payload, step="retrieval")

            engine = get_selection_engine()
            result = await engine.select(user_message, on_progress=_on_progress, on_stage=_on_stage)
            trace = result.trace or {}
            products = [d.selected_product for d in result.decisions if d.selected_product]
            selection_dict = result.model_dump()
            return {
                "needs": needs,
                "selection_result": selection_dict,
                "products": products,
                "product_context": _format_selection_markdown(selection_dict),
                "review_context": "",
                "diagnostics": [],
                "source_status": {"selection": "ok"},
                "source_errors": {},
                "source_timings_ms": {"selection": trace.get("total_ms", 0.0)},
                "partial": False,
            }
        return await self._smart_retrieve(
            user_message,
            planned_strategy,
            queue,
            needs=needs,
            owner=user_id,
        )

    async def generate_shopping_response(
        self,
        user_message: str,
        user_id: str,
        thread_id: str,
        classification: ClassificationResult,
        retrieval: Dict[str, Any],
        queue: EventSink,
        validation_feedback: str = "",
        constraints: Optional[Dict[str, Any]] = None,
    ) -> str:
        """购物子图节点：构建上下文并生成回答（统一选品模式直接输出结构化两层结果）。"""
        if isinstance(retrieval, dict) and retrieval.get("selection_result"):
            await queue.emit(EventType.STEP, {
                "step": 3, "total": 4,
                "name": "生成回复",
                "description": "生成两层三态选品说明（方案层 + 站内履约层）",
            }, step="generate")
            return _format_selection_markdown(retrieval["selection_result"])
        chat_history = self.get_chat_history(thread_id)
        cross_memories = []
        if self.long_term_memory:
            cross_memories = self.long_term_memory.get_cross_scene_memories(
                user_id,
                "shopping",
                query=user_message,
            )
        memory_context = ""
        if cross_memories:
            memory_context = "\n".join(
                [m["content"] for m in cross_memories[:3]]
            )
        weather_context = await self.travel_service.get_weather_context(user_message)

        full_input = user_message
        if retrieval.get("product_context"):
            full_input += f"\n\n【商品信息】\n{retrieval['product_context']}"
        if retrieval.get("review_context"):
            full_input += f"\n\n【评价/口碑信息】\n{retrieval['review_context']}"
        if retrieval.get("diagnostics"):
            diag_text = "\n".join([f"- {d}" for d in retrieval["diagnostics"]])
            full_input += f"\n\n【检索诊断信息】\n{diag_text}"
        if weather_context:
            full_input += f"\n\n{weather_context}"
        if memory_context:
            full_input += (
                "\n\n【用户长期 Memory】\n"
                "以下内容来自已保存的用户 Memory，可用于个性化，不得否认或改写：\n"
                f"{memory_context}"
            )
        if constraints:
            constraint_text = "\n".join(f"- {key}: {value}" for key, value in constraints.items() if value not in (None, "", []))
            if constraint_text:
                full_input += f"\n\n【共享约束】\n{constraint_text}\n购物推荐不得突破预算、日期、人数等共享约束。"
        if validation_feedback:
            full_input += (
                "\n\n【上一版回答未通过校验，请修正】\n"
                f"{validation_feedback}\n"
                "请基于同一检索结果重新生成，只修正校验问题，不要编造新数据。"
            )

        await queue.emit(EventType.STEP, {
            "step": 3, "total": 4,
            "name": "生成回复",
            # 不逐字输出：结论已经由 answer_blocks 画成卡片了，正文只是备份
            "description": "生成文字说明（结构化卡片已先出）"
        }, step="generate")
        await queue.emit_thinking("🧠 正在补充文字说明…", step="generate")

        prompt = ChatPromptTemplate.from_messages([
            ('system', '''你是一个智能导购助手，帮用户找到最合适的商品。

【重要规则】你必须且只能推荐【商品信息】中列出的商品。绝对不要编造商品名、价格或任何数据。如果没有商品信息，就告诉用户"暂未找到符合条件的商品"并建议放宽条件。

【评价规则】
- 如果提供【评价/口碑信息】，应优先引用真实评价；
- 如果【检索诊断信息】提示评价检索失败或降级，必须明确告知用户当前评价信息不完整，并说明原因；
- 绝对不能编造评价内容或伪造用户口碑。

【真实数据规则】
- 天气和路线只能引用【真实工具证据】；失败、过期或来源不明的数据不能当作当前或实时信息；
- 如果【天气工具状态】说明数据不可用，必须明确说未获取到可验证的实时天气，不得给出猜测温度、季节典型值或虚构天气；
- 【用户长期 Memory】是真实的已保存偏好，应按用户需求自然使用；与本轮明确要求冲突时以本轮要求为准。

回复要求：
- 用中文回复
- 只推荐【商品信息】中的真实商品，给出商品名、价格、品牌
- 如果有评价信息，引用关键评价
- 预算敏感时优先推荐性价比高的商品
- 结束时说明"以上商品信息来自平台数据库"'''),
            MessagesPlaceholder(variable_name="chat_history"),
            ("user", "{input}")
        ])
        chain = prompt | self.llm
        with timed_span(
            "model.shopping_generate",
            trace_id=getattr(queue, "trace_id", ""),
            attributes={"user_id": user_id},
        ) as measurement:
            # 不要 astream + emit_token：商品卡片（answer_blocks）已经先画出来了，
            # 逐字正文只会先闪一遍、再被结构化版式盖掉。正文随 done 一次带回。
            message = await chain.ainvoke({
                "chat_history": chat_history,
                "input": full_input,
            })
            measurement.add_attributes(extract_model_usage(message))
        return str(getattr(message, "content", "") or "")

    @staticmethod
    def validate_shopping_response(response: str, retrieval: Dict[str, Any]) -> None:
        """购物子图节点：校验空回答、证据缺口披露和已知商品一致性。"""
        if not response or not response.strip():
            raise ValueError("购物回答为空")
        if not isinstance(retrieval, dict):
            raise ValueError("检索结果格式错误")

        response = response.strip()
        if retrieval.get("selection_result"):
            products = retrieval.get("products") or []
            known_names = [
                str(product.get("name", "")).strip()
                for product in products
                if isinstance(product, dict) and str(product.get("name", "")).strip()
            ]
            if known_names and not any(name in response for name in known_names):
                raise ValueError("回答必须至少引用一个检索到的真实商品名称")
            if not known_names and not any(m in response for m in ("暂无同款", "暂未找到", "站外选购")):
                raise ValueError("本店暂无同款时必须如实披露并提供站外选购建议")
            return
        needs = retrieval.get("needs") or {}
        if retrieval.get("unanswerable"):
            disclosed = any(marker in response for marker in ("无法", "不完整", "不可用", "失败"))
            if not disclosed:
                raise ValueError("必需证据不可用时必须明确披露无法完成完整回答")
        if retrieval.get("partial"):
            disclosed = any(marker in response for marker in ("部分", "不完整", "暂未", "缺少", "无法"))
            if not disclosed:
                raise ValueError("部分证据缺失时必须明确披露信息不完整")
        product_context = str(retrieval.get("product_context") or "")
        review_context = str(retrieval.get("review_context") or "")
        diagnostics = [str(item) for item in retrieval.get("diagnostics") or []]
        products = retrieval.get("products") or []

        if needs.get("needs_product") and not product_context:
            if "暂未找到符合条件的商品" not in response:
                raise ValueError("缺少商品证据时必须明确回答暂未找到符合条件的商品")
        if product_context and "暂未找到符合条件的商品" in response:
            raise ValueError("已检索到商品证据，不应声称暂未找到商品")

        review_failed = (
            not review_context
            and any(
                ("RAG" in item and ("失败" in item or "未返回" in item))
                or ("评价" in item and ("失败" in item or "未返回" in item))
                for item in diagnostics
            )
        )
        if needs.get("needs_review") and review_failed:
            disclosed = "评价" in response and any(
                marker in response
                for marker in ("不完整", "未找到", "暂未", "无法", "失败", "没有")
            )
            if not disclosed:
                raise ValueError("评价检索失败时必须明确披露评价信息不完整")

        known_names = [
            str(product.get("name", "")).strip()
            for product in products
            if isinstance(product, dict) and str(product.get("name", "")).strip()
        ]
        if product_context and known_names and not any(
            name in response for name in known_names
        ):
            raise ValueError("回答必须至少引用一个检索到的真实商品名称")

    def _classify_data_needs(self, query: str, classification: 'ClassificationResult') -> dict:
        """按事实需求选择 SQL/RAG。

        两路证据：关键词（本函数）和分类器给的 ``retrieval`` 先验。
        关键词没看出需求时采信先验；关键词看出了就不让先验覆盖——
        词表是对当前这句原话的直接观察，比一次模型判断更可靠。
        """
        q = (query or '').lower()
        review_signals = sum(1 for kw in lexicon.RETRIEVAL_REVIEW if kw in q)
        attribute_signals = sum(1 for kw in lexicon.RETRIEVAL_ATTRIBUTE if kw in q)
        product_action_signals = sum(1 for kw in lexicon.RETRIEVAL_PRODUCT_ACTION if kw in q)

        if classification.intent == 'customer_service':
            # 订单/客服应由专门 Repository 处理，不能误判成商品证据检索。
            needs_product = False
            needs_review = review_signals > 0
        elif classification.intent == 'shopping':
            needs_product = attribute_signals > 0 or product_action_signals > 0
            needs_review = review_signals > 0
            # 纯评价/体验问题不需要商品 SQL；只有明确商品动作或结构化约束才查目录。
            if review_signals and not attribute_signals and not product_action_signals:
                needs_product = False
        elif classification.intent == 'travel':
            needs_product = False
            needs_review = True
        else:
            needs_product = False
            needs_review = False

        # 关键词没给出任何需求时，采信分类器先验（模型读懂了而词表没覆盖）
        decision_source = 'keyword'
        if not needs_product and not needs_review:
            decision_source = 'none'
            prior = str(getattr(classification, 'retrieval', '') or '')
            if classification.intent not in ('customer_service', 'general'):
                if prior in {'sql_only', 'mixed'}:
                    needs_product = True
                if prior in {'rag_only', 'mixed'}:
                    needs_review = True
                if needs_product or needs_review:
                    decision_source = 'prior'

        if needs_product and needs_review:
            strategy = 'mixed'
        elif needs_product:
            strategy = 'sql_only'
        elif needs_review:
            strategy = 'rag_only'
        else:
            strategy = 'none'

        facts = []
        required_sources = []
        if needs_product:
            facts.extend(['product_catalog', 'product_constraints'])
            required_sources.append('sql')
        if needs_review:
            facts.append('review_sentiment')
            required_sources.append('rag')
        return {
            'needs_review': needs_review,
            'needs_product': needs_product,
            'strategy': strategy,
            'facts': facts,
            'required_sources': required_sources,
            'optional_sources': [],
            'allow_partial': True,
            'source_policy': 'independent_not_fallback',
            # 只用于展示："选了 RAG"要能追到依据。`signals` 是命中的需求词次数，
            # `decision_source` 说明是词表定的还是采信了分类先验。
            'signals': {
                'review': review_signals,
                'attribute': attribute_signals,
                'product_action': product_action_signals,
            },
            'decision_source': decision_source,
            'decision_source_label': _DECISION_SOURCE_LABEL.get(
                decision_source, decision_source
            ),
        }

    async def _emit_retrieval_plan(self, queue: 'EventSink', strategy: str, needs: dict, source: str = 'policy'):
        """检索规划信息已并入 Step 2「数据检索」描述，避免重复推送 Step 2。"""
        return

    async def _smart_retrieve(
        self,
        query: str,
        strategy: str,
        queue: EventSink,
        needs: dict = None,
        owner: Optional[str] = None,
    ) -> dict:
        """智能检索 - 统一委托 RetrievalService，编排层只处理事件和上下文。"""
        experiment_logger = getattr(self, "_experiment_logger", None)
        rerank_variant = None
        if experiment_logger is not None and getattr(self, "_reranker", None) is not None:
            rerank_variant = experiment_logger.assign_variant(owner or "anonymous", query)
        retrieve_kwargs = {
            "strategy": strategy,
            "top_k": 5,
            "needs": needs,
            "owner": owner,
            "concurrent": True,
            "trace_id": getattr(queue, "trace_id", ""),
        }
        if rerank_variant is not None:
            retrieve_kwargs["rerank_variant"] = rerank_variant
        retrieval = await asyncio.to_thread(
            self.retrieval_service.retrieve,
            query,
            **retrieve_kwargs,
        )
        if experiment_logger is not None and rerank_variant is not None:
            product_ids = [
                str(item.get("id"))
                for item in retrieval.get("products", [])
                if isinstance(item, dict) and item.get("id") is not None
            ]
            document_ids = [
                str(item.get("metadata", {}).get("document_id") or item.get("metadata", {}).get("id") or index)
                for index, item in enumerate(retrieval.get("documents", []))
            ]
            experiment_logger.log_impression(
                user_id=owner or "anonymous",
                session_id=getattr(queue, "trace_id", "") or "session",
                query=query,
                variant=rerank_variant,
                ranked_document_ids=product_ids + document_ids,
                metadata={"strategy": strategy, "selected_sources": retrieval.get("selected_sources", [])},
            )

        selected_sources = set(retrieval.get("selected_sources") or [])
        # 工具卡片写"查了什么、命中多少、花了多久"，而不是只写一个"正在检索"。
        # 检索在这一步已经跑完（事件是补发的），所以状态直接标 completed，
        # 免得卡片停在"正在检索"然后突然跳成完成。
        timings = retrieval.get("source_timings_ms") or {}
        if "sql" in selected_sources:
            products = retrieval.get("products") or []
            await _emit_tool_event(queue, {
                "tool": "nl2sql",
                "input": str(retrieval.get("sql") or "").strip(),
                "query": query,
                "status": "completed",
                "output": f"命中 {len(products)} 件商品",
                "rows": len(products),
                "elapsed_ms": _ms(timings.get("sql")),
            })
        if "rag" in selected_sources:
            documents = retrieval.get("documents") or []
            await _emit_tool_event(queue, {
                "tool": "rag",
                "input": f"查询「{query}」",
                "query": query,
                "status": "completed",
                "output": f"命中 {len(documents)} 条评价/攻略",
                "docs": len(documents),
                "elapsed_ms": _ms(timings.get("rag")),
            })

        product_parts = []
        if retrieval.get("products"):
            product_parts.append("商品信息：")
            for product in retrieval["products"][:5]:
                product_parts.append(
                    f"- {product.get('name', '')} | ¥{product.get('price', '')} | "
                    f"{product.get('brand', '')} | 分类: {product.get('subcategory', '')} | "
                    f"库存: {product.get('stock', '')} | {str(product.get('description', ''))[:50]}"
                )

        review_parts = []
        if retrieval.get("documents"):
            review_parts.append("评价/口碑信息：")
            for document in retrieval["documents"][:3]:
                review_parts.append(f"- {document['content'][:100]}")

        return {
            'product_context': '\n'.join(product_parts).strip(),
            'review_context': '\n'.join(review_parts).strip(),
            'products': retrieval.get("products", [])[:5],
            'diagnostics': retrieval.get("diagnostics", []),
            'rag_ok': retrieval.get("rag_ok"),
            'rag_error': retrieval.get("rag_error"),
            'strategy': retrieval.get("strategy", strategy),
            'effective_strategy': retrieval.get("effective_strategy", strategy),
            'selected_sources': retrieval.get("selected_sources", []),
            'source_status': retrieval.get("source_status", {}),
            'source_errors': retrieval.get("source_errors", {}),
            'source_timings_ms': retrieval.get("source_timings_ms", {}),
            'source_timeout_seconds': retrieval.get("source_timeout_seconds"),
            'evidence_coverage': retrieval.get("evidence_coverage"),
            'missing_evidence': retrieval.get("missing_evidence", []),
            'partial': retrieval.get("partial", False),
            'unanswerable': retrieval.get("unanswerable", False),
            'needs': retrieval.get("needs", needs)
        }

    # ================================================================
    # 记忆管理（新版本 - 手动保存）
    # ================================================================

    @staticmethod
    def _latest_user_message(history: List[Dict[str, Any]]) -> List[Dict[str, str]]:
        """取本轮用户说的那一句。

        提取器只该看用户原话：助手的回答和更早的轮次都不该成为"事实来源"。
        返回列表是因为 ``MemoryExtractor`` 的入参就是消息列表。
        """
        for message in reversed(list(history or [])):
            if str(message.get("role") or "") != "user":
                continue
            content = str(message.get("content") or "").strip()
            if content:
                return [{"role": "user", "content": content}]
        return []

    def _existing_memory_contents(self, user_id: str) -> List[str]:
        if not self.md_memory:
            return []
        return [
            memory.get("content", "")
            for memory in self.md_memory.get_all_memories(user_id)
            if memory.get("content")
        ]

    @staticmethod
    def extract_candidate_memories(
        self,
        user_id: str,
        session_id: str,
        scene: str,
        excluded_contents: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """
        提取候选记忆（供用户确认）
        
        Args:
            user_id: 用户 ID
            session_id: 会话 ID
            
        Returns:
            候选记忆列表
        """
        if not self.extractor:
            return []
        
        thread_id = build_thread_id(user_id, scene, session_id)
        history = self.short_term_memory.get_history(thread_id)
        current_user_message = self._latest_user_message(history)
        if not current_user_message:
            return []
        
        # 提取候选记忆
        candidates = self.extractor.extract_candidates(
            current_user_message,
            existing_contents=self._existing_memory_contents(user_id),
            excluded_contents=excluded_contents,
        )
        return candidates

    def extract_candidate_memories_result(
        self,
        user_id: str,
        session_id: str,
        scene: str,
        excluded_contents: Optional[List[str]] = None,
        messages: Optional[List[Dict[str, str]]] = None,
    ) -> MemoryExtractionResult:
        """提取候选记忆，并区分正常空结果与执行失败。

        ``messages`` 有值时只提取这一段（按需按钮给的窗口），否则退回
        "本会话最后一条用户消息"的旧行为。
        """
        if not self.extractor:
            return MemoryExtractionResult(
                diagnostic="记忆提取失败：记忆提取器未初始化",
                status="error",
            )
        if messages is None:
            thread_id = build_thread_id(user_id, scene, session_id)
            history = self.short_term_memory.get_history(thread_id)
            messages = self._latest_user_message(history)
        return self.extractor.extract_candidates_result(
            messages,
            existing_contents=self._existing_memory_contents(user_id),
            excluded_contents=excluded_contents,
        )

    def memory_extraction_window(
        self,
        user_id: str,
        session_id: str,
        scene: str,
        *,
        max_messages: int = MEMORY_WINDOW_MAX_MESSAGES,
        max_chars: int = MEMORY_WINDOW_MAX_CHARS,
        per_message_chars: int = MEMORY_WINDOW_PER_MESSAGE_CHARS,
    ) -> Dict[str, Any]:
        """从上次提取的位置往后取一段用户消息。

        只取 ``role == 'user'``：提取器本来就只看用户原话，助手的回答既不该
        成为事实来源，也不该白花 token。没有新内容时 ``messages`` 为空，
        调用方据此直接跳过模型调用。
        """
        thread_id = build_thread_id(user_id, scene, session_id)
        store = self.conversation_store
        cursor = store.get_extraction_cursor(thread_id)
        rows = store.list_messages(thread_id)
        pending = [
            row for row in rows
            if str(row.get("role") or "") == "user" and int(row.get("id") or 0) > cursor
        ]

        messages: List[Dict[str, str]] = []
        used_chars = 0
        last_message_id = cursor
        for row in pending[: max(1, int(max_messages))]:
            content = re.sub(r"\s+", " ", str(row.get("content") or "")).strip()
            if not content:
                continue
            if len(content) > per_message_chars:
                content = content[:per_message_chars] + "…"
            if messages and used_chars + len(content) > max_chars:
                break
            messages.append({"role": "user", "content": content})
            used_chars += len(content)
            last_message_id = int(row.get("id") or last_message_id)

        return {
            "thread_id": thread_id,
            "cursor": cursor,
            "messages": messages,
            "pending": len(pending),
            "remaining": max(0, len(pending) - len(messages)),
            "last_message_id": last_message_id,
            "chars": used_chars,
        }

    def record_memory_extraction(self, thread_id: str, last_message_id: int) -> None:
        """记下"这些消息已经提取过"，下次不再送进模型。"""
        self.conversation_store.set_extraction_cursor(thread_id, last_message_id)

    def extract_candidate_memories_with_diag(
        self,
        user_id: str,
        session_id: str,
        scene: str,
        excluded_contents: Optional[List[str]] = None,
    ):
        """兼容旧接口，返回 ``(candidates, diagnostic)``。"""
        result = self.extract_candidate_memories_result(
            user_id,
            session_id,
            scene,
            excluded_contents=excluded_contents,
        )
        return result.candidates, result.diagnostic

    def get_candidate_display(self, candidates: List[Dict[str, Any]]) -> str:
        """
        获取候选记忆的显示文本
        
        Args:
            candidates: 候选记忆列表
            
        Returns:
            格式化的显示文本
        """
        if not self.extractor:
            return ""
        return self.extractor.format_for_display(candidates)

    def save_user_selected_memories(
        self,
        user_id: str,
        candidates: List[Dict[str, Any]],
        selected_indices: List[int]
    ) -> List[str]:
        """
        保存用户选择的记忆
        
        Args:
            user_id: 用户 ID
            candidates: 候选记忆列表
            selected_indices: 用户选择的索引列表
            
        Returns:
            保存的记忆 ID 列表
        """
        saved_ids = []
        for idx in selected_indices:
            if 0 <= idx < len(candidates):
                candidate = candidates[idx]
                content = candidate["content"]
                category = candidate.get("category", "general")
                if category in ("shopping", "travel"):
                    memory_id = self.memory_repository.save_event(user_id, content, category)
                else:
                    memory_id = self.memory_repository.save_preference(user_id, content, category)
                saved_ids.append(memory_id)
        
        return saved_ids

    def start_memory_approval(
        self,
        user_id: str,
        session_id: str,
        scene: str,
        candidates: List[Dict[str, Any]],
        approval_id: str = None,
    ) -> Dict[str, Any]:
        """启动候选记忆审批，并在 LangGraph interrupt 处暂停。"""
        approval_id = approval_id or uuid.uuid4().hex
        thread_id = f"{build_thread_id(user_id, scene, session_id)}:memory:{approval_id}"
        result = self.memory_approval_graph.start(approval_id, user_id, candidates)
        result["thread_id"] = thread_id
        return result

    def resume_memory_approval(
        self,
        approval_id: str,
        decision: Dict[str, Any]
    ) -> Dict[str, Any]:
        """恢复候选记忆审批 checkpoint 并执行最终决定。"""
        return self.memory_approval_graph.resume(approval_id, decision)

    def compress_conversation(
        self,
        user_id: str,
        session_id: str,
        scene: str
    ) -> str:
        """
        手动压缩对话（用户触发）
        
        Args:
            user_id: 用户 ID
            session_id: 会话 ID
            
        Returns:
            压缩后的摘要
        """
        if not self.compressor:
            return ""
        
        thread_id = build_thread_id(user_id, scene, session_id)
        history = self.short_term_memory.get_history(thread_id)
        if not history:
            return ""
        
        summary = self.compressor.compress(history)
        return summary

    def save_compressed_summary(
        self,
        user_id: str,
        summary: str
    ) -> str:
        """
        保存压缩后的摘要（用户确认后）
        
        Args:
            user_id: 用户 ID
            summary: 摘要内容
            
        Returns:
            保存的记忆 ID
        """
        if not self.md_memory:
            return ""
        
        return self.memory_repository.save_summary(user_id, summary, {
            "category": "compressed_summary",
            "source": "manual_compress",
        })

# === 全局实例 ===
_turn_services = None


def get_turn_services(model_name: str = None) -> TurnServices:
    global _turn_services
    if _turn_services is None:
        _turn_services = TurnServices(model_name)
    return _turn_services
