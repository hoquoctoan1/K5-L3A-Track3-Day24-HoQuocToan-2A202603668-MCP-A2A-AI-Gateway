"""MCP server `case-review`: màn hình duyệt case có người kiểm tra (MCP Apps).

Chạy (HTTP, cho host MCP Apps như ext-apps/examples/basic-host):
    python -m advanced.case_review.server --port 8002
Server chỉ ĐỌC outputs/ và traces/, ghi cờ duyệt vào review/flags.jsonl.
Không gọi Evidence Gateway, không tạo hay sửa evidence_ref.
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.apps import Apps
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent

from student_agent.cases import CASE_ID_PATTERN

# ---------------------------------------------------------------------------
# Tác dụng: Hằng số của server duyệt: URI và file HTML của UI, dạng reason_code.
# Đầu vào: không có.
# Đầu ra: các hằng số.
# ---------------------------------------------------------------------------
UI_URI = "ui://case-review/review.html"
UI_HTML_PATH = Path(__file__).with_name("review.html")
REASON_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,79}$")
UNLINKED = "không liên kết"


# ---------------------------------------------------------------------------
# Tác dụng: Kiểm case_id trước khi dùng nó để đọc file (chặn path traversal).
# Đầu vào: case_id (chuỗi do client gửi).
# Đầu ra: case_id hợp lệ; raise ValueError nếu không khớp CASE_ID_PATTERN.
# ---------------------------------------------------------------------------
def _check_case_id(case_id: str) -> str:
    if not isinstance(case_id, str) or not CASE_ID_PATTERN.fullmatch(case_id):
        raise ValueError(f"invalid case_id {case_id!r}")
    return case_id


# ---------------------------------------------------------------------------
# Tác dụng: Lớp truy cập dữ liệu chỉ-đọc cho server duyệt.
# Đầu vào (khởi tạo): root (thư mục gốc repo chứa outputs/, traces/, review/).
# Đầu ra: object CaseStore với các hàm đọc output, trace, cờ và ghi cờ.
# ---------------------------------------------------------------------------
class CaseStore:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.outputs = self.root / "outputs"
        self.trace_path = self.root / "traces" / "trace.jsonl"
        self.flags_path = self.root / "review" / "flags.jsonl"

    # -----------------------------------------------------------------------
    # Tác dụng: Đọc output của một case.
    # Đầu vào: case_id đã kiểm.
    # Đầu ra: dict output; raise ValueError nếu chưa có output.
    # -----------------------------------------------------------------------
    def output(self, case_id: str) -> dict[str, Any]:
        path = self.outputs / f"{_check_case_id(case_id)}.json"
        if not path.is_file():
            raise ValueError(f"no output for {case_id}: run `day24 run` first")
        return json.loads(path.read_text(encoding="utf-8"))

    # -----------------------------------------------------------------------
    # Tác dụng: Đọc các trace event của một case, theo thứ tự ghi.
    # Đầu vào: case_id đã kiểm.
    # Đầu ra: list trace event (rỗng nếu chưa có trace).
    # -----------------------------------------------------------------------
    def trace(self, case_id: str) -> list[dict[str, Any]]:
        if not self.trace_path.is_file():
            return []
        events = []
        with self.trace_path.open(encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    event = json.loads(line)
                    if event.get("case_id") == case_id:
                        events.append(event)
        return events

    # -----------------------------------------------------------------------
    # Tác dụng: Liệt kê case_id có output, sắp xếp tăng dần.
    # Đầu vào: không có.
    # Đầu ra: list case_id hợp lệ.
    # -----------------------------------------------------------------------
    def case_ids(self) -> list[str]:
        if not self.outputs.is_dir():
            return []
        return sorted(p.stem for p in self.outputs.glob("*.json")
                      if CASE_ID_PATTERN.fullmatch(p.stem))

    # -----------------------------------------------------------------------
    # Tác dụng: Đọc mọi cờ duyệt đã ghi.
    # Đầu vào: không có.
    # Đầu ra: list {at, case_id, reason_code}.
    # -----------------------------------------------------------------------
    def flags(self) -> list[dict[str, Any]]:
        if not self.flags_path.is_file():
            return []
        with self.flags_path.open(encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    # -----------------------------------------------------------------------
    # Tác dụng: Ghi một cờ duyệt, idempotent theo (case_id, reason_code).
    # Đầu vào: case_id, reason_code (đã kiểm định dạng).
    # Đầu ra: (record, created): created=False nếu cờ đã tồn tại (không ghi thêm).
    # -----------------------------------------------------------------------
    def add_flag(self, case_id: str, reason_code: str) -> tuple[dict[str, Any], bool]:
        for record in self.flags():
            if record["case_id"] == case_id and record["reason_code"] == reason_code:
                return record, False
        record = {"at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                  "case_id": case_id, "reason_code": reason_code}
        self.flags_path.parent.mkdir(parents=True, exist_ok=True)
        with self.flags_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        return record, True


# ---------------------------------------------------------------------------
# Tác dụng: Ghép dữ liệu duyệt của một case: kết luận, tiền hoàn, bên chịu
#   trách nhiệm, xung đột nguồn, timeline trace, và liên kết từng
#   evidence_ref của output với agent đã tool_result_consumed nó.
# Đầu vào: store (CaseStore), case_id (đã kiểm).
# Đầu ra: dict structuredContent cho tool review_case.
# ---------------------------------------------------------------------------
def build_review(store: CaseStore, case_id: str) -> dict[str, Any]:
    output = store.output(case_id)
    events = store.trace(case_id)
    consumed_by: dict[str, list[str]] = {}
    for event in events:
        if event.get("event_type") == "tool_result_consumed":
            for ref in event.get("evidence_refs", []):
                consumed_by.setdefault(ref, []).append(event["actor"])
    evidence = []
    for ref in output.get("evidence_refs", []):
        agents = sorted(set(consumed_by.get(ref, [])))
        evidence.append({"evidence_ref": ref, "linked": bool(agents),
                         "consumed_by": ", ".join(agents) if agents else UNLINKED})
    money = output.get("financial_resolution", {})
    return {
        "case_id": case_id,
        "assessment": output.get("assessment", {}),
        "recommended_refund_brl": money.get("recommended_refund_brl", 0),
        "refund_lines": money.get("refund_lines", []),
        "responsible_parties": output.get("root_cause_analysis", {}).get("responsible_parties", []),
        "data_conflicts": output.get("data_conflicts", []),
        "resolution_actions": output.get("resolution_actions", []),
        "timeline": [{"at": e.get("occurred_at"), "actor": e.get("actor"),
                      "event_type": e.get("event_type"), "target": e.get("target"),
                      "decision_code": e.get("decision_code") or e.get("tool_name")}
                     for e in events],
        "evidence": evidence,
        "unlinked_refs": [item["evidence_ref"] for item in evidence if not item["linked"]],
        "flags": [f["reason_code"] for f in store.flags() if f["case_id"] == case_id],
    }


# ---------------------------------------------------------------------------
# Tác dụng: Tóm tắt dữ liệu duyệt thành text cho host không hỗ trợ MCP Apps.
# Đầu vào: review (kết quả build_review).
# Đầu ra: chuỗi text nhiều dòng.
# ---------------------------------------------------------------------------
def review_text(review: dict[str, Any]) -> str:
    a = review["assessment"]
    lines = [
        f"{review['case_id']}: {a.get('primary_issue')} / {a.get('case_status')} "
        f"(confidence {a.get('confidence')})",
        f"Refund: {review['recommended_refund_brl']} BRL in {len(review['refund_lines'])} line(s)",
        "Responsible: " + (", ".join(f"{p['party_type']}:{p['party_id']}"
                                     for p in review["responsible_parties"]) or "none"),
        f"Data conflicts: {len(review['data_conflicts'])}; trace events: {len(review['timeline'])}",
        f"Evidence refs: {len(review['evidence'])}, unlinked: {len(review['unlinked_refs'])}",
    ]
    if review["flags"]:
        lines.append("Flags: " + ", ".join(review["flags"]))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Tác dụng: Tạo MCP server case-review với extension MCP Apps.
#   - review_case(case_id): tool có UI (_meta.ui.resourceUri).
#   - flag_case(case_id, reason_code): chỉ UI gọi (visibility=["app"]).
#   - list_cases(), list_flagged(): cho model.
#   - resource ui://case-review/review.html (text/html;profile=mcp-app).
# Đầu vào: root (thư mục gốc repo).
# Đầu ra: MCPServer đã đăng ký tool và resource.
# ---------------------------------------------------------------------------
def build_server(root: Path) -> MCPServer:
    store = CaseStore(root)
    apps = Apps()

    # -----------------------------------------------------------------------
    # Tác dụng: Tool review_case: trả dữ liệu duyệt (structuredContent) + text.
    # Đầu vào: case_id.
    # Đầu ra: CallToolResult; raise ValueError nếu case_id sai hoặc chưa có output.
    # -----------------------------------------------------------------------
    @apps.tool(resource_uri=UI_URI, name="review_case",
               description="Review one case: assessment, refund, responsible parties, data "
                           "conflicts, trace timeline and evidence-to-agent linkage.")
    def review_case(case_id: str) -> CallToolResult:
        review = build_review(store, _check_case_id(case_id))
        return CallToolResult(content=[TextContent(type="text", text=review_text(review))],
                              structured_content=review)

    # -----------------------------------------------------------------------
    # Tác dụng: Tool flag_case (chỉ UI): đánh dấu case cần xem lại, idempotent.
    #   Ghi review/flags.jsonl, KHÔNG sửa outputs/.
    # Đầu vào: case_id, reason_code (^[A-Z][A-Z0-9_]{2,79}$).
    # Đầu ra: CallToolResult {case_id, reason_code, created}; raise ValueError
    #   nếu tham số sai hoặc case chưa có output.
    # -----------------------------------------------------------------------
    @apps.tool(resource_uri=UI_URI, visibility=["app"], name="flag_case",
               description="Flag a case for human follow-up (UI only). Idempotent.")
    def flag_case(case_id: str, reason_code: str) -> CallToolResult:
        _check_case_id(case_id)
        if not isinstance(reason_code, str) or not REASON_CODE_PATTERN.fullmatch(reason_code):
            raise ValueError(f"invalid reason_code {reason_code!r}")
        store.output(case_id)  # case phải tồn tại
        record, created = store.add_flag(case_id, reason_code)
        data = {"case_id": case_id, "reason_code": reason_code, "created": created,
                "at": record["at"]}
        text = f"{'Flagged' if created else 'Already flagged'} {case_id}: {reason_code}"
        return CallToolResult(content=[TextContent(type="text", text=text)],
                              structured_content=data)

    apps.add_html_resource(UI_URI, UI_HTML_PATH.read_text(encoding="utf-8"),
                           title="Case review", description="Human review of one case")
    server = MCPServer("case-review", extensions=[apps],
                       instructions="Read-only review of agent outputs and traces. "
                                    "Use list_cases, then review_case to open the UI.")

    # -----------------------------------------------------------------------
    # Tác dụng: Tool list_cases: tóm tắt mọi case có output.
    # Đầu vào: không có.
    # Đầu ra: dict {cases: [{case_id, primary_issue, case_status, confidence,
    #   refund_brl, flagged}]}.
    # -----------------------------------------------------------------------
    @server.tool(name="list_cases", description="List cases with their assessment summary.")
    def list_cases() -> dict[str, Any]:
        flagged = {f["case_id"] for f in store.flags()}
        cases = []
        for case_id in store.case_ids():
            output = store.output(case_id)
            a = output.get("assessment", {})
            cases.append({"case_id": case_id, "primary_issue": a.get("primary_issue"),
                          "case_status": a.get("case_status"), "confidence": a.get("confidence"),
                          "refund_brl": output.get("financial_resolution", {})
                          .get("recommended_refund_brl", 0),
                          "flagged": case_id in flagged})
        return {"cases": cases}

    # -----------------------------------------------------------------------
    # Tác dụng: Tool list_flagged: mọi cờ duyệt đã ghi.
    # Đầu vào: không có.
    # Đầu ra: dict {flags: [{at, case_id, reason_code}]}.
    # -----------------------------------------------------------------------
    @server.tool(name="list_flagged", description="List cases flagged by a human reviewer.")
    def list_flagged() -> dict[str, Any]:
        return {"flags": store.flags()}

    return server


# ---------------------------------------------------------------------------
# Tác dụng: Chạy server qua Streamable HTTP để host MCP Apps kết nối.
# Đầu vào: tham số dòng lệnh --root, --host, --port.
# Đầu ra: không trả về; chạy uvicorn tới khi bị dừng.
# ---------------------------------------------------------------------------
def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="case-review MCP Apps server")
    parser.add_argument("--root", default=".")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8002)
    args = parser.parse_args()
    app = build_server(Path(args.root)).streamable_http_app()
    print(f"case-review MCP server: http://{args.host}:{args.port}/mcp")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
