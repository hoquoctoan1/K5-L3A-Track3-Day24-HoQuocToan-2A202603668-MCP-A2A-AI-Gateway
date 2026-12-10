"""Test AG-UI: thứ tự event, áp dụng state, chat cùng thread, solver lỗi → RUN_ERROR.

Dùng nguồn MCP giả (in-process) nên không cần mock server; solve_case là bản thật.
"""

from __future__ import annotations

import contextlib
import copy
import json
import secrets
import shutil
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from ag_ui.core import RunAgentInput, UserMessage

from advanced.agui.app import REPO_ROOT, AgentRunner

# Mọi test async trong file chạy bằng plugin anyio (backend asyncio, xem conftest.py).
pytestmark = pytest.mark.anyio

CASE_ID = "L3A_TEST_001"
ORDER_ID = "order_test_0001"


# ---------------------------------------------------------------------------
# Tác dụng: Nguồn MCP giả: trả evidence cho một đơn trả nhiều phần hợp lệ;
#   lần gọi get_payments đầu tiên lỗi 503 để kiểm retry.
# Đầu vào (khởi tạo): fail_first_payments (có tiêm lỗi hay không).
# Đầu ra: object có call()/list_tools() như EvidenceGateway.
# ---------------------------------------------------------------------------
class FakeSource:
    def __init__(self, fail_first_payments: bool = True) -> None:
        self.fail_first_payments = fail_first_payments
        self.calls: list[str] = []

    async def list_tools(self) -> list[str]:
        return ["get_order", "get_order_items", "get_payments", "get_policy"]

    # -----------------------------------------------------------------------
    # Tác dụng: Trả evidence giả theo tool.
    # Đầu vào: tool_name, case_id, **arguments. Đầu ra: dict evidence.
    # -----------------------------------------------------------------------
    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        self.calls.append(tool_name)
        if tool_name == "get_payments" and self.fail_first_payments:
            self.fail_first_payments = False
            raise RuntimeError("MCP tool get_payments failed: 503 service unavailable, try again")
        data: dict[str, Any] = {
            "get_order": {"order_id": ORDER_ID, "order_status": "delivered",
                          "order_delivered_customer_date": "2018-01-02 10:00:00"},
            "get_order_items": {"order_id": ORDER_ID, "found": True, "items": [
                {"item_id": f"{ORDER_ID}#1", "seller_id": "seller_1", "price": 80.0,
                 "freight_value": 20.0, "shipping_limit_date": "2017-12-20 10:00:00"}]},
            "get_payments": {"order_id": ORDER_ID, "found": True, "payments": [
                {"payment_reference": "pay_a", "authorization_id": "auth_a",
                 "payment_sequential": 1, "payment_value": 60.0, "status": "captured"},
                {"payment_reference": "pay_b", "authorization_id": "auth_b",
                 "payment_sequential": 2, "payment_value": 40.0, "status": "captured"}]},
            "get_policy": {"topic": arguments.get("topic"),
                           "split_payment": "Several captures are valid when their sum "
                                            "equals items price plus freight."},
        }[tool_name]
        domain = {"get_order": "order", "get_order_items": "item", "get_payments": "payment",
                  "get_policy": "policy"}[tool_name]
        return {"schema_version": "day24-mcp-evidence-v1",
                "evidence_ref": "ev_MOCK_" + secrets.token_urlsafe(24), "domain": domain,
                "result_hash": "sha256:test", "data": data}


# ---------------------------------------------------------------------------
# Tác dụng: Repo giả: contracts thật + 1 input case.
# Đầu vào: tmp_path. Đầu ra: Path gốc.
# ---------------------------------------------------------------------------
@pytest.fixture
def root(tmp_path: Path) -> Path:
    shutil.copytree(REPO_ROOT / "contracts", tmp_path / "contracts")
    (tmp_path / "inputs").mkdir()
    (tmp_path / "inputs" / f"{CASE_ID}.json").write_text(json.dumps({
        "case_id": CASE_ID, "channel": "chat", "received_at": "2018-01-05T10:00:00Z",
        "customer_id": "c1", "referenced_order_ids": [ORDER_ID],
        "customer_message": f"Why do I see more than one charge for order {ORDER_ID}?",
    }), encoding="utf-8")
    return tmp_path


# ---------------------------------------------------------------------------
# Tác dụng: Tạo AgentRunner với nguồn giả và sleep không chờ.
# Đầu vào: root, source, solver (tuỳ chọn). Đầu ra: AgentRunner.
# ---------------------------------------------------------------------------
def make_runner(root: Path, source: FakeSource, solver: Any = None) -> AgentRunner:
    @contextlib.asynccontextmanager
    async def factory() -> AsyncIterator[FakeSource]:
        yield source

    async def no_sleep(_: float) -> None:
        return None

    kwargs = {"solver": solver} if solver else {}
    return AgentRunner(root, factory, sleep=no_sleep, **kwargs)


# ---------------------------------------------------------------------------
# Tác dụng: Tạo RunAgentInput.
# Đầu vào: thread, case_id (None = chat), question. Đầu ra: RunAgentInput.
# ---------------------------------------------------------------------------
def run_input(thread: str, case_id: str | None = None, question: str = "") -> RunAgentInput:
    messages = [UserMessage(id="u1", role="user", content=question)] if question else []
    props = {"case_id": case_id, "mode": "investigate"} if case_id else {"mode": "chat"}
    return RunAgentInput(thread_id=thread, run_id=f"run_{secrets.token_hex(4)}", state={},
                         messages=messages, tools=[], context=[], forwarded_props=props)


# ---------------------------------------------------------------------------
# Tác dụng: Thu mọi event của một lần chạy dưới dạng dict JSON (camelCase).
# Đầu vào: runner, inp. Đầu ra: list dict.
# ---------------------------------------------------------------------------
async def collect(runner: AgentRunner, inp: RunAgentInput) -> list[dict[str, Any]]:
    return [e.model_dump(mode="json", by_alias=True, exclude_none=True)
            async for e in runner.run(inp)]


# ---------------------------------------------------------------------------
# Tác dụng: Kiểm toàn bộ quy tắc thứ tự event AG-UI.
# Đầu vào: events. Đầu ra: assert.
# ---------------------------------------------------------------------------
def assert_order(events: list[dict[str, Any]]) -> None:
    types = [e["type"] for e in events]
    assert types[0] == "RUN_STARTED"
    assert types[-1] in ("RUN_FINISHED", "RUN_ERROR")
    assert types.count("RUN_FINISHED") + types.count("RUN_ERROR") == 1
    messages: dict[str, list[str]] = {}
    calls: dict[str, list[str]] = {}
    open_steps: list[str] = []
    for e in events:
        t = e["type"]
        if t.startswith("TEXT_MESSAGE_"):
            messages.setdefault(e["messageId"], []).append(t)
        elif t.startswith("TOOL_CALL_"):
            calls.setdefault(e["toolCallId"], []).append(t)
        elif t == "STEP_STARTED":
            open_steps.append(e["stepName"])
        elif t == "STEP_FINISHED":
            assert e["stepName"] in open_steps
            open_steps.remove(e["stepName"])
    assert not open_steps
    for seq in messages.values():
        assert seq[0] == "TEXT_MESSAGE_START" and seq[-1] == "TEXT_MESSAGE_END"
        assert set(seq[1:-1]) == {"TEXT_MESSAGE_CONTENT"}
    for seq in calls.values():
        assert seq == ["TOOL_CALL_START", "TOOL_CALL_ARGS", "TOOL_CALL_END", "TOOL_CALL_RESULT"]


# ---------------------------------------------------------------------------
# Tác dụng: Áp JSON Patch tối giản (add có "-" và replace) như frontend làm.
# Đầu vào: state, ops. Đầu ra: state mới.
# ---------------------------------------------------------------------------
def apply_patch(state: dict[str, Any], ops: list[dict[str, Any]]) -> dict[str, Any]:
    state = copy.deepcopy(state)
    for op in ops:
        parts = op["path"].lstrip("/").split("/")
        target = state
        for part in parts[:-1]:
            target = target[part]
        key = parts[-1]
        if op["op"] == "add" and key == "-":
            target.append(op["value"])
        else:
            target[key] = op["value"]
    return state


# ---------------------------------------------------------------------------
# Tác dụng: Một lần điều tra trên mock tuân thủ thứ tự; tool call bị retry
#   vẫn hoàn tất; TOOL_CALL_RESULT chỉ mang tóm tắt.
# Đầu vào: root. Đầu ra: assert.
# ---------------------------------------------------------------------------
async def test_investigation_event_order(root: Path) -> None:
    source = FakeSource()
    events = await collect(make_runner(root, source), run_input("t1", CASE_ID))
    assert_order(events)
    assert events[-1]["type"] == "RUN_FINISHED"
    assert source.calls.count("get_payments") == 2  # 1 lỗi 503 + 1 retry
    results = [json.loads(e["content"]) for e in events if e["type"] == "TOOL_CALL_RESULT"]
    assert all(set(r) == {"evidence_ref", "domain", "found"} for r in results)
    assert (root / "traces" / "agui-trace.jsonl").is_file()


# ---------------------------------------------------------------------------
# Tác dụng: STATE_SNAPSHOT + mọi STATE_DELTA → status done, output.case_id đúng,
#   timeline có đủ 5 loại event bắt buộc, retry được ghi lại.
# Đầu vào: root. Đầu ra: assert.
# ---------------------------------------------------------------------------
async def test_state_patches_reach_done(root: Path) -> None:
    events = await collect(make_runner(root, FakeSource()), run_input("t2", CASE_ID))
    state: dict[str, Any] = {}
    for e in events:
        if e["type"] == "STATE_SNAPSHOT":
            state = copy.deepcopy(e["snapshot"])
        elif e["type"] == "STATE_DELTA":
            state = apply_patch(state, e["delta"])
    assert state["status"] == "done"
    assert state["output"]["case_id"] == CASE_ID
    assert state["output"]["assessment"]["primary_issue"] == "valid_split_payment"
    kinds = {item["event_type"] for item in state["timeline"]}
    assert {"case_received", "task_assigned", "handoff", "verification_completed",
            "case_finalized"} <= kinds
    assert [r["tool"] for r in state["retries"]] == ["get_payments"]


# ---------------------------------------------------------------------------
# Tác dụng: Câu hỏi tiếp theo trong cùng threadId được trả lời từ output vừa
#   có; thread khác thì chưa có output.
# Đầu vào: root. Đầu ra: assert.
# ---------------------------------------------------------------------------
async def test_follow_up_uses_thread_output(root: Path) -> None:
    runner = make_runner(root, FakeSource())
    await collect(runner, run_input("t3", CASE_ID))

    def text(events: list[dict[str, Any]]) -> str:
        return "".join(e["delta"] for e in events if e["type"] == "TEXT_MESSAGE_CONTENT")

    refund = await collect(runner, run_input("t3", question="Hoàn bao nhiêu?"))
    assert_order(refund)
    assert "0.0 BRL" in text(refund) or "0 BRL" in text(refund)
    why = await collect(runner, run_input("t3", question="Vì sao?"))
    assert "valid_split_payment" in text(why)
    other = await collect(runner, run_input("t-other", question="Hoàn bao nhiêu?"))
    assert "Chưa có kết quả" in text(other)


# ---------------------------------------------------------------------------
# Tác dụng: Solver ném lỗi (NotImplementedError) → stream kết thúc bằng
#   RUN_ERROR, không có event nào sau đó.
# Đầu vào: root. Đầu ra: assert.
# ---------------------------------------------------------------------------
async def test_solver_error_ends_with_run_error(root: Path) -> None:
    async def broken(case: dict[str, Any], gateway: Any, trace: Any) -> dict[str, Any]:
        trace.emit(case_id=case["case_id"], event_type="task_assigned", actor="coordinator",
                   target="order-agent", decision_code="LOOKUP_ORDER")  # step đang mở khi lỗi
        await gateway.call("get_order", case_id=case["case_id"], order_id=ORDER_ID)
        raise NotImplementedError("Implement the L3A multi-agent workflow in solve_case()")

    events = await collect(make_runner(root, FakeSource(), solver=broken),
                           run_input("t4", CASE_ID))
    assert_order(events)
    assert events[-1]["type"] == "RUN_ERROR"
    assert "NotImplementedError" in events[-1]["message"]
