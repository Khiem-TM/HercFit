"""Graph tra cứu có giới hạn, dùng lại được; không node nào có quyền dùng tool ghi."""

import asyncio
import hashlib
import json
import unicodedata
from contextvars import ContextVar
from datetime import datetime, timezone

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph

from agentic.configs.settings import AgentSettings
from agentic.core.context import request_context
from agentic.embedding.core import is_english
from agentic.memory.cache import cache_key
from agentic.observability import annotate
from agentic.prompts.registry import get_prompt, get_questions
from agentic.research.contracts import (
    QA_INTENTS,
    ResearchDraft,
    ResearchPlan,
    ResearchResult,
    ResearchStatus,
)
from agentic.research.evidence import audit
from agentic.research.reranker import rank_sources, relevance
from agentic.research.sources import (
    AUTHORITATIVE_DOMAINS,
    authoritative,
    quality_gate,
    rate,
    social,
)
from agentic.security.input_guard import (
    ClinicalQuestion,
    clinical_topic,
    injury_prevention,
    public_queries,
)

# Giữ export hiện có; logic kiểm chứng thuộc security.output_validation.
from agentic.security.output_validation import check_claims as check_claims
from agentic.security.output_validation import (
    parse_draft,
    related_claims,
    verified_claims,
    verify_claims,
)
from agentic.services import catalog_choice, personal_context
from agentic.services.clients.tavily import TavilyUnavailable, public_url
from agentic.services.illustrations import find_illustrations
from agentic.services.research_budget import (
    BudgetExceeded,
    research_lease,
    reserve,
    reserve_documents,
)
from agentic.workflows import mode
from agentic.workflows.context_filter import bounded_documents
from agentic.workflows.routing import latest_request
from agentic.workflows.state import AgentState
from domains.catalog.models import normalize_food_text
from domains.catalog.schemas import ExerciseCreate, FoodCreate

PROMPT = get_prompt("research.extract")

# Hạn chót của cả subgraph tra cứu (timeout bao ngoài của runtime cũng huỷ nó) theo chế độ trò chuyện:
# mode.ModePolicy.research_seconds, 60 s ở chế độ thường và 120 s ở chế độ Plan.
# Tra cứu web bổ sung (tìm kiếm + một lần trích xuất nữa) chỉ bắt đầu khi còn ít nhất chừng này giây,
# và phải xong trước hạn chót trừ phần để dành cho validate (Jev final, ảnh minh hoạ).
SUPPLEMENT_MIN_SECONDS = 15
VALIDATE_RESERVE_SECONDS = 8
_deadline = ContextVar("research_deadline", default=None)
# Cache-aside cho bằng chứng câu hỏi tri thức (tài liệu + bản nháp sau gather/synthesize): nguồn công khai, truy vấn đã
# qua public_queries, nên mọi người dùng dùng chung. Tăng phiên bản khi nạp lại cơ sở tri thức.
EVIDENCE_CACHE_VERSION = "research-v1"
EVIDENCE_TTL_SECONDS = 7 * 24 * 3600
EVIDENCE_FIELDS = ("documents", "draft", "retrieval_status", "english_query", "web_fallback_done")
PROMPT_DIGEST = hashlib.sha256(PROMPT.encode()).hexdigest()[:16]


def _normalized(text):
    return " ".join(unicodedata.normalize("NFC", text or "").casefold().split())


def seconds_left():
    deadline = _deadline.get()
    return None if deadline is None else deadline - asyncio.get_running_loop().time()


def reference(source_id, source, outside=True):
    """Một dòng tài liệu tham khảo: đoạn sách của thư viện HercFit theo chương/trang, nguồn web kèm nhãn ngoài thư viện."""
    text = f"{source.get('title') or 'Tài liệu'} — {source.get('url') or book_location(source)}"
    return (
        text + " (nguồn ngoài thư viện HercFit)"
        if outside and not source_id.startswith("kb:")
        else text
    )


def findings(claims, documents, heading, outside=False):
    """Các khẳng định dạng gạch đầu dòng với tài liệu tham khảo đánh số, mỗi nguồn một số. outside gắn nhãn cho
    nguồn web khi câu trả lời tri thức có thể trộn đoạn sách của thư viện với web."""
    references = {}
    lines = []
    for claim in claims[:8]:
        source = documents[claim.source_id]
        if claim.source_id not in references:
            references[claim.source_id] = (
                len(references) + 1,
                reference(claim.source_id, source, outside),
            )
        note = (
            " (các nguồn chưa thống nhất)"
            if claim.conflict
            else ""
            if claim.applicable
            else " (không khớp hoàn toàn với yêu cầu)"
        )
        lines.append(f"- {claim.claim}{note} [{references[claim.source_id][0]}]")
    return [heading, *lines, "", "Nguồn:", *[f"[{i}] {ref}" for i, ref in references.values()]]


def book_location(source):
    """Chương và số trang in của một đoạn trích đã tuyển chọn; số trang của file vật lý không có ý nghĩa với người đọc."""
    parts = [source.get("heading")]
    if source.get("page_label"):
        parts.append(f"tr. {source['page_label']}")
    return ", ".join(p for p in parts if p) or f"phiên bản {source.get('version', '?')}"


def research_evidence(claims, documents, status):
    """Các khẳng định đã kiểm chứng được đánh số cùng tài liệu tham khảo, để câu trả lời cá nhân hoá trích dạng [n]."""
    numbers, references, items = {}, [], []
    for claim in claims[:10]:
        source = documents[claim.source_id]
        if claim.source_id not in numbers:
            numbers[claim.source_id] = len(numbers) + 1
            references.append(
                {"n": numbers[claim.source_id], "text": reference(claim.source_id, source)}
            )
        note = (
            "các nguồn chưa thống nhất"
            if claim.conflict
            else None
            if claim.applicable
            else "không khớp hoàn toàn với yêu cầu"
        )
        items.append(
            {
                "n": numbers[claim.source_id],
                "claim": claim.claim,
                "quote": claim.quote[:300],
                **({"note": note} if note else {}),
            }
        )
    return {
        "status": status if items else "insufficient",
        "claims": items,
        "references": references,
    }


def consulted(documents, limit=4):
    rows = [d for d in documents.values() if public_url(d.get("url", ""))][:limit]
    return (
        ["Đã xem:", *[f"- {d.get('title') or d['url']} — {d['url']}" for d in rows]] if rows else []
    )


def searched(documents):
    """Những gì lượt tra cứu đã đọc, tách thư viện HercFit với web: "2 đoạn trong thư viện HercFit và 3 nguồn web"."""
    local = sum(1 for key in documents if key.startswith("kb:"))
    parts = [
        f"{local} đoạn trong thư viện HercFit" if local else "",
        f"{len(documents) - local} nguồn web chính thống" if len(documents) > local else "",
    ]
    return " và ".join(p for p in parts if p) or "các nguồn hiện có"


def partial_answer(target, claims, documents, weak=False):
    """Những gì các nguồn nói khi chúng không giải quyết được câu hỏi tri thức; không bao giờ là phỏng đoán của chính ta."""
    if not claims:
        return "\n".join(
            [
                f'Mình đã xem {searched(documents)} nhưng không thấy thông tin đủ tin cậy về "{target}".',
                "",
                *consulted(documents),
            ]
        ).strip()
    caveat = (
        "Các nguồn này chưa đủ tin cậy hoặc chưa đủ căn cứ, nên đây chỉ là thông tin tham khảo."
        if weak
        else "Đây là thông tin tham khảo, chưa đủ căn cứ để trả lời chắc chắn."
    )
    return "\n".join(
        [
            f'Mình chưa tìm được câu trả lời chắc chắn cho "{target}". {caveat}',
            "",
            *findings(claims, documents, "Các nguồn có nói:", outside=True),
        ]
    )


def catalog_followup(target, claims, documents):
    """(câu trả lời, form) sau khi tra cứu catalog bài tập không dựng được bản ghi lưu được.

    Món ăn không còn tra cứu web: catalog chưa có món thì thẻ món thiếu hỏi người dùng (services/food_gap.py)."""
    searched = f'Mình đã tìm {len(documents)} nguồn trên web cho "{target}"'
    # Chỉ những dữ kiện bản ghi cần, về chính bài tập đó.
    claims = [
        c
        for c in claims
        if relevance(target, c.quote) >= 0.5
        and not catalog_choice.QUESTION.search(normalize_food_text(c.quote))
        and c.field.startswith(("configuration", "muscle"))
    ]
    reply = [
        f"{searched} nhưng chưa đủ căn cứ để lưu bài tập vào catalog.",
        "",
        *(findings(claims, documents, "Các nguồn có nói:") if claims else consulted(documents)),
    ]
    return "\n".join(reply).strip(), catalog_choice.manual_form(target)


class ResearchV2:
    def __init__(self, models, tavily, store, settings: AgentSettings, jev=None, cache=None):
        self.models, self.tavily, self.store, self.settings = models, tavily, store, settings
        self.jev, self.cache = jev, cache

        def observed(fn, name):
            async def call(state):
                if state["run_id"]:
                    annotate(business_run_id=state["run_id"])
                return await fn(state)

            return call

        graph = StateGraph(AgentState)
        graph.add_node("research_plan", observed(self.plan, "research_plan"))
        graph.add_node("research_gather", observed(self.gather, "research_gather"))
        graph.add_node("research_synthesize", observed(self.synthesize, "research_synthesize"))
        graph.add_node("research_validate", observed(self.validate, "research_validate"))
        graph.add_edge(START, "research_plan")
        # Các bản ghi catalog tương tự kết thúc vòng bằng một lựa chọn thay vì tiêu ngân sách web.
        graph.add_conditional_edges(
            "research_plan",
            lambda s: END if s["research_work"].get("choice") else "research_gather",
            {END: END, "research_gather": "research_gather"},
        )
        graph.add_edge("research_gather", "research_synthesize")
        graph.add_edge("research_synthesize", "research_validate")
        graph.add_edge("research_validate", END)
        self.graph = graph.compile()

    async def invoke(self, state):
        try:
            if state.get("tool_count", 0) >= self.settings.MAX_TOOL_CALLS:
                raise BudgetExceeded("Tool limit")
            async with research_lease(self.store, state):
                await reserve(self.store, state["run_id"], "rounds")
                seconds = mode.policy(state).research_seconds
                deadline = _deadline.set(asyncio.get_running_loop().time() + seconds)
                try:
                    async with asyncio.timeout(seconds):
                        result = await self.graph.ainvoke(state)
                finally:
                    _deadline.reset(deadline)
                async with self.store.pool.connection() as conn:
                    usage = await (
                        await conn.execute(
                            "SELECT web,search,llm,rounds FROM agent_research_budgets WHERE run_id=%s",
                            (state["run_id"],),
                        )
                    ).fetchone()
                result["research_usage"] = dict(usage)
                annotate(
                    research=True,
                    research_mode="v2",
                    research_web_calls=usage["web"],
                    research_search_calls=usage["search"],
                    research_llm_calls=usage["llm"],
                    research_rounds=usage["rounds"],
                )
            keys = (
                "research_usage",
                "research_work",
                "research_result",
                "research_answer",
                "research_trace",
                "candidate",
                "sources",
                "illustrations",
                "status",
                "error",
                "jev_events",
                "jev_rejections",
                "clarification",
                "catalog_choice",
                "tool_outputs",
                "prepared_reply",
                "research_evidence",
                "route_trace",
            )
            return {
                **{k: result[k] for k in keys if k in result},
                "research_count": state.get("research_count", 0) + 1,
            }
        except Exception as exc:
            # Chỉ hỏi người dùng những gì họ có thể xử lý: hết ngân sách, thiếu nhà cung cấp web
            # hoặc chủ đề lâm sàng. Lỗi xử lý là lỗi, không bao giờ là một form.
            asks = isinstance(exc, (BudgetExceeded, TavilyUnavailable, ClinicalQuestion))
            annotate(
                error_code=type(exc).__name__,
                budget_exceeded=isinstance(exc, BudgetExceeded),
                status="needs_input" if asks else "failed",
            )
            status = ResearchStatus.NEEDS_USER_INPUT if asks else ResearchStatus.FAILED
            if state["decision"].get("personalize") and not isinstance(exc, ClinicalQuestion):
                # Câu trả lời cá nhân hoá vẫn lấy từ dữ liệu của người dùng; tra cứu chỉ là không thêm bằng chứng.
                return {
                    "research_count": state.get("research_count", 0) + 1,
                    "status": "running",
                    "error": None,
                    "research_result": ResearchResult(
                        status=status, error_code=type(exc).__name__
                    ).model_dump(mode="json"),
                    "research_evidence": {"status": "unavailable", "claims": [], "references": []},
                    "route_trace": [
                        *(state.get("route_trace") or []),
                        {
                            "stage": "research",
                            "status": "unavailable",
                            "error_code": type(exc).__name__,
                        },
                    ],
                }
            if isinstance(exc, ClinicalQuestion):
                error = "Câu hỏi liên quan chấn thương hoặc y khoa cần được chuyên gia đánh giá. HercFit chưa đủ căn cứ để đề xuất điều trị hoặc phác đồ phục hồi."
            elif isinstance(exc, TavilyUnavailable):
                error = "Chưa cấu hình tìm kiếm web; hãy cung cấp thông tin dinh dưỡng hoặc bài tập kèm nguồn."
            else:
                error = (
                    "Nghiên cứu chưa hoàn tất ("
                    + type(exc).__name__
                    + "). Không có dữ liệu được ghi."
                )
            return {
                "research_count": state.get("research_count", 0) + 1,
                "research_result": ResearchResult(
                    status=status, error_code=type(exc).__name__
                ).model_dump(mode="json"),
                "status": "needs_input" if asks else "failed",
                "error": error,
            }

    async def evaluate(self, state, phase, projection, questions):
        """Jev là bước kiểm chứng bằng chứng mang tính tư vấn, không bao giờ là nguồn hay bên ghi dữ liệu."""
        if self.jev is None:
            return {
                "status": "unknown",
                "enforced": False,
                "mode": "off",
                "reason": "disabled",
            }, list(state.get("jev_events", []))
        result = await self.jev.evaluate(
            state, phase=phase, projection=projection, questions=questions
        )
        # Chỉ metadata: không có bản nháp, đoạn trích nguồn, định danh hay nội dung câu hỏi.
        event = {
            "phase": phase,
            **{
                k: result[k]
                for k in (
                    "status",
                    "mode",
                    "enforced",
                    "reason",
                    "model",
                    "usage",
                    "cost",
                    "duration_ms",
                    "cached",
                    "fingerprint",
                )
                if k in result
            },
        }
        event["answers"] = result.get("answers", {})
        return result, [*state.get("jev_events", []), event]

    @staticmethod
    def probability(result, name):
        value = result.get("answers", {}).get(name, {}).get("noul")
        return (
            value
            if result.get("status") == "ok"
            and isinstance(value, (float, int))
            and not isinstance(value, bool)
            and 0 <= value <= 1
            else None
        )

    @staticmethod
    def evidence_projection(work):
        # Chỉ chuyển bằng chứng công khai, giữ đúng các đoạn trích đã dùng để tổng hợp.
        return [
            {
                k: v
                for k, v in source.items()
                if k in {"source_id", "title", "url", "content", "version", "page", "published_at"}
            }
            for source in work["documents"].values()
        ]

    async def plan(self, state):
        ctx = request_context.get()
        d = state["decision"]
        query, queries, dropped = public_queries(
            d.get("research_query"), d.get("research_queries"), ctx.private_values
        )
        qa = d.get("intent") in QA_INTENTS
        # Router có thể viết lại "tôi đang đau gối" thành một câu trung tính: kiểm tra cả tin nhắn gốc của người dùng.
        if qa and any(clinical_topic(q) for q in [query, *queries, latest_request(state)]):
            raise ClinicalQuestion("Clinical question requires professional evaluation")
        domain = d.get("domain")
        # Tra cứu catalog chỉ cho bài tập; món ăn chưa có thì hỏi bằng thẻ món thiếu (services/food_gap.py).
        if not qa and domain != "exercises":
            raise ValueError("Invalid research domain")
        # Kho sách chủ yếu bằng tiếng Anh; router được dặn luôn có một bản tiếng Anh nhưng code không tự dịch được.
        english = any(is_english(q) for q in [query, *queries])
        annotate(research_queries=len(queries), dropped_queries=dropped, english_query=english)
        distinct = bool(d.get("create_distinct")) and not qa
        lookup = None
        if not qa:
            lookup = await ctx.backend.call("resolve_" + domain, {"query": query}, ctx.token)
        plan = ResearchPlan(
            intent=d["intent"],
            target=query,
            queries=queries,
            confirmation_required=not qa,
            output_schema="claims" if qa else domain,
            preferred_sources=["approved_knowledge", "professional_organizations"]
            if qa or domain == "exercises"
            else ["manufacturer_label", "nutrition_database"],
            required_fields=[]
            if qa
            else [
                k
                for k, v in (
                    FoodCreate if domain == "foods" else ExerciseCreate
                ).model_fields.items()
                if v.is_required()
            ],
            distinct_from=[m["name_vi"] for m in lookup["matches"][:5]] if distinct else [],
        )
        work = {
            "plan": plan.model_dump(),
            "qa": qa,
            "documents": {},
            "lookup": lookup,
            "distinct": distinct,
            "english_query": english,
            "dropped_queries": dropped,
        }
        update = {"research_work": work, "research_answer": None}
        if lookup and lookup["status"] != "MISSING" and not distinct:
            # Ưu tiên database: người dùng chọn một bản ghi có sẵn hoặc xác nhận biến thể mới trước mọi lần gọi web.
            clarification, choice = catalog_choice.form(
                domain, query, {"query": lookup, "name": None}
            )
            work["choice"] = True
            noun = "món" if domain == "foods" else "bài tập"
            update.update(
                status="needs_input",
                clarification=clarification,
                catalog_choice=choice,
                prepared_reply=f'Catalog đã có {noun} giống hoặc gần giống "{query}". Bạn chọn dùng bản có sẵn hoặc tạo {noun} mới bên dưới.',
                research_result=ResearchResult(status=ResearchStatus.NEEDS_USER_INPUT).model_dump(
                    mode="json"
                ),
                error=f'Catalog đã có bản ghi giống hoặc gần giống "{query}"; cần người dùng chọn dùng bản có sẵn hay tạo biến thể mới.',
                tool_outputs=[
                    *state.get("tool_outputs", []),
                    {
                        "tool": "resolve_" + domain,
                        "ok": True,
                        "output": lookup,
                        "arguments": {"query": query},
                    },
                ],
            )
        return update

    def evidence_key(self, state, work):
        """Khoá của bằng chứng: mọi thứ quyết định tài liệu và bản nháp, không có gì riêng của người dùng ngoài
        mô tả trình độ thô dùng khi truy hồi."""
        decision, policy, plan = state["decision"], mode.policy(state), work["plan"]
        descriptor = (
            personal_context.retrieval_descriptor(
                state.get("user_context"), decision.get("topic") or "general"
            )
            if decision.get("personalize")
            else None
        )
        models = getattr(self.settings, "AGENT_MODELS", None) or {}
        return cache_key([
            EVIDENCE_CACHE_VERSION,
            PROMPT_DIGEST,
            models.get("research") or getattr(self.settings, "DEFAULT_MODEL", None),
            bool(getattr(self.settings, "RAG_ENABLED", False)),
            AUTHORITATIVE_DOMAINS,
            plan["intent"],
            policy.deep,
            policy.documents,
            _normalized(plan["target"]),
            [_normalized(q) for q in plan["queries"]],
            descriptor,
        ])

    async def gather(self, state):
        work = dict(state["research_work"])
        if work["qa"] and self.cache is not None:
            work["cache_key"] = self.evidence_key(state, work)
            hit = await self.cache.get("research", work["cache_key"])
            if hit:
                # Cache hit: bỏ qua truy hồi, web, Jev local và bản nháp LLM; validate vẫn kiểm lại như mọi lượt.
                work.update({k: hit.get(k) for k in EVIDENCE_FIELDS}, cached=True)
                work["illustrations"] = hit.get("illustrations") or []
                return {"research_work": work}
        docs = {}
        ctx = request_context.get()
        query = work["plan"]["target"]
        if work["qa"] and self.settings.RAG_ENABLED:
            queries = list(work["plan"]["queries"])
            decision = state["decision"]
            descriptor = (
                personal_context.retrieval_descriptor(
                    state.get("user_context"), decision.get("topic") or "general"
                )
                if decision.get("personalize")
                else None
            )
            policy = mode.policy(state)
            if policy.deep:
                # Chế độ Plan: mỗi câu hỏi con của router một lần truy hồi, để mọi khía cạnh đều có đoạn trích.
                docs, work["retrieval_status"] = await self.aspects(
                    ctx, query, queries, descriptor, policy.documents
                )
            else:
                if descriptor:
                    # Chỉ cơ sở tri thức nội bộ (không bao giờ web): các đoạn trích phù hợp trình độ của người dùng này.
                    english = next((q for q in queries if is_english(q)), query)
                    queries = [(descriptor + ". " + english)[:300], *queries][:3]
                try:
                    # Các cách diễn đạt lại của router (một bản tiếng Anh cho kho tiếng Anh) mở rộng độ phủ khi truy hồi.
                    docs, work["retrieval_status"] = await retrieve_knowledge(
                        ctx.backend, ctx.token, query, queries=queries, limit=6 if descriptor else 4
                    )
                except Exception:
                    work["retrieval_status"] = "unavailable"
        # Bằng chứng nội bộ được chấm điểm trước. Web chỉ được dùng lúc này nếu truy hồi nội bộ rỗng.
        if docs:
            allowed = await reserve_documents(self.store, state["run_id"], list(docs))
            docs = {k: v for k, v in docs.items() if k in allowed}
        if not docs:
            docs = await self.web(state, work["plan"]["queries"])
        work["documents"] = docs
        events = list(state.get("jev_events", []))
        if docs and any(k.startswith("kb:") for k in docs):
            evaluation, events = await self.evaluate(
                state,
                "local",
                {"request": work["plan"]["target"], "sources": self.evidence_projection(work)},
                get_questions("research.local"),
            )
            work["jev_local_status"] = evaluation.get("status", "unknown")
            work["jev_local_enforced"] = bool(evaluation.get("enforced"))
            probability = self.probability(evaluation, "local_insufficient")
            if evaluation.get("enforced") and probability is not None and probability >= 0.90:
                # Thêm nguồn web, giữ lại các đoạn trích KB hữu ích.
                added = await self.supplement(state, work, redraft=False)
                if added:
                    work = added[0]
                work["web_fallback_done"] = True
        return {"research_work": work, "jev_events": events}

    @staticmethod
    async def aspects(ctx, query, queries, descriptor, limit):
        """(tài liệu, trạng thái) khi truy hồi riêng từng câu hỏi con (song song), gộp xen kẽ theo thứ hạng và khử trùng.
        Không có câu hỏi con thì câu hỏi chính được truy hồi."""

        async def one(aspect):
            extra = [(descriptor + ". " + aspect)[:300]] if descriptor else []
            try:
                return await retrieve_knowledge(
                    ctx.backend, ctx.token, aspect, queries=extra, limit=4
                )
            except Exception:
                return {}, "unavailable"

        results = await asyncio.gather(
            *(one(a) for a in ([q for q in queries if q != query] or [query])[:3])
        )
        merged = {}
        for rank in range(4):
            for found, _ in results:
                rows = list(found.values())
                if rank < len(rows) and rows[rank]["source_id"] not in merged:
                    merged[rows[rank]["source_id"]] = rows[rank]
        statuses = [status for _, status in results]
        status = (
            "ok" if merged else next((s for s in statuses if s != "unavailable"), "unavailable")
        )
        annotate(research_aspects=len(results), aspect_documents=len(merged))
        return dict(list(merged.items())[:limit]), status

    async def supplement(self, state, work, *, redraft):
        """(work mới, bản nháp mới hoặc None) với nguồn web gộp sau bằng chứng đã có; None khi không thêm được gì.

        Đây là bước bổ sung: lỗi nhà cung cấp, hết ngân sách hay sắp hết giờ chỉ có nghĩa là không có thêm nguồn,
        không bao giờ làm mất các đoạn trích (và bản nháp) từ cơ sở tri thức."""
        left = seconds_left()
        if left is not None and left < SUPPLEMENT_MIN_SECONDS:
            annotate(web_supplement="skipped_deadline")
            return None
        trial = {**work}
        try:
            async with asyncio.timeout(None if left is None else left - VALIDATE_RESERVE_SECONDS):
                web = await self.web(state, work["plan"]["queries"])
                if not web:
                    annotate(web_supplement="empty")
                    return None
                trial["documents"] = {**work["documents"], **web}
                # draft() thu gọn trial['documents'] về đúng các đoạn đã gửi cho model.
                draft = await self.draft(state, trial) if redraft else None
        except Exception as exc:
            annotate(web_supplement="failed", web_supplement_error=type(exc).__name__)
            return None
        annotate(web_supplement="added", web_documents=len(web))
        return trial, draft

    async def web(self, state, queries):
        async def budget(kind):
            await reserve(self.store, state["run_id"], kind)

        decision = state["decision"]
        qa = decision.get("intent") in QA_INTENTS
        # Câu hỏi tri thức: chỉ nhà xuất bản chính thống. Tra cứu catalog (nhãn sản phẩm, bảng dinh dưỡng) giữ cấu hình cũ.
        domains = list(AUTHORITATIVE_DOMAINS) if qa else self.settings.RESEARCH_SOURCE_DOMAINS
        rows = []
        for query in queries:
            kwargs = {"reserve": budget}
            if domains:
                kwargs["domains"] = domains
            rows.extend(await self.tavily.search(query, **kwargs))
        if qa:
            # Tavily đã lọc theo domain; code vẫn kiểm lại từng URL (kết quả cache, chuyển hướng, kết quả lọt lưới).
            rows = [r for r in rows if authoritative(r["url"])]
        target = ((state.get("research_work") or {}).get("plan") or {}).get("target") or queries[0]
        product = (
            target
            if decision.get("domain") == "foods" and decision.get("intent") not in QA_INTENTS
            else None
        )
        catalog = decision.get("intent") not in QA_INTENTS and decision.get("domain")
        rows = rank_sources(rows, target, domain=catalog, product=product)
        allowed = await reserve_documents(self.store, state["run_id"], [r["url"] for r in rows])
        rows = [r for r in rows if r["url"] in allowed]
        # Chỉ lấy toàn văn ở nơi lấy được: trang mạng xã hội chặn trích xuất và dù sao cũng chỉ là ý kiến.
        thin = [r["url"] for r in rows if len(r.get("content", "")) < 600 and not social(r["url"])][
            :3
        ]
        extracted = await self.tavily.extract(thin, reserve=budget) if thin else []
        content = {r["url"]: r["raw_content"] for r in extracted}
        return {
            r["url"]: {
                **r,
                "source_id": r["url"],
                "content": content.get(r["url"], r["content"])[:12000],
                "retrieved_at": datetime.now(timezone.utc).isoformat(),
            }
            for r in rows
        }

    async def draft(self, state, work):
        await reserve(self.store, state["run_id"], "llm")
        domain = state["decision"].get("domain")
        schema = (
            ""
            if work["qa"]
            else "\nSchema backend của payload: "
            + json.dumps(
                (FoodCreate if domain == "foods" else ExerciseCreate).model_json_schema(),
                ensure_ascii=False,
            )
        )
        # Ngữ cảnh bằng chứng có giới hạn; lịch sử/hồ sơ riêng tư không bao giờ được gửi sang bước tra cứu.
        documents = bounded_documents(work["documents"])
        # Bước kiểm chứng thấy đúng các đoạn trích mà model đã được đưa.
        work["documents"] = {r["source_id"]: r for r in documents}
        # Nguồn dạng văn bản thuần dưới nhãn ngắn: model chép "S2" chính xác, còn URL dài thì không phải lúc nào cũng vậy.
        labels = {f"S{i}": row["source_id"] for i, row in enumerate(documents, 1)}
        plan = work["plan"]
        task = (
            "Trả lời câu hỏi kiến thức bằng claims có nguồn."
            if work["qa"]
            else f"Dựng payload {domain} cho catalog HercFit từ các claims."
        )
        if plan.get("distinct_from"):
            task += " Biến thể mới, phân biệt với: " + ", ".join(plan["distinct_from"]) + "."
        sources = "\n\n".join(
            f"[{label}] {row.get('title') or ''} — {row.get('url') or row['source_id']}\n{row['content']}"
            for label, row in zip(labels, documents)
        )
        message = await self.models.get("research").ainvoke(
            [
                SystemMessage(content=PROMPT + schema),
                HumanMessage(
                    content=f"Mục tiêu: {plan['target']}\nNhiệm vụ: {task}\n\nNguồn:\n{sources}"
                ),
            ]
        )
        return parse_draft(message, labels)

    async def synthesize(self, state):
        work = dict(state["research_work"])
        if work.get("cached"):
            return {"research_work": work}
        if not work["documents"]:
            work["draft"] = ResearchDraft(missing_fields=["nguồn xác minh"]).model_dump()
            return {"research_work": work}
        draft = await self.draft(state, work)
        # Yêu cầu cá nhân hoá cần nguyên tắc, không cần câu trả lời đầy đủ cho mục tiêu riêng của người dùng: các
        # khẳng định đã kiểm chứng từ cơ sở tri thức được giữ, và chỉ tìm trên web khi sách không có gì.
        # Chế độ Plan luôn tra thêm web chính thống khi bản nháp chưa đủ, kể cả đã có nguyên tắc cho câu trả lời cá nhân.
        personal_evidence = (
            state["decision"].get("personalize") and draft.claims and not mode.policy(state).deep
        )
        if (
            work["qa"]
            and not draft.sufficient
            and not work.get("web_fallback_done")
            and not personal_evidence
            and any(k.startswith("kb:") for k in work["documents"])
        ):
            # Một phương án dự phòng thích ứng, với cùng ngân sách bền vững và hạn chót. Nguồn web được gộp sau
            # các đoạn trích KB (không thay thế chúng); thất bại thì giữ nguyên bản nháp từ KB.
            added = await self.supplement(state, work, redraft=True)
            if added:
                work, draft = added
        work["draft"] = draft.model_dump()
        return {"research_work": work}

    async def validate(self, state):
        work = state["research_work"]
        draft = ResearchDraft.model_validate(work["draft"])
        domain = state["decision"].get("domain")
        product = work["plan"]["target"] if domain == "foods" and not work["qa"] else None

        def url_of(source_id):
            return str((work["documents"].get(source_id) or {}).get("url") or "")

        # Độ tin cậy là đánh giá của sổ đăng ký nguồn về nhà xuất bản; nhãn do model tự đặt bị bỏ.
        # Câu trả lời tri thức có thể nhắc lại các con số của chính câu hỏi; giá trị catalog phải được trích dẫn.
        context = work["plan"]["target"] if work["qa"] else ""
        checked = [
            c.model_copy(update={"authority": rate(c.source_id, url_of(c.source_id), product).tier})
            for c in verify_claims(
                draft.claims, work["documents"], strict=not work["qa"], context=context
            )
        ]
        dropped = (
            len(draft.claims)
            - len(checked)
            - sum(1 for c in draft.claims if c.conflict or not c.applicable)
        )
        missing = list(draft.missing_fields)
        conflicts = list(draft.conflicts)
        if any(c.conflict for c in draft.claims):
            conflicts.append("Nguồn bất đồng")
        if not checked or not draft.sufficient:
            missing.append("bằng chứng đầy đủ")
        if checked and not quality_gate(checked, url_of, product):
            conflicts.append("Cần kiểm duyệt chất lượng nguồn")
        candidate = None
        if not work["qa"]:
            schema = FoodCreate if domain == "foods" else ExerciseCreate
            draft.payload.pop("image_url", None)  # ảnh được nhập lên Cloudinary sau khi xác nhận
            cleared = []
            try:
                payload = schema.model_validate(draft.payload).model_dump(mode="json")
                # Giá trị không có bằng chứng ở mức trường được xoá về null/mặc định, không bao giờ giữ vì tin tưởng.
                payload, needed, cleared = audit(domain, payload, checked, url_of)
                payload = schema.model_validate(payload).model_dump(mode="json")
                missing.extend(needed)
            except ValueError:
                payload = draft.payload
                missing.append("backend schema")
            cited = {c.source_id for c in checked}
            sources = [
                {
                    "source_id": key,
                    "url": url_of(key),
                    "title": str(doc.get("title") or "")[:500],
                    "retrieved_at": str(doc["retrieved_at"]) if doc.get("retrieved_at") else None,
                }
                for key, doc in work["documents"].items()
                if key in cited
            ]
            if domain == "foods" and "backend schema" not in missing:
                payload["data_quality"] = {
                    "research": {
                        "sources": [s["url"] for s in sources if s["url"]],
                        "unverified_fields": cleared,
                    }
                }
            draft = draft.model_copy(update={"payload": payload})
            candidate = {
                "schema_version": 2,
                "domain": domain,
                "query": work["plan"]["target"],
                "payload": payload,
                "evidence": [c.model_dump() for c in checked],
                "sources": sources,
                "unverified_fields": cleared,
                "missing_fields": missing,
                "conflicts": conflicts,
            }
        events = list(state.get("jev_events", []))
        rejections = dict(state.get("jev_rejections", {}))
        if not missing and not conflicts:
            projection = {
                "request": work["plan"]["target"],
                "sources": self.evidence_projection(work),
                "draft": draft.model_dump(mode="json"),
            }
            fingerprint = hashlib.sha256(
                json.dumps(
                    projection, sort_keys=True, ensure_ascii=False, separators=(",", ":")
                ).encode()
            ).hexdigest()
            evaluation, events = await self.evaluate(
                state, "final", projection, get_questions("research.final")
            )
            # Một lần từ chối đã biết là thuộc tính của đúng bằng chứng/bản nháp này. Đổi
            # chế độ hay cạn sổ ngân sách không được biến nó thành chấp thuận.
            rejection = rejections.get(fingerprint, {})
            if evaluation.get("enforced"):
                supported = self.probability(evaluation, "supported")
                conflict = self.probability(evaluation, "conflict")
                sufficient = self.probability(evaluation, "sufficient")
                if (
                    supported is not None
                    and supported <= 0.10
                    or conflict is not None
                    and conflict >= 0.90
                ):
                    rejection = {
                        **rejection,
                        "conflict": "Jev: khẳng định thiếu căn cứ hoặc mâu thuẫn nguồn",
                    }
                if sufficient is not None and sufficient <= 0.10:
                    rejection = {**rejection, "missing": "Jev: chưa đáp ứng đầy đủ yêu cầu"}
            if rejection:
                rejections[fingerprint] = rejection
                if rejection.get("conflict"):
                    conflicts.append(rejection["conflict"])
                if rejection.get("missing"):
                    missing.append(rejection["missing"])
        clarification = choice = None
        found = None
        if candidate is not None and not missing and not conflicts:
            secret = self.settings.RESEARCH_ATTESTATION_SECRET
            found = await catalog_choice.lookups(domain, candidate["query"], payload["name_vi"])
            if secret is None:
                missing.append("chứng thực research chưa được cấu hình")
            elif work.get("distinct") and catalog_choice.name_taken(found):
                missing.append("name_vi: trùng tên bản ghi có sẵn, cần tên phân biệt")
            else:
                # Chỉ lưu và ký sau khi qua cả cổng tất định LẪN cổng Jev.
                candidate["research_id"] = await self.store.research(state, candidate)
                candidate["attestation"] = catalog_choice.attest(
                    candidate, state["user_id"], secret.get_secret_value()
                )
                resolution, existing = catalog_choice.settle(
                    found, "create_distinct" if work.get("distinct") else "create"
                )
                if resolution:
                    candidate.update(catalog_choice.revise(candidate, resolution, found, existing))
                else:
                    clarification, choice = catalog_choice.form(
                        domain, candidate["query"], found, candidate
                    )
        status = (
            ResearchStatus.NEEDS_REVIEW
            if conflicts
            else ResearchStatus.INSUFFICIENT_EVIDENCE
            if missing
            else ResearchStatus.NEEDS_USER_INPUT
            if choice
            else ResearchStatus.COMPLETED
        )
        result = ResearchResult(
            status=status, claims=checked, missing_fields=missing, conflicts=conflicts
        )
        annotate(
            source_count=len(work["documents"]),
            citation_count=len(checked),
            dropped_claims=max(0, dropped),
            missing_count=len(missing),
            conflict_count=len(conflicts),
            sufficient=not missing and not conflicts,
        )
        # Trích dẫn đã kiểm chứng về khẩu phần/công thức khác: không bao giờ lưu như dữ kiện, chỉ hiển thị như ước tính.
        related = [
            c.model_copy(update={"authority": rate(c.source_id, url_of(c.source_id), product).tier})
            for c in related_claims(draft.claims, work["documents"], context)
        ]
        complete = status == ResearchStatus.COMPLETED
        sources = []
        for claim in [*checked, *([] if complete else related)]:
            source = work["documents"][claim.source_id]
            if public_url(source.get("url", "")):
                sources.append(
                    {"title": source.get("title", ""), "url": source["url"], "content": claim.quote}
                )
        answer = (
            findings(
                checked, work["documents"], "Theo các nguồn đã kiểm chứng:", outside=work["qa"]
            )
            if checked
            else []
        )
        if work["plan"]["intent"] == "TRAINING_PLAN" and answer:
            answer.insert(
                0,
                "Đề xuất tham khảo dựa trên nguồn bên dưới. Để cá nhân hóa, cần mục tiêu, số buổi mỗi tuần và kinh nghiệm tập hiện tại.",
            )
        if work["qa"] and answer and injury_prevention(work["plan"]["target"]):
            answer.insert(
                0,
                "Thông tin phòng ngừa chung từ nguồn bên dưới, không thay cho chẩn đoán. Nếu đang đau hoặc đã chấn thương, hãy gặp chuyên gia y tế.",
            )

        async def image_budget(kind):
            await reserve(self.store, state["run_id"], kind)

        if work.get("cached"):
            # Ảnh đã tìm ở lượt miss (kể cả khi lần tìm ảnh hết 2 s và rỗng): không tìm lại khi hit.
            images = work.get("illustrations") or []
        else:
            images = (
                await find_illustrations(
                    self.tavily, work["plan"]["target"], domain, reserve=image_budget
                )
                if complete or choice
                else []
            )
        if complete and work.get("cache_key") and not work.get("cached"):
            # Chỉ bằng chứng đã đủ mới được cache: thiếu nguồn hay mâu thuẫn thì lần sau tra lại.
            await self.cache.set(
                "research",
                work["cache_key"],
                {**{k: work.get(k) for k in EVIDENCE_FIELDS}, "illustrations": images},
                EVIDENCE_TTL_SECONDS,
            )
        if candidate is not None:
            candidate["missing_fields"] = missing
            candidate["conflicts"] = conflicts
            candidate["image_candidates"] = images
        update = {
            "research_result": result.model_dump(mode="json"),
            "candidate": candidate,
            "sources": sources,
            "illustrations": images[:1],
            "research_answer": "\n".join(answer) if work["qa"] and complete else None,
            "research_trace": [c.model_dump() for c in checked],
            "jev_events": events,
            "jev_rejections": rejections,
            "status": "running" if complete else "needs_input",
            "error": None if complete else "Chưa đủ căn cứ: " + ", ".join(missing + conflicts),
        }
        if work["qa"] and state["decision"].get("personalize"):
            # Node trả lời viết câu trả lời từ dữ liệu của người dùng cộng với bằng chứng này; không có văn bản soạn sẵn.
            rejected = any(rejection for rejection in rejections.values()) and any(
                c.startswith("Jev") for c in conflicts + missing
            )
            evidence = research_evidence(
                [] if rejected else (checked or related),
                work["documents"],
                "verified" if complete else "partial",
            )
            update.update(
                status="running",
                error=None,
                research_answer=None,
                research_evidence=evidence,
                route_trace=[
                    *(state.get("route_trace") or []),
                    {
                        "stage": "research",
                        "status": evidence["status"],
                        "retrieval": work.get("retrieval_status"),
                        "english_query": work.get("english_query"),
                        "documents": len(work["documents"]),
                        "claims": len(draft.claims),
                        "verified": len(checked),
                        "cached": bool(work.get("cached")),
                    },
                ],
            )
            return update
        if work["qa"] and not complete:
            # Câu hỏi tri thức nhận được những gì các nguồn thực sự nói, đánh dấu là chưa xác nhận, thay vì một form.
            # Những khẳng định Jev thấy không có căn cứ hoặc mâu thuẫn thì không nhắc lại, chỉ nêu các nguồn đã tham khảo.
            rejected = any(rejection for rejection in rejections.values()) and any(
                c.startswith("Jev") for c in conflicts + missing
            )
            update.update(
                status="running",
                error=None,
                research_answer=partial_answer(
                    work["plan"]["target"],
                    [] if rejected else [*checked, *related],
                    work["documents"],
                    weak=bool(conflicts),
                ),
            )
        elif candidate is not None and not complete and not choice:
            # Con người tham gia quyết định với những gì tra cứu tìm được: chọn thông tin bài tập trên form.
            # Khi các nguồn bất đồng chính là lúc người dùng nên chọn, nên các con số còn tranh cãi được giữ lại.
            material = [
                c.model_copy(
                    update={"authority": rate(c.source_id, url_of(c.source_id), product).tier}
                )
                for c in verified_claims(draft.claims, work["documents"])
            ]
            reply, form = catalog_followup(work["plan"]["target"], material, work["documents"])
            update.update(prepared_reply=reply, clarification=form)
        if choice:
            update.update(
                clarification=clarification,
                catalog_choice=choice,
                prepared_reply=f'Kết quả nghiên cứu "{payload["name_vi"]}" trùng hoặc gần giống bản đã có trong catalog. '
                "Bạn chọn dùng bản có sẵn hoặc tạo bản mới bên dưới.",
                error=f'Bản ghi nghiên cứu "{payload["name_vi"]}" trùng hoặc gần giống bản có sẵn trong catalog; cần người dùng chọn dùng bản có sẵn hay tạo biến thể mới.',
                tool_outputs=[
                    *state.get("tool_outputs", []),
                    *(
                        {
                            "tool": "resolve_" + domain,
                            "ok": True,
                            "output": found[key],
                            "arguments": {"query": query},
                        }
                        for key, query in (
                            ("query", candidate["query"]),
                            ("name", payload["name_vi"]),
                        )
                    ),
                ],
            )
        return update


# --------------------------------------------------------------------------------------------------
# Adapter cho bộ truy hồi lai trên tài liệu đã duyệt của backend.
#
# Backend quản lý pgvector + tìm kiếm toàn văn PostgreSQL, kết hợp xếp hạng nghịch đảo (RRF),
# xếp hạng lại và ngưỡng liên quan. Adapter này giữ nguyên hợp đồng HTTP của nó;
# không đưa BM25 vào hay tạo chỉ mục thứ hai trong tiến trình agent.
# --------------------------------------------------------------------------------------------------

async def retrieve_knowledge(backend, token, query, *, queries=(), limit=4):
    """(documents, status). Trạng thái 'low_relevance' nghĩa là cơ sở tri thức không bao quát câu hỏi."""
    body = {"query": query, "limit": limit}
    extra = [q for q in dict.fromkeys(queries) if q and q != query][:3]
    if extra:
        body["queries"] = extra
    data = await backend.request("POST", "/api/knowledge/search", token, body=body)
    documents = {}
    for row in data["chunks"][:limit]:
        identifier = "kb:" + row["id"]
        documents[identifier] = {**row, "url": row.get("source_url") or "", "source_id": identifier}
    return documents, data.get("status", "ok")
