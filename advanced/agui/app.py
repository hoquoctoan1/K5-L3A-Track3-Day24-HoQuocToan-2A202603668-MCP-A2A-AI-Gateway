"""AG-UI: stream tiến trình multi-agent (solve_case) lên giao diện theo thời gian thực.

Chạy (cần `day24 mock-server` đang chạy):
    python -m advanced.agui.app --port 8010     rồi mở http://127.0.0.1:8010
`solve_case` không bị sửa: gateway và trace writer được bọc bằng lớp quan sát, mỗi lời gọi
MCP và mỗi trace event được đổi thành event AG-UI và đẩy qua SSE.
Trace của demo ghi vào traces/agui-trace.jsonl, không trộn với trace nộp bài.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import contextvars
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

from ag_ui.core import (
    BaseEvent,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateDeltaEvent,
    StateSnapshotEvent,
    StepFinishedEvent,
    StepStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)
from ag_ui.encoder import EventEncoder
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, StreamingResponse
from starlette.routing import Route

from student_agent.cases import CASE_ID_PATTERN, load_case_set
from student_agent.contracts import Contracts
from student_agent.fallback import emit_fallback_trace, insufficient_evidence_output
from student_agent.resilience import GatewayError, ResilientGateway
from student_agent.trace import TraceWriter
from student_agent.workflow import solve_case

# ---------------------------------------------------------------------------
# Tác dụng: Hằng số: thư mục gốc repo, file giao diện, file trace riêng của demo.
# Đầu vào: không có.
# Đầu ra: các hằng số.
# ---------------------------------------------------------------------------
REPO_ROOT = Path(__file__).resolve().parents[2]
INDEX_HTML = Path(__file__).with_name("index.html")
DEMO_TRACE = Path("traces") / "agui-trace.jsonl"

Emit = Callable[[BaseEvent], None]
SourceFactory = Callable[[], contextlib.AbstractAsyncContextManager[Any]]
Solver = Callable[[dict[str, Any], Any, Any], Awaitable[dict[str, Any]]]

# toolCallId của lời gọi MCP đang chạy, để lớp quan sát raw biết retry thuộc lời gọi nào.
_current_call: contextvars.ContextVar[str | None] = contextvars.ContextVar("agui_call", default=None)


# ---------------------------------------------------------------------------
# Tác dụng: Bọc nguồn MCP thô (EvidenceGateway) để thấy từng LẦN gửi lên
#   server. Lần nào lỗi thì đẩy STATE_DELTA add /retries/- (UI thấy retry).
# Đầu vào (khởi tạo): inner (nguồn thô có call/list_tools), emit (hàm đẩy event).
# Đầu ra: object cùng interface với nguồn thô.
# ---------------------------------------------------------------------------
class ObservingSource:
    def __init__(self, inner: Any, emit: Emit) -> None:
        self._inner = inner
        self._emit = emit
        self._attempts: dict[str, int] = {}

    # -----------------------------------------------------------------------
    # Tác dụng: Liệt kê tool của nguồn thô.
    # Đầu vào: không có. Đầu ra: list tên tool.
    # -----------------------------------------------------------------------
    async def list_tools(self) -> list[str]:
        return await self._inner.list_tools()

    # -----------------------------------------------------------------------
    # Tác dụng: Gửi một lần gọi lên server; lỗi thì ghi nhận retry rồi ném tiếp
    #   cho ResilientGateway quyết định có thử lại không.
    # Đầu vào: tool_name, case_id, **arguments. Đầu ra: dict evidence.
    # -----------------------------------------------------------------------
    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        call_id = _current_call.get() or "unknown"
        attempt = self._attempts.get(call_id, 0) + 1
        self._attempts[call_id] = attempt
        try:
            return await self._inner.call(tool_name, case_id=case_id, **arguments)
        except Exception as exc:
            self._emit(StateDeltaEvent(delta=[{"op": "add", "path": "/retries/-", "value": {
                "toolCallId": call_id, "tool": tool_name, "attempt": attempt,
                "error": str(exc)[:160]}}]))
            raise


# ---------------------------------------------------------------------------
# Tác dụng: Bọc ResilientGateway: mỗi lời gọi logic của agent thành chuỗi
#   TOOL_CALL_START → ARGS → END → RESULT. RESULT chỉ mang tóm tắt
#   {evidence_ref, domain, found}, KHÔNG gửi toàn bộ data ra frontend.
# Đầu vào (khởi tạo): inner (ResilientGateway), emit.
# Đầu ra: object cùng interface call()/try_call()/forget_case() với gateway.
# ---------------------------------------------------------------------------
class ObservingGateway:
    def __init__(self, inner: ResilientGateway, emit: Emit) -> None:
        self._inner = inner
        self._emit = emit

    @property
    def stats(self) -> Any:
        return self._inner.stats

    # -----------------------------------------------------------------------
    # Tác dụng: Gọi tool qua gateway thật, đẩy đủ 4 event tool call.
    # Đầu vào: tool_name, case_id, **args. Đầu ra: dict evidence; ném lại
    #   GatewayError sau khi đã đẩy RESULT báo lỗi.
    # -----------------------------------------------------------------------
    async def call(self, tool_name: str, *, case_id: str, **args: str) -> dict[str, Any]:
        call_id = f"call_{uuid.uuid4().hex[:12]}"
        self._emit(ToolCallStartEvent(tool_call_id=call_id, tool_call_name=tool_name))
        self._emit(ToolCallArgsEvent(tool_call_id=call_id,
                                     delta=json.dumps({"case_id": case_id, **args})))
        self._emit(ToolCallEndEvent(tool_call_id=call_id))
        token = _current_call.set(call_id)
        try:
            evidence = await self._inner.call(tool_name, case_id=case_id, **args)
        except GatewayError as exc:
            self._result(call_id, {"error": str(exc.kind), "attempts": exc.attempts})
            raise
        finally:
            _current_call.reset(token)
        data = evidence.get("data") or {}
        self._result(call_id, {"evidence_ref": evidence.get("evidence_ref"),
                               "domain": evidence.get("domain"),
                               "found": data.get("found", True) if isinstance(data, dict) else True})
        return evidence

    # -----------------------------------------------------------------------
    # Tác dụng: Như call() nhưng không ném lỗi (giống ResilientGateway.try_call).
    # Đầu vào: như call(). Đầu ra: ToolOutcome của gateway thật.
    # -----------------------------------------------------------------------
    async def try_call(self, tool_name: str, *, case_id: str, **args: str) -> Any:
        from student_agent.resilience import ToolOutcome, idempotency_key

        key = idempotency_key(case_id, tool_name, args)
        try:
            evidence = await self.call(tool_name, case_id=case_id, **args)
        except GatewayError as exc:
            return ToolOutcome(False, None, exc.kind, str(exc), key)
        return ToolOutcome(True, evidence, None, None, key)

    # -----------------------------------------------------------------------
    # Tác dụng: Xoá cache của case đã xong (chuyển cho gateway thật).
    # Đầu vào: case_id. Đầu ra: không có.
    # -----------------------------------------------------------------------
    def forget_case(self, case_id: str) -> None:
        self._inner.forget_case(case_id)

    # -----------------------------------------------------------------------
    # Tác dụng: Đẩy TOOL_CALL_RESULT với nội dung tóm tắt.
    # Đầu vào: call_id, summary (dict). Đầu ra: không có.
    # -----------------------------------------------------------------------
    def _result(self, call_id: str, summary: dict[str, Any]) -> None:
        self._emit(ToolCallResultEvent(message_id=f"msg_{call_id}", tool_call_id=call_id,
                                       content=json.dumps(summary), role="tool"))


# ---------------------------------------------------------------------------
# Tác dụng: Bọc TraceWriter: vẫn ghi trace (file riêng của demo), rồi đổi
#   mỗi event thành STATE_DELTA add /timeline/-; task_assigned mở
#   STEP_STARTED, handoff / verification_completed đóng STEP_FINISHED.
# Đầu vào (khởi tạo): inner (TraceWriter), emit.
# Đầu ra: object có emit(**kwargs) như TraceWriter.
# ---------------------------------------------------------------------------
class ObservingTrace:
    def __init__(self, inner: TraceWriter, emit: Emit) -> None:
        self._inner = inner
        self._emit = emit
        self._open: dict[str, str] = {}  # agent -> stepName đang mở

    # -----------------------------------------------------------------------
    # Tác dụng: Ghi trace event và đẩy event AG-UI tương ứng.
    # Đầu vào: **kwargs của TraceWriter.emit. Đầu ra: dict trace event.
    # -----------------------------------------------------------------------
    def emit(self, **kwargs: Any) -> dict[str, Any]:
        event = self._inner.emit(**kwargs)
        kind, actor = event["event_type"], event["actor"]
        if kind == "task_assigned" and event.get("target"):
            self._finish(event["target"])
            step = f"{event['target']}:{event.get('decision_code') or 'TASK'}"
            self._open[event["target"]] = step
            self._emit(StepStartedEvent(step_name=step))
        self._emit(StateDeltaEvent(delta=[{"op": "add", "path": "/timeline/-", "value": {
            "at": event["occurred_at"], "actor": actor, "event_type": kind,
            "target": event.get("target"),
            "code": event.get("decision_code") or event.get("tool_name"),
            "refs": len(event.get("evidence_refs") or [])}}]))
        if kind in ("handoff", "verification_completed"):
            self._finish(actor)
        return event

    # -----------------------------------------------------------------------
    # Tác dụng: Đóng step đang mở của một agent (nếu có).
    # Đầu vào: agent. Đầu ra: không có.
    # -----------------------------------------------------------------------
    def _finish(self, agent: str) -> None:
        step = self._open.pop(agent, None)
        if step:
            self._emit(StepFinishedEvent(step_name=step))

    # -----------------------------------------------------------------------
    # Tác dụng: Đóng mọi step còn mở (bảo đảm START/FINISHED luôn khớp).
    # Đầu vào: không có. Đầu ra: không có.
    # -----------------------------------------------------------------------
    def close_all(self) -> None:
        for agent in list(self._open):
            self._finish(agent)


# ---------------------------------------------------------------------------
# Tác dụng: Tạo chuỗi event của một tin nhắn assistant (START → CONTENT → END,
#   cùng messageId).
# Đầu vào: text. Đầu ra: list event.
# ---------------------------------------------------------------------------
def text_message(text: str) -> list[BaseEvent]:
    message_id = f"msg_{uuid.uuid4().hex[:12]}"
    return [TextMessageStartEvent(message_id=message_id, role="assistant"),
            TextMessageContentEvent(message_id=message_id, delta=text),
            TextMessageEndEvent(message_id=message_id)]


# ---------------------------------------------------------------------------
# Tác dụng: Tóm tắt output thành một câu cho khung chat.
# Đầu vào: output (dict l3a-output-v2). Đầu ra: chuỗi.
# ---------------------------------------------------------------------------
def summarize(output: dict[str, Any]) -> str:
    a = output["assessment"]
    refund = output["financial_resolution"]["recommended_refund_brl"]
    return (f"{output['case_id']}: {a['primary_issue']} ({a['case_status']}, confidence "
            f"{a['confidence']}). Đề xuất hoàn {refund} BRL; "
            f"{len(output['evidence_refs'])} evidence ref.")


# ---------------------------------------------------------------------------
# Tác dụng: Trả lời câu hỏi tiếp theo CHỈ từ output đã có (luật từ khoá,
#   không LLM): tiền hoàn, bên chịu trách nhiệm, bằng chứng, lý do.
# Đầu vào: question (câu hỏi), output (dict hoặc None nếu chưa điều tra).
# Đầu ra: chuỗi trả lời.
# ---------------------------------------------------------------------------
def answer(question: str, output: dict[str, Any] | None) -> str:
    if output is None:
        return "Chưa có kết quả điều tra trong thread này: hãy chọn case và bấm Điều tra trước."
    q = question.lower()
    money = output["financial_resolution"]
    if any(k in q for k in ("hoàn", "bao nhiêu", "refund", "tiền", "how much")):
        lines = "; ".join(f"{l['reason_code']} {l['amount_brl']} BRL ({l['entity_id']})"
                          for l in money["refund_lines"]) or "không có dòng hoàn"
        return f"Đề xuất hoàn {money['recommended_refund_brl']} BRL: {lines}."
    if any(k in q for k in ("ai ", "trách nhiệm", "responsible", "lỗi của", "who")):
        parties = output["root_cause_analysis"]["responsible_parties"]
        text = ", ".join(f"{p['party_type']} {p['party_id'] or ''}".strip() for p in parties)
        return f"Bên chịu trách nhiệm: {text or 'không có (không ai có lỗi)'}."
    if any(k in q for k in ("bằng chứng", "evidence", "ref", "nguồn")):
        refs = output["evidence_refs"]
        conflicts = output["data_conflicts"]
        extra = (f" Xung đột nguồn: {conflicts[0]['field']}, chọn {conflicts[0]['selected_source']}."
                 if conflicts else "")
        return f"{len(refs)} evidence ref: {', '.join(refs)}.{extra}"
    if any(k in q for k in ("vì sao", "tại sao", "why", "nguyên nhân", "vấn đề", "issue")):
        causes = ", ".join(c["cause_code"] for c in output["root_cause_analysis"]["ranked_causes"])
        return (f"Vấn đề: {output['assessment']['primary_issue']}; nguyên nhân: {causes}; "
                f"hành động: {', '.join(output['resolution_actions'])}.")
    return summarize(output)


# ---------------------------------------------------------------------------
# Tác dụng: Lấy câu hỏi cuối cùng của người dùng trong RunAgentInput.
# Đầu vào: run_input. Đầu ra: chuỗi (rỗng nếu không có).
# ---------------------------------------------------------------------------
def last_user_text(run_input: RunAgentInput) -> str:
    for message in reversed(run_input.messages):
        if getattr(message, "role", None) == "user":
            content = message.content
            return content if isinstance(content, str) else ""
    return ""


# ---------------------------------------------------------------------------
# Tác dụng: Bộ máy AG-UI: giữ output theo threadId, chạy điều tra hoặc trả
#   lời chat, sinh chuỗi event đúng thứ tự.
# Đầu vào (khởi tạo):
#   - root: thư mục gốc repo (inputs/, contracts/).
#   - source_factory: hàm tạo async context trả nguồn MCP thô.
#   - solver: hàm solve_case (mặc định của workflow.py).
#   - trace_path: file trace riêng của demo.
#   - sleep: hàm sleep cho backoff (test truyền hàm không chờ).
# Đầu ra: object AgentRunner.
# ---------------------------------------------------------------------------
class AgentRunner:
    def __init__(self, root: Path, source_factory: SourceFactory, solver: Solver = solve_case,
                 trace_path: Path | None = None,
                 sleep: Callable[[float], Awaitable[None]] | None = None) -> None:
        self.root = root
        self.source_factory = source_factory
        self.solver = solver
        self.trace_path = trace_path or root / DEMO_TRACE
        self.sleep = sleep or asyncio.sleep
        self.contracts = Contracts(root / "contracts" / "schemas")
        self.threads: dict[str, dict[str, Any]] = {}

    # -----------------------------------------------------------------------
    # Tác dụng: Đọc input của một case (đã kiểm case_id).
    # Đầu vào: case_id. Đầu ra: dict case; raise ValueError nếu không hợp lệ.
    # -----------------------------------------------------------------------
    def load_case(self, case_id: str) -> dict[str, Any]:
        if not CASE_ID_PATTERN.fullmatch(case_id or ""):
            raise ValueError(f"invalid case_id {case_id!r}")
        path = self.root / "inputs" / f"{case_id}.json"
        if not path.is_file():
            raise ValueError(f"unknown case {case_id}")
        return json.loads(path.read_text(encoding="utf-8"))

    # -----------------------------------------------------------------------
    # Tác dụng: Sinh chuỗi event AG-UI cho một lần chạy. Có case_id (trong
    #   state hoặc forwardedProps) và mode khác "chat" → điều tra; còn lại → chat.
    # Đầu vào: run_input (RunAgentInput). Đầu ra: async iterator event.
    # -----------------------------------------------------------------------
    async def run(self, run_input: RunAgentInput) -> AsyncIterator[BaseEvent]:
        props = run_input.forwarded_props or {}
        state = run_input.state or {}
        case_id = props.get("case_id") or state.get("case_id")
        yield RunStartedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)
        if case_id and props.get("mode") != "chat":
            async for event in self._investigate(run_input, case_id):
                yield event
            return
        output = self.threads.get(run_input.thread_id)
        for event in text_message(answer(last_user_text(run_input), output)):
            yield event
        yield RunFinishedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)

    # -----------------------------------------------------------------------
    # Tác dụng: Chạy solve_case trong một asyncio.Task, đọc queue event và
    #   phát ra theo thời gian thực; kết thúc bằng RUN_FINISHED hoặc RUN_ERROR.
    #   GatewayError → output fallback insufficient_evidence (như CLI).
    #   Lỗi khác (kể cả NotImplementedError) → RUN_ERROR, không treo stream.
    # Đầu vào: run_input, case_id. Đầu ra: async iterator event.
    # -----------------------------------------------------------------------
    async def _investigate(self, run_input: RunAgentInput, case_id: str
                           ) -> AsyncIterator[BaseEvent]:
        queue: asyncio.Queue[BaseEvent | None] = asyncio.Queue()
        emit = queue.put_nowait
        yield StateSnapshotEvent(snapshot={"status": "running", "case_id": case_id,
                                           "timeline": [], "retries": [], "output": None})

        async def work() -> dict[str, Any]:
            case = self.load_case(case_id)
            trace = ObservingTrace(TraceWriter(self.trace_path, self.contracts), emit)
            async with self.source_factory() as raw:
                gateway = ObservingGateway(
                    ResilientGateway(ObservingSource(raw, emit), sleep=self.sleep), emit)
                trace.emit(case_id=case_id, event_type="case_received", actor="coordinator")
                try:
                    try:
                        output = await self.solver(case, gateway, trace)
                    except GatewayError as exc:
                        output = insufficient_evidence_output(case_id,
                                                              reason=f"TOOL_{exc.kind}")
                        emit_fallback_trace(trace, case_id, f"TOOL_{exc.kind}")
                    self.contracts.validate_output(output, f"outputs/{case_id}.json")
                    trace.emit(case_id=case_id, event_type="case_finalized", actor="coordinator")
                    return output
                finally:
                    gateway.forget_case(case_id)
                    trace.close_all()  # STEP_STARTED/FINISHED luôn khớp, kể cả khi lỗi

        task = asyncio.create_task(work())
        task.add_done_callback(lambda _: queue.put_nowait(None))
        try:
            while (event := await queue.get()) is not None:
                yield event
            while not queue.empty():  # event còn sót sau sentinel
                event = queue.get_nowait()
                if event is not None:
                    yield event
            output = task.result()
        except asyncio.CancelledError:
            task.cancel()
            raise
        except Exception as exc:  # solve_case lỗi: kết thúc bằng RUN_ERROR, không gửi gì thêm
            yield RunErrorEvent(message=f"{type(exc).__name__}: {exc}"[:300], code="SOLVER_ERROR")
            return
        finally:
            if not task.done():
                task.cancel()
        self.threads[run_input.thread_id] = output
        yield StateDeltaEvent(delta=[{"op": "replace", "path": "/output", "value": output},
                                     {"op": "replace", "path": "/status", "value": "done"}])
        for event in text_message(summarize(output)):
            yield event
        yield RunFinishedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id,
                               result={"case_id": case_id})


# ---------------------------------------------------------------------------
# Tác dụng: Nguồn MCP thật: kết nối Evidence Gateway theo .env.
# Đầu vào: root. Đầu ra: hàm tạo async context trả EvidenceGateway.
# ---------------------------------------------------------------------------
def mcp_source_factory(root: Path) -> SourceFactory:
    from student_agent.config import Settings
    from student_agent.mcp_gateway import connect_gateway

    settings = Settings.load(root)
    contracts = Contracts(root / "contracts" / "schemas")
    return lambda: connect_gateway(settings.mcp_endpoint, settings.team_api_key, contracts)


# ---------------------------------------------------------------------------
# Tác dụng: Tạo web app: trang giao diện, danh sách case, endpoint AG-UI (SSE).
# Đầu vào: runner (AgentRunner). Đầu ra: Starlette app.
# ---------------------------------------------------------------------------
def build_app(runner: AgentRunner) -> Starlette:
    encoder = EventEncoder()

    # -----------------------------------------------------------------------
    # Tác dụng: Trả trang giao diện.
    # Đầu vào: request. Đầu ra: HTMLResponse.
    # -----------------------------------------------------------------------
    async def index(request: Request) -> HTMLResponse:
        return HTMLResponse(INDEX_HTML.read_text(encoding="utf-8"))

    # -----------------------------------------------------------------------
    # Tác dụng: Danh sách case_id cho ô chọn case.
    # Đầu vào: request. Đầu ra: JSON {cases: [...]}.
    # -----------------------------------------------------------------------
    async def cases(request: Request) -> JSONResponse:
        return JSONResponse({"cases": list(load_case_set(runner.root).case_ids)})

    # -----------------------------------------------------------------------
    # Tác dụng: Endpoint AG-UI: nhận RunAgentInput, trả SSE.
    # Đầu vào: request (JSON RunAgentInput). Đầu ra: StreamingResponse SSE.
    # -----------------------------------------------------------------------
    async def agent(request: Request) -> StreamingResponse:
        run_input = RunAgentInput.model_validate(await request.json())

        async def stream() -> AsyncIterator[str]:
            async for event in runner.run(run_input):
                yield encoder.encode(event)

        return StreamingResponse(stream(), media_type=encoder.get_content_type())

    return Starlette(routes=[Route("/", index), Route("/api/cases", cases),
                             Route("/agent", agent, methods=["POST"])])


# ---------------------------------------------------------------------------
# Tác dụng: Chạy app AG-UI bằng uvicorn, nối tới Evidence Gateway thật.
# Đầu vào: --root, --host, --port. Đầu ra: không trả về.
# ---------------------------------------------------------------------------
def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="AG-UI investigation app")
    parser.add_argument("--root", default=str(REPO_ROOT))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8010)
    args = parser.parse_args()
    root = Path(args.root).resolve()
    runner = AgentRunner(root, mcp_source_factory(root))
    print(f"AG-UI app: http://{args.host}:{args.port}")
    uvicorn.run(build_app(runner), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
