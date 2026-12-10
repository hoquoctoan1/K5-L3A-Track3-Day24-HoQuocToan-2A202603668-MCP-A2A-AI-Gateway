"""Test MCP Apps server case-review bằng client in-process (`from mcp import Client`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from advanced.case_review.demo_host import allowed
from advanced.case_review.server import UI_URI, build_server

# Mọi test async trong file chạy bằng plugin anyio (backend asyncio, xem conftest.py).
pytestmark = pytest.mark.anyio

LINKED = "ev_MOCK_linkedlinkedlinkedlinked01"
UNLINKED = "ev_MOCK_unlinkedunlinkedunlinked02"


# ---------------------------------------------------------------------------
# Tác dụng: Tạo thư mục repo giả: 1 output (2 ref, 1 ref không có
#   tool_result_consumed) và trace tương ứng.
# Đầu vào: tmp_path (fixture pytest).
# Đầu ra: Path gốc repo giả.
# ---------------------------------------------------------------------------
@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "outputs").mkdir()
    (tmp_path / "traces").mkdir()
    output = {
        "case_id": "L3A_TEST_001",
        "assessment": {"primary_issue": "duplicate_charge", "case_status": "action_required",
                       "confidence": 0.9},
        "root_cause_analysis": {"ranked_causes": [{"cause_code": "DUPLICATE_CAPTURE", "rank": 1}],
                                "responsible_parties": [{"party_type": "payment_provider",
                                                         "party_id": None}]},
        "evidence_refs": [LINKED, UNLINKED],
        "data_conflicts": [],
        "financial_resolution": {"currency": "BRL", "recommended_refund_brl": 10.0,
                                 "refund_lines": [{"reason_code": "DUPLICATE_CAPTURE",
                                                   "amount_brl": 10.0, "entity_id": "pay_1"}]},
        "resolution_actions": ["REFUND_DUPLICATE_CAPTURE"],
    }
    (tmp_path / "outputs" / "L3A_TEST_001.json").write_text(json.dumps(output), encoding="utf-8")
    events = [
        {"case_id": "L3A_TEST_001", "event_type": "case_received", "actor": "coordinator",
         "occurred_at": "2026-12-10T00:00:00Z"},
        {"case_id": "L3A_TEST_001", "event_type": "tool_result_consumed", "actor": "payment-agent",
         "tool_name": "get_payments", "evidence_refs": [LINKED],
         "occurred_at": "2026-12-10T00:00:01Z"},
        {"case_id": "OTHER_CASE", "event_type": "tool_result_consumed", "actor": "order-agent",
         "evidence_refs": [UNLINKED], "occurred_at": "2026-12-10T00:00:02Z"},
    ]
    (tmp_path / "traces" / "trace.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    return tmp_path


# ---------------------------------------------------------------------------
# Tác dụng: Lấy structuredContent từ CallToolResult.
# Đầu vào: result. Đầu ra: dict.
# ---------------------------------------------------------------------------
def _data(result: Any) -> dict[str, Any]:
    assert not result.is_error, result.content
    return result.structured_content


# ---------------------------------------------------------------------------
# Tác dụng: list_tools có review_case gắn UI và flag_case chỉ cho app.
# Đầu vào: root. Đầu ra: assert.
# ---------------------------------------------------------------------------
async def test_tools_declare_ui_meta(root: Path) -> None:
    async with Client(build_server(root)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert tools["review_case"].meta["ui"]["resourceUri"] == UI_URI
    assert tools["flag_case"].meta["ui"]["visibility"] == ["app"]
    assert {"list_cases", "list_flagged"} <= set(tools)
    assert allowed(tools["flag_case"].meta, "app") and not allowed(tools["flag_case"].meta, "model")


# ---------------------------------------------------------------------------
# Tác dụng: resource UI trả HTML với MIME text/html;profile=mcp-app.
# Đầu vào: root. Đầu ra: assert.
# ---------------------------------------------------------------------------
async def test_ui_resource_mime(root: Path) -> None:
    async with Client(build_server(root)) as client:
        result = await client.read_resource(UI_URI)
    content = result.contents[0]
    assert content.mime_type == "text/html;profile=mcp-app"
    assert "<html" in content.text and "ui/initialize" in content.text
    assert ".innerHTML" not in content.text and "https://" not in content.text


# ---------------------------------------------------------------------------
# Tác dụng: review_case phát hiện ref không có tool_result_consumed tương ứng
#   (ref bị dùng ở case khác cũng không tính), và có text cho host không hỗ trợ Apps.
# Đầu vào: root. Đầu ra: assert.
# ---------------------------------------------------------------------------
async def test_review_detects_unlinked_ref(root: Path) -> None:
    async with Client(build_server(root)) as client:
        result = await client.call_tool("review_case", {"case_id": "L3A_TEST_001"})
    data = _data(result)
    assert data["unlinked_refs"] == [UNLINKED]
    linkage = {e["evidence_ref"]: e["consumed_by"] for e in data["evidence"]}
    assert linkage == {LINKED: "payment-agent", UNLINKED: "không liên kết"}
    assert [t["event_type"] for t in data["timeline"]] == ["case_received", "tool_result_consumed"]
    assert data["recommended_refund_brl"] == 10.0
    assert "unlinked: 1" in result.content[0].text


# ---------------------------------------------------------------------------
# Tác dụng: case_id kiểu path traversal bị từ chối, không đọc file ngoài outputs/.
# Đầu vào: root. Đầu ra: assert.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad", ["../secrets", "..\\secrets", "L3A_TEST_001/../../x", "a"])
async def test_rejects_path_traversal(root: Path, bad: str) -> None:
    (root / "secrets.json").write_text("{}", encoding="utf-8")
    async with Client(build_server(root)) as client:
        review = await client.call_tool("review_case", {"case_id": bad})
        flag = await client.call_tool("flag_case", {"case_id": bad, "reason_code": "NEEDS_REVIEW"})
    assert review.is_error and flag.is_error


# ---------------------------------------------------------------------------
# Tác dụng: flag_case idempotent (2 lần cùng cặp → 1 dòng), kiểm reason_code,
#   không sửa outputs/, list_flagged thấy cờ.
# Đầu vào: root. Đầu ra: assert.
# ---------------------------------------------------------------------------
async def test_flag_case_idempotent(root: Path) -> None:
    before = (root / "outputs" / "L3A_TEST_001.json").read_text(encoding="utf-8")
    args = {"case_id": "L3A_TEST_001", "reason_code": "REFUND_AMOUNT_DOUBT"}
    async with Client(build_server(root)) as client:
        first = _data(await client.call_tool("flag_case", args))
        second = _data(await client.call_tool("flag_case", args))
        bad = await client.call_tool("flag_case", {"case_id": "L3A_TEST_001",
                                                   "reason_code": "bad code"})
        flagged = _data(await client.call_tool("list_flagged", {}))
        review = _data(await client.call_tool("review_case", {"case_id": "L3A_TEST_001"}))
    assert first["created"] is True and second["created"] is False
    assert bad.is_error
    lines = (root / "review" / "flags.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert [f["reason_code"] for f in flagged["flags"]] == ["REFUND_AMOUNT_DOUBT"]
    assert review["flags"] == ["REFUND_AMOUNT_DOUBT"]
    assert (root / "outputs" / "L3A_TEST_001.json").read_text(encoding="utf-8") == before


# ---------------------------------------------------------------------------
# Tác dụng: list_cases tóm tắt case có output và đánh dấu case đã flag.
# Đầu vào: root. Đầu ra: assert.
# ---------------------------------------------------------------------------
async def test_list_cases(root: Path) -> None:
    async with Client(build_server(root)) as client:
        await client.call_tool("flag_case", {"case_id": "L3A_TEST_001",
                                             "reason_code": "NEEDS_HUMAN_REVIEW"})
        cases = _data(await client.call_tool("list_cases", {}))["cases"]
    assert cases == [{"case_id": "L3A_TEST_001", "primary_issue": "duplicate_charge",
                      "case_status": "action_required", "confidence": 0.9, "refund_brl": 10.0,
                      "flagged": True}]
