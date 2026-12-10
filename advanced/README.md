# Bài nâng cao Day 24 · Hồ Quốc Toản · 2A202603668

Hai bài bonus, cả hai **không sửa** `solve_case` và không đụng tới `outputs/`, `traces/trace.jsonl`
hay `mock-data/audit.jsonl` của bài nộp chính.

```text
advanced/
├── case_review/          Bonus 1 · MCP Apps
│   ├── server.py         MCP server `case-review` (review_case, flag_case, list_cases, list_flagged)
│   ├── review.html       UI ui://case-review/review.html (HTML thuần, JSON-RPC qua postMessage)
│   ├── demo_host.py      host MCP Apps tối giản (MCP client in-process) để demo
│   └── host.html         phía trình duyệt của host: list_cases → review_case → iframe sandbox
├── agui/                 Bonus 2 · AG-UI
│   ├── app.py            backend AG-UI: ObservingGateway / ObservingSource / ObservingTrace + SSE
│   └── index.html        frontend 2 khung (timeline điều tra + chat), tự parse SSE và JSON Patch
├── tests/                test của cả hai bài (pytest, client in-process, nguồn MCP giả)
├── demo/cdp_demo.py      quay demo bằng Edge/Chrome headless qua DevTools Protocol
└── screenshots/          ảnh demo
```

## Cài đặt và test

```powershell
python -m pip install -e ".[dev,advanced]"
python -m pytest -q advanced/tests          # 13 test, không cần mock server
```

## Bonus 1 · MCP Apps: màn hình duyệt case

```powershell
python -m advanced.case_review.server --port 8002       # server MCP (Streamable HTTP) cho host bất kỳ
python -m advanced.case_review.demo_host --port 8003    # hoặc host demo kèm sẵn: http://127.0.0.1:8003
```

- `review_case(case_id)` có `_meta.ui.resourceUri = ui://case-review/review.html`; trả
  `structuredContent` gồm `assessment`, `recommended_refund_brl`, `refund_lines`,
  `responsible_parties`, `data_conflicts`, `timeline` (actor, event_type, decision_code, thời gian),
  `evidence` (mỗi ref ghi agent đã `tool_result_consumed` nó hoặc "không liên kết"),
  `unlinked_refs`, `flags`; kèm `content` text cho host không hỗ trợ Apps.
- `flag_case(case_id, reason_code)` có `_meta.ui.visibility = ["app"]`, ghi `review/flags.jsonl`,
  idempotent theo `(case_id, reason_code)`. Demo host chặn model gọi tool chỉ-app (403).
- `list_cases()`, `list_flagged()` cho model.
- `case_id` kiểm bằng `CASE_ID_PATTERN` trước khi đọc file (`../secrets` bị từ chối);
  `reason_code` theo `^[A-Z][A-Z0-9_]{2,79}$`. Server chỉ đọc `outputs/` và `traces/`.
- UI: bắt tay `ui/initialize` → `ui/notifications/initialized`, nhận `tool-input` / `tool-result`,
  gọi `tools/call` cho `flag_case`, gửi `ui/notifications/size-changed`; chỉ nhận message có
  `event.source === window.parent`; render bằng `textContent`; không tải gì từ CDN.

Demo (`advanced/screenshots/`): duyệt `L3A_MOCK_007` (insufficient_evidence), `L3A_MOCK_021` và
`L3A_MOCK_022` (data_conflicts), đánh dấu `L3A_MOCK_022` với `REFUND_AMOUNT_DOUBT` bằng nút trong UI.

Ghi chú: host demo là host tự viết (không phải `ext-apps/examples/basic-host`), cài cùng giao thức
JSON-RPC qua `postMessage` và iframe `sandbox="allow-scripts"`.

## Bonus 2 · AG-UI: tiến trình agent theo thời gian thực

```powershell
day24 mock-server --fault-rate 0.05 --audit mock-data/demo-audit.jsonl   # terminal 1
python -m advanced.agui.app --port 8010                                  # terminal 2
# mở http://127.0.0.1:8010 (hoặc ?case=L3A_MOCK_022&ask=Hoàn bao nhiêu?|Ai chịu trách nhiệm?)
```

- `ObservingGateway` bọc `ResilientGateway`: mỗi lời gọi MCP → `TOOL_CALL_START` → `ARGS` → `END`
  → `RESULT`; RESULT chỉ có `{evidence_ref, domain, found}`.
- `ObservingSource` bọc nguồn MCP thô bên dưới `ResilientGateway`: lần gửi nào lỗi (vd 503) →
  `STATE_DELTA add /retries/-`, nên UI thấy retry.
- `ObservingTrace` bọc `TraceWriter` (ghi `traces/agui-trace.jsonl`, tách khỏi trace nộp bài):
  mỗi trace event → `STATE_DELTA add /timeline/-`; `task_assigned` → `STEP_STARTED`;
  `handoff` / `verification_completed` → `STEP_FINISHED`.
- Output cuối → `STATE_DELTA replace /output` và `/status = done`, rồi tin nhắn tóm tắt.
- Chat trả lời **chỉ từ output đã có** của cùng `threadId` (luật từ khoá: tiền hoàn, bên chịu
  trách nhiệm, bằng chứng, lý do), không dùng LLM.
- `GatewayError` → output fallback `insufficient_evidence` như CLI; lỗi khác (kể cả
  `NotImplementedError`) → `RUN_ERROR`, không gửi gì sau đó. Step còn mở luôn được đóng.
- Client đóng tab: generator SSE bị huỷ → task `solve_case` bị `cancel()`.

## Test (advanced/tests)

| Test | Tiêu chí |
|---|---|
| `test_tools_declare_ui_meta` | `review_case` có `resourceUri`, `flag_case` có `visibility=["app"]` |
| `test_ui_resource_mime` | resource trả HTML, MIME `text/html;profile=mcp-app` |
| `test_review_detects_unlinked_ref` | phát hiện ref không có `tool_result_consumed` |
| `test_rejects_path_traversal` | `../secrets` và các biến thể bị từ chối |
| `test_flag_case_idempotent` | đánh dấu 2 lần → 1 dòng, không sửa `outputs/` |
| `test_investigation_event_order` | thứ tự RUN / TEXT_MESSAGE / TOOL_CALL / STEP; retry vẫn xong |
| `test_state_patches_reach_done` | SNAPSHOT + DELTA → `status=done`, đúng `case_id`, đủ 5 event bắt buộc |
| `test_follow_up_uses_thread_output` | câu hỏi tiếp trong cùng `threadId` trả lời từ output |
| `test_solver_error_ends_with_run_error` | solver lỗi → kết thúc bằng `RUN_ERROR` |

## Câu hỏi thảo luận

**MCP Apps**

1. Tách server duyệt khỏi Evidence Gateway để giữ quyền tối thiểu: gateway là nguồn evidence có
   audit, mỗi lời gọi sinh `evidence_ref` mới; server duyệt chỉ đọc kết quả đã có và không thể tạo
   hay sửa evidence, nên UI không làm bẩn audit và không ảnh hưởng provenance.
2. Nên để người duyệt trước khi hoàn tiền khi `confidence` thấp (< 0,7), số tiền lớn (vd > 200 BRL),
   có `data_conflicts`, có ref "không liên kết", hoặc `needs_investigation`.
3. Không đi qua `postMessage`: API key / `.env`, token, prompt, chain-of-thought, dữ liệu cá nhân
   đầy đủ của khách (customer_id, địa chỉ), toàn bộ `data` của evidence.

**AG-UI**

1. `TOOL_CALL_RESULT` chỉ mang tóm tắt vì frontend không cần dữ liệu thô để hiển thị tiến trình;
   gửi toàn bộ `data` sẽ lộ dữ liệu khách hàng và làm stream nặng.
2. Gửi lại `STATE_SNAPSHOT` khi bắt đầu một lần chạy mới, khi client kết nối lại hoặc nghi lệch
   state (patch lỗi), hoặc khi delta tích luỹ quá lớn.
3. Người dùng đóng tab: huỷ task điều tra (đã làm), không ghi output nửa vời; trace đã ghi giữ lại
   để audit.
