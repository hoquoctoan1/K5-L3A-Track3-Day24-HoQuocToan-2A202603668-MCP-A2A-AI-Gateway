# Architecture Record · Day 24 · Track 3

Hồ Quốc Toản · 2A202603668. Toàn bộ workflow nằm trong `src/student_agent/workflow.py`
(hàm `solve_case`). Tài liệu này mô tả các quyết định thiết kế kiểm chứng được qua code và trace.

## 1. System overview

```text
inputs/<case_id>.json
        │  (CLI: day24 run → case_received)
        ▼
  Coordinator ── task_assigned ──▶ Order agent ──▶ get_order, get_order_items
        │       ◀── handoff ──────┘ (ORDER_FOUND / ORDER_NOT_FOUND)
        │
        │  chọn 1 agent chuyên trách theo lời khách + trạng thái đơn
        ├── task_assigned ──▶ Refund agent   ──▶ get_refunds      (hỏi về tiền hoàn)
        ├── task_assigned ──▶ Shipment agent ──▶ get_shipment     (giao trễ / chưa nhận)
        └── task_assigned ──▶ Payment agent  ──▶ get_payments     (thanh toán, đơn huỷ/hết hàng,
        │       ◀── handoff (finding)                             hoặc Refund agent không thấy lệnh hoàn)
        │
        ├── task_assigned ──▶ Policy agent ──▶ get_policy(data_sources)   (chỉ khi có xung đột nguồn)
        ├── task_assigned ──▶ Policy agent ──▶ get_policy(<topic>)        (xác nhận luật của kết luận)
        │       ◀── policy_decided + handoff
        ▼
  _build_output (ghép output) ── task_assigned ──▶ Verifier (không gọi tool)
        ◀── verification_completed (PASS hoặc mã lỗi → hạ cấp)
        ▼
outputs/<case_id>.json · traces/trace.jsonl  (CLI: case_finalized)

Mọi tool call đi qua ResilientGateway (idempotency, retry, timeout) → MCP Evidence Gateway
(Bearer MCP_API_KEY) → world.json + audit.jsonl phía server.
```

Mô hình hub-and-spoke: agent chuyên trách không nói chuyện trực tiếp với nhau, mọi kết quả quay về
Coordinator. Agent là các hàm async chạy tuần tự trong cùng một tiến trình.

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| Coordinator | `case` (case_id, referenced_order_ids, customer_message, received_at) | Đọc lời khách bằng regex (`_detect_intent`) để **giao việc**, không để kết luận; gọi agent theo thứ tự; ghép output. **Không gọi tool.** | `task_assigned` cho từng agent; output nháp cho Verifier |
| Order/item | `order_id` | Xác nhận đơn tồn tại, trạng thái, item, seller, tổng tiền hàng + ship, tổng phí ship, `shipping_limit_date` muộn nhất. Tool: `get_order`, `get_order_items` | `handoff` `ORDER_FOUND` / `ORDER_NOT_FOUND` / `NO_ORDER_REFERENCED` |
| Payment | `order_id`, kết quả Order agent | Phân loại theo thứ tự: đơn huỷ/hết hàng đã thu tiền → trùng `authorization_id`+số tiền → thu thừa → trả nhiều phần hợp lệ → `unsupported_claim`. Tool: `get_payments` | `handoff` mã vấn đề (vd `DUPLICATE_CHARGE`) + finding |
| Shipment | `order_id`, kết quả Order agent | Ngày giao theo shipment; trễ theo **ngày lịch**; trách nhiệm theo **thời điểm** bàn giao so với `shipping_limit_date` muộn nhất (có giờ); phát hiện xung đột ngày giao order/shipment. Tool: `get_shipment` | `handoff` `LATE_DELIVERY_SELLER` / `LATE_DELIVERY_LOGISTICS` / `DELIVERED_ON_TIME` / `NOT_DELIVERED_YET` |
| Refund | `order_id`, `received_at` | `failed` → `refund_failed` (hoàn lại toàn bộ theo `refund_id`); `pending` trong hạn `expected_by` → `refund_pending`; không có lệnh hoàn → trả `None` để Coordinator chuyển Payment agent. Tool: `get_refunds` | `handoff` `REFUND_FAILED` / `REFUND_PENDING` / `REFUND_OVERDUE` / `NO_REFUND_FOUND` |
| Policy | `topic`, `rule_key` | Lấy luật thật và xác nhận luật mà agent chuyên trách đã áp dụng có trong policy. Tool: chỉ `get_policy` | `policy_decided` (mã luật) + `handoff` `POLICY_CONFIRMED` / `POLICY_RULE_MISSING` |
| Verifier | Output nháp, các ref và id đã thấy trong case | Kiểm 7 invariant (mục 6). **Không gọi tool.** | `verification_completed` `PASS` hoặc mã lỗi đầu tiên; output có thể bị hạ cấp |

Quyền gọi tool được giới hạn theo miền: mỗi agent chỉ gọi tool của mình qua `CaseContext.fetch(agent, tool, ...)`,
nên `actor` của mọi `tool_result_consumed` cho biết agent nào đã dùng evidence nào.

## 3. Giao tiếp giữa các agent

- **Envelope**: mọi message là một trace event theo `day24-trace-event-v1`: `case_id` (correlation),
  `event_type`, `actor`, `target`, `decision_code`, `tool_name`, `evidence_refs`. Dữ liệu nghiệp vụ
  giữa các agent đi qua dict trong bộ nhớ: Order agent trả dict tóm tắt đơn; agent chuyên trách trả
  một **finding** (`primary_issue`, `case_status`, `confidence`, `rule`, entity, `refund_lines`,
  `cause_code`, `parties`, `actions`, `data_conflicts`).
- **Correlation**: mỗi case có một `CaseContext` riêng (case_id, gateway, trace, ref đã dùng, id đã thấy).
  Gateway lấy `case_id` làm một phần idempotency key và `forget_case` sau mỗi case, nên evidence
  không lẫn giữa các case.
- **Điều kiện handoff**: agent luôn `handoff` về Coordinator đúng một lần sau khi xong việc, kể cả
  khi không tìm thấy dữ liệu (mã `*_NOT_FOUND`). Coordinator chỉ giao việc tiếp khi đã nhận handoff.
- **Định tuyến**: `refund_status` → Refund (không có lệnh hoàn → Payment); `delivery` với đơn không huỷ
  → Shipment; còn lại → Payment. Có xung đột nguồn → Policy (`data_sources`). Kết luận có luật
  tương ứng → Policy (`POLICY_RULES`). Cuối cùng luôn qua Verifier.
- **Timeout và vòng lặp**: luồng là một DAG cố định, mỗi agent được gọi tối đa một lần cho mỗi vai trò
  (Policy tối đa 2 lần), không có vòng lặp. Timeout mỗi tool call là 60 s và retry có giới hạn do
  `ResilientGateway` xử lý; agent không tự retry.
- Trace chỉ chứa mã quyết định và ref, không chứa lời khách, prompt hay suy luận.

## 4. Evidence lifecycle

1. `CaseContext.fetch` gọi `gateway.call(tool, case_id=..., ...)`. `mcp_gateway.py` validate mỗi
   response theo `mcp-evidence-response-v1` trước khi trả về; response sai contract thành
   `GatewayError(invalid_response)`.
2. Ngay khi agent nhận evidence, `fetch` ghi `tool_result_consumed` (actor = agent, `tool_name`,
   `evidence_refs=[ref]`) và lưu `ref → domain` vào `CaseContext`.
3. Id thực thể thấy trong evidence (order, item, seller, payment_reference, shipment_id, refund_id)
   được lưu vào `seen_ids` để Verifier đối chiếu.
4. `found=false` vẫn là evidence: ref của nó được trích trong case `insufficient_evidence`.
5. Output chỉ trích các ref thuộc miền liên quan tới `primary_issue` (`RELEVANT_DOMAINS`, theo bảng
   11 loại vấn đề trong `docs/GUIDE.md` cộng `policy`); `unsupported_claim` và
   `insufficient_evidence` trích mọi ref đã dùng. Vì vậy mọi ref trong output đều có một
   `tool_result_consumed` tương ứng.
6. Evidence không tái sử dụng giữa các case: `CaseContext` tạo mới mỗi case và CLI gọi
   `gateway.forget_case(case_id)` sau mỗi case.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`) | Hết lần retry thì `GatewayError(transient)`, case ra `insufficient_evidence` (`fallback.py`) | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Not found | Không: cache âm theo idempotency key | `try_call` để agent hạ cấp kết luận, hoặc fallback của CLI | `FALLBACK_TOOL_NOT_FOUND` |
| Response sai evidence contract | Không | Fallback, không dùng dữ liệu đó | `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Failover qua provider kế tiếp, circuit breaker (`llm_gateway.py`) | Rule fallback bắt buộc (bài này không bật LLM: `LLM_PROVIDER` rỗng, chỉ dùng regex) | Không trace prompt; ghi `provider` vào attributes nếu cần |
| Source conflict (vd `order.delivered_at` ≠ `shipment.delivered_at`) | Không | Shipment agent dùng ngày của shipment và ghi `data_conflicts` (`field=delivered_at`, `sources=[order, shipment]`, `selected_source=shipment`, `resolution_code=CARRIER_TRACKING_AUTHORITATIVE`); Coordinator nhờ Policy agent xác nhận bằng `get_policy(data_sources)`. Policy không có luật `delivery_date` → hạ `needs_investigation`, confidence 0,4 | `task_assigned` `RESOLVE_DATA_CONFLICT`, `policy_decided` `DELIVERY_DATE` |
| Invalid specialist result | Không | Policy không xác nhận được luật của kết luận → `needs_investigation`, confidence 0,4. Verifier phát hiện invariant sai → hạ `needs_investigation`, confidence ≤ 0,4, xoá refund, action `ESCALATE_TO_MANUAL_REVIEW` (hạ cấp, không "sửa cho đẹp") | `handoff` `POLICY_RULE_MISSING`; `verification_completed` với mã lỗi (vd `REFUND_TOTAL_MISMATCH`) |

Kiểm thử offline: `day24 simulate` và `pytest` (xem `docs/resilience.md`).

Retry phải có giới hạn và idempotent. Không chuyển missing evidence thành dữ liệu phỏng đoán.

## 6. Verification invariants

Verifier (`verifier()` trong `workflow.py`) kiểm trước khi chốt, mọi lỗi đều dẫn tới hạ cấp:

1. **Money totals**: tổng `refund_lines[].amount_brl` bằng `recommended_refund_brl` (sai số 0,01).
2. **Status/refund/action**: `no_action` thì không có tiền hoàn; `action_required` thì có ít nhất một hành động.
3. **Evidence ownership**: mọi `evidence_ref` trong output là ref nhận từ gateway **trong case này**.
4. **Entity scope**: mọi item, seller, payment_reference, shipment_id trong `affected_entities` (và
   order_id khi kết luận không phải `insufficient_evidence`) đã xuất hiện trong evidence.
5. **Insufficient evidence**: `insufficient_evidence` phải có confidence ≤ 0,5 và không hoàn tiền.
6. **Confidence bounds**: confidence trong [0, 1].
7. **Schema**: `_build_output` luôn tạo đủ 9 field bắt buộc; CLI validate lại output theo
   `l3a-output-v2` trước khi ghi file.

Responsibility consistency do agent chuyên trách bảo đảm: seller chịu trách nhiệm chỉ khi id seller
nằm trong `seller_ids` của đơn; hãng vận chuyển lấy `carrier_id` từ shipment.

## 7. Reproducibility

- Python ≥ 3.11, cài bằng `python -m pip install -e ".[dev]"`; dependency theo `pyproject.toml`.
- Không dùng LLM (`LLM_PROVIDER` rỗng), nên kết luận là tất định với cùng dữ liệu; không có random seed
  trong workflow. Retry có jitter ngẫu nhiên nhưng không ảnh hưởng kết luận.
- Concurrency: các case chạy tuần tự, trong mỗi case các tool call chạy tuần tự.
- Lệnh chạy: `day24 mock-server [--fault-rate F]` ở một terminal, `day24 run --note "<note>"`,
  `day24 validate`, `day24 package`, `day24 verify --mssv 2A202603668`.
- Dữ liệu: Olist từ Kaggle + `day26-cases-v2.zip`, ghép bằng `day24 build-world` (có kiểm mã băm).
- Không ghi API key: `MCP_API_KEY` chỉ nằm trong `.env` (không commit).
