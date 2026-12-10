# Báo cáo Day 24 · Track 3 · Hồ Quốc Toản · 2A202603668

Fork: https://github.com/hoquoctoan1/K5-L3-Track3-Day24-HoQuocToan-2A202603668-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `3d1f72c` ("Du doan thi nghiem")

Cơ sở tính: lần chạy `dev` gần nhất (workflow đủ agent) có `requests = 379` lời gọi logic cho
100 case (≈ 3,8 lời gọi/case), `cache_hits = 0`. `RetryPolicy` mặc định: `max_attempts = 3`
(1 lần gọi + tối đa 2 lần retry), backoff 0,5 s → 1 s. Giả sử mỗi lần gọi server lỗi độc lập
với xác suất p = `fault`:

- retry kỳ vọng ≈ `requests × (p + p²)` (retry sau lần 1 lỗi, retry nữa nếu lần 2 cũng lỗi);
- một lời gọi thất bại hẳn khi cả 3 lần đều lỗi: xác suất p³; một case fallback khi ít nhất một
  lời gọi của nó thất bại hẳn: ≈ 1 − (1 − p³)^3,8.

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Không có lỗi tiêm nên không lần gọi nào phải retry; `server_calls = requests ≈ 379`, giống lần chạy `dev`. |
| `fault=0.05` | ≈ 20 (khoảng 10–30) | 0 | 379 × (0,05 + 0,0025) ≈ 20 retry. Xác suất 3 lần lỗi liên tiếp = 0,05³ ≈ 0,0125 % mỗi lời gọi → kỳ vọng ≈ 0,05 case fallback trên 100 case, nên retry che được hết. `server_calls ≈ 399`. |
| `fault=0.2` | ≈ 90 (khoảng 70–110) | ≈ 3 (khoảng 0–6) | 379 × (0,2 + 0,04) ≈ 91 retry. Xác suất lời gọi thất bại hẳn = 0,2³ = 0,8 % → mỗi case ≈ 1 − 0,992^3,8 ≈ 3 % → kỳ vọng ≈ 3 case fallback. Case fallback dừng sớm nên `requests` có thể thấp hơn 379 một chút; `server_calls ≈ 470`. Thời gian chạy dài hơn rõ rệt vì backoff. |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

Đối chiếu (số lấy từ `results/runs.csv`, cùng `workflow_sha = c01d322736af`):

- `fault=0`: dự đoán đúng: `retries = 0`, `fallback_cases = 0`, `server_calls = requests = 379`.
- `fault=0.05`: `fallback_cases = 0` đúng như dự đoán. `retries = 14`, thấp hơn mức kỳ vọng 20
  nhưng vẫn trong khoảng 10–30 đã đoán. Sai lệch do lỗi được tiêm **ngẫu nhiên, độc lập** cho mỗi
  lần gọi (server dùng `random.Random()` không cố định seed): số retry xấp xỉ phân phối nhị thức
  379 × 0,05 có độ lệch chuẩn ≈ √(379 × 0,05 × 0,95) ≈ 4,2, nên 14 chỉ cách kỳ vọng ≈ 1,4 độ lệch chuẩn.
- `fault=0.2`: `retries = 101` (dự đoán ≈ 91, khoảng 70–110) và `fallback_cases = 2` (dự đoán ≈ 3,
  khoảng 0–6): cả hai trong khoảng. Retry cao hơn kỳ vọng ≈ 10 lần, cũng do biến thiên ngẫu nhiên
  (độ lệch chuẩn ≈ √(379 × 0,2 × 0,8) ≈ 7,8). Dự đoán đúng thêm một chi tiết cơ chế: `requests`
  giảm từ 379 xuống 375 vì case fallback dừng sớm, không gọi các tool phía sau.
- Điều dự đoán chưa tính: mỗi lời gọi thất bại hẳn vẫn tốn đủ 2 lần retry, nên 2 lời gọi thất bại
  góp 4 trong 101 retry.

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `c01d322736af` | 379 | 379 | 0 | 0 | 0 |
| `fault=0.05` | `c01d322736af` | 379 | 393 | 14 | 0 | 0 |
| `fault=0.2` | `c01d322736af` | 375 | 476 | 101 | 2 | 2 |

Lần chạy `final` (server không lỗi, `fault-rate 0`) dùng `workflow_sha = e6580eeba01b`: so với lần
chạy thí nghiệm, code chỉ đổi cách chọn `evidence_refs` trích dẫn trong output (chỉ trích miền liên
quan); số lời gọi giữ nguyên `requests = server_calls = 379`, `retries = 0`, `fallback_cases = 0`.

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? Ở `fault=0.05`, retry che **toàn bộ** lỗi: 14 lần retry,
  `failures = 0`, `fallback_cases = 0` trên 100 case. Ở `fault=0.2`, retry che được phần lớn nhưng
  không hết: 101 lần retry, còn `failures = 2` lời gọi hết 3 lần thử, nên `fallback_cases = 2`
  (2 % số case). Fallback bắt đầu xuất hiện khi xác suất một lời gọi lỗi cả 3 lần (p³) nhân với
  số lời gọi đủ lớn: ở `fault=0.05` là 379 × 0,05³ ≈ 0,05 lời gọi (gần như không bao giờ), ở
  `fault=0.2` là 379 × 0,2³ ≈ 3 lời gọi.
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? `requests` đếm lời gọi
  logic của agent, `server_calls` đếm số lần thật sự gửi tới server; mỗi retry là một lần gửi thêm
  cho cùng một lời gọi logic. Vì `cache_hits = 0`, chênh lệch đúng bằng số retry: `fault=0`:
  379 − 379 = 0; `fault=0.05`: 393 − 379 = 14 = `retries`; `fault=0.2`: 476 − 375 = 101 = `retries`
  (≈ 27 % số lời gọi logic).
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case?
  `L3A_MOCK_034` (`get_order` lỗi 503 cả 3 lần, ngay lời gọi đầu tiên) và `L3A_MOCK_080`
  (`get_payments` lỗi 503 cả 3 lần, lời gọi thứ 3). Ở lần chạy không lỗi, cả hai là
  `valid_split_payment` (`no_action`, confidence 0,9). Ở `fault=0.2`, CLI bắt `GatewayError` và ghi
  `insufficient_evidence` / `needs_investigation`, confidence 0,2, `evidence_refs = []`, cause
  `TOOL_TRANSIENT`, action `ESCALATE_TO_MANUAL_REVIEW`: kết luận sai loại vấn đề nhưng **không bịa**
  dữ liệu hay tiền hoàn. Hai case này cũng làm `requests` giảm 4 (034 mất 3 lời gọi phía sau, 080 mất
  lời gọi `get_policy`). Vì bài chấm theo lần chạy cuối, tôi chạy lại `final` với server không lỗi.

## 2. Naive so với resilient (`day24 simulate`)

```text
scenario           naive   calls | resilient calls retry dedup llm           detail
-----------------------------------------------------------------------------------
happy_path         OK          4 | OK            4     0     0 -
transient_timeout  CRASH       2 | OK            3     1     0 -             naive: TimeoutError: MCP tool get_payments timed out
server_503_twice   CRASH       1 | OK            4     2     0 -             naive: RuntimeError: MCP tool get_order failed: 503 service unavailable
hung_call          OK          2 | OK            3     1     0 -
full_outage        CRASH       2 | FALLBACK      4     2     0 -             transient -> insufficient_evidence
not_found          CRASH       1 | FALLBACK      1     0     0 -             not_found -> insufficient_evidence
bad_response       CRASH       2 | FALLBACK      2     0     0 -             invalid_response -> insufficient_evidence
duplicate_calls    OK          5 | OK            2     0     3 -
llm_primary_down   CRASH       1 | OK            1     0     0 secondary     naive: LLMError: overloaded
llm_bad_json       CRASH       1 | OK            1     0     0 secondary     naive: ValueError: no JSON object in response
llm_all_down       CRASH       1 | FALLBACK      1     0     0 rule_fallback LLM down -> rule
```

Trên 11 kịch bản, naive crash 8, resilient crash 0 (8 OK, 3 FALLBACK về `insufficient_evidence`).

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó:

- `server_503_twice`: naive crash ngay lời gọi đầu (1 call, `RuntimeError: 503`). Resilient xong với
  4 call, 2 retry: `classify()` nhận "503"/"try again" trong `TRANSIENT_MARKERS` là lỗi tạm thời,
  `_call_with_retry` thử lại tối đa `RetryPolicy.max_attempts = 3` lần với backoff 0,5 s → 1 s (có
  jitter ±25 %), nên hai lần 503 liên tiếp vẫn được che.
- `duplicate_calls`: naive gửi 5 call cho cùng một yêu cầu, resilient chỉ gửi 2 và gộp 3
  (`dedup = 3`): `idempotency_key(case_id, tool, args)` trả kết quả đã cache (`cache_hits`), và lời
  gọi trùng đang chạy dùng chung future (`inflight_joins`). Điều này quan trọng vì mỗi call tới
  server sinh một `evidence_ref` mới và một dòng audit.

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.
Ref ghi theo lần chạy `final`.

### 3.1 Một case `insufficient_evidence`

`L3A_MOCK_007`. Lời khách: "I paid for order 17730abf… and never heard back. What happened?".

- Coordinator → Order agent (`LOOKUP_ORDER`). Order agent gọi `get_order` →
  `ev_MOCK_g9rclZn7IBBAXfIbbvHnrNxRaH9siTWQ`, dữ liệu `found = false` (server cảnh báo "entity not
  found in source system"). Order agent `handoff` `ORDER_NOT_FOUND`, không gọi tool nào khác.
- Kết luận: `insufficient_evidence`, `needs_investigation`, confidence 0,2, hoàn 0 BRL, cause
  `ORDER_NOT_FOUND`, action `ESCALATE_TO_MANUAL_REVIEW`; trích đúng 1 ref ở trên. Verifier `PASS`.
- Vì sao không phải `unsupported_claim`: `unsupported_claim` cần **có** evidence nói ngược lời khách
  (vd shipment cho thấy giao đúng hạn). Ở đây không có đơn, nên không có payment hay shipment nào để
  xác nhận hoặc bác bỏ "tôi đã trả tiền"; bằng chứng duy nhất là sự vắng mặt của đơn.

### 3.2 Một case có `data_conflicts`

`L3A_MOCK_021`. Lời khách: "Order be8e8221… arrived 22 days late. I want compensation."

- Order agent: `get_order` (`ev_MOCK_-tX_V18Air61kCoA3OWqbutXavjsFDeq`): `order_delivered_customer_date`
  = 2018-01-08 17:35:24, dự kiến 2017-12-18; `get_order_items` (`ev_MOCK_S9Y-OqxNEk32ByG8of26qx3G66sVu-3d`):
  1 item, `shipping_limit_date` 2017-12-04 03:31:44, phí ship 14,10 BRL.
- Shipment agent: `get_shipment` (`ev_MOCK_i21e7cFTJcOB-XQM8gJVQR30qrL-9BDZ`): `delivered_at`
  2018-01-09 19:35:24, bàn giao cho Loggi lúc 2017-11-29 18:59:01. Ngày giao của order (08/01) lệch
  ngày giao của shipment (09/01) → ghi `data_conflicts` `delivered_at`, `sources = [order, shipment]`.
- Policy agent: `get_policy(data_sources)` (`ev_MOCK_JMoUdI0dK5VjOWgbEdGjk4_tQQkpEwxE`) xác nhận
  "Carrier tracking (shipment) is authoritative" → `selected_source = shipment`,
  `resolution_code = CARRIER_TRACKING_AUTHORITATIVE`; `get_policy(late_delivery)`
  (`ev_MOCK_bEXpNOp3qQEWZjeWVuHm6VwNKyR_HXqL`) xác nhận luật trách nhiệm.
- Kết luận: theo shipment, giao 09/01/2018 sau ngày dự kiến 18/12/2017 = trễ 22 ngày lịch (khớp lời
  khách). Bàn giao 29/11 trước hạn 04/12 → `late_delivery_logistics`, bên chịu trách nhiệm
  `logistics_provider` `carrier_loggi`, hoàn phí ship 14,10 BRL theo `order_id`, confidence 0,9.
  Ở case này chọn nguồn nào cũng ra trễ (order: 21 ngày, shipment: 22 ngày); xung đột chỉ đổi số
  ngày trễ, không đổi kết luận. Verifier `PASS`.

### 3.3 Một case bạn làm sai hoặc không chắc

`L3A_MOCK_022`. Lời khách: "Order e6b23db7… arrived 11 days late. I want compensation."

- Evidence: `get_order` (`ev_MOCK_1sgsVCMgtkfbncbhubne6P5oDVr85tba`), `get_order_items`
  (`ev_MOCK_4Si13ck7n4eXZ1m9CiYxzV3Dordj6-xd`: 2 item của 2 seller khác nhau, cùng
  `shipping_limit_date` 2017-04-26 21:01:54, phí ship 19,21 + 13,44 BRL), `get_shipment`
  (`ev_MOCK_qn9AkFKXSMDAJAtS4Ff5aV8CEYIwy3M8`: bàn giao Jadlog 2017-05-04 11:36:47, giao
  2017-05-18 so với dự kiến 2017-05-12), policy `data_sources` và `late_delivery`. Order ghi giao
  17/05, shipment ghi 18/05 → có `data_conflicts`, chọn shipment.
- Kết luận của tôi: `late_delivery_seller` (bàn giao trễ ≈ 7,6 ngày so với hạn), hoàn 32,65 BRL phí
  ship theo `order_id`, confidence 0,9; `responsible_parties` liệt kê **cả 2 seller**.
- Vì sao không chắc: (1) lời khách nói trễ 11 ngày nhưng theo ngày lịch chỉ trễ 6 ngày (12/05 →
  18/05); tôi bỏ qua số khách nói, đúng theo GUIDE, nhưng chưa ghi gì vào `claim_assessments` để
  thể hiện lời khai bị phóng đại. (2) Policy nói "seller" (số ít) chịu trách nhiệm khi bàn giao sau
  `shipping_limit_date` muộn nhất; với 2 seller có cùng hạn, scorer có thể chỉ chờ seller có item
  quyết định hạn muộn nhất, hoặc chờ chia `refund_lines` theo từng item/seller thay vì một dòng theo
  `order_id`.
- Sẽ sửa thế nào: thêm `claim_assessments` (claim "số ngày trễ" → `partially_supported`, trích ref
  shipment); chỉ gán trách nhiệm cho seller có `shipping_limit_date` muộn nhất (nếu hoà thì giữ cả
  hai); thử tách `refund_lines` theo item khi đơn có nhiều seller, rồi so điểm scorer giữa hai cách.

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Mỗi loại vấn đề trong 100 case gần như "sạch" (9–10 case/loại, mỗi case đúng 1 vấn đề, payment luôn `captured`, refund chỉ `pending`/`failed`), nên bộ luật cứng của tôi phân loại đủ 11 loại; dữ liệu thật có đơn nhiều vấn đề cùng lúc và trạng thái lạ, khi đó thứ tự ưu tiên cố định trong `payment_agent` có thể chọn sai `primary_issue`. |
| Lời khiếu nại sinh từ mẫu câu | Coordinator định tuyến bằng 3 regex từ khoá và với 100 case này cho ra đủ 11 loại vấn đề, 9–10 case mỗi loại, vì câu lặp lại theo mẫu; lời khách thật (viết tắt, tiếng Bồ Đào Nha, nhiều ý) sẽ làm regex giao sai agent, nên kết quả 0 fallback ở `fault=0` không chứng minh được khả năng hiểu ngôn ngữ — cần LLM có rule fallback. |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi độc lập giữa các lần gọi và chỉ là 503 tức thời, nên retry 3 lần che được hết ở `fault=0.05` (0 fallback) và còn 2 fallback ở `fault=0.2`; lỗi thật thường theo đợt (outage vài phút, rate limit) nên backoff tối đa ≈ 1,5 s sẽ không đủ và số fallback có thể cao hơn nhiều so với 2 %. Một lần chạy cho mỗi mức lỗi cũng chỉ là một mẫu ngẫu nhiên. |
| Chấm bằng scorer so với đáp án có sẵn | Các mã tự đặt (`cause_code`, `resolution_actions`, `reason_code`) và cách chọn `entity_id`/bên chịu trách nhiệm (vd case 022) có thể lệch với đáp án dù nghiệp vụ hợp lý; tôi không thấy điểm từng case nên "100/100 verifier PASS" chỉ chứng minh tính nhất quán nội bộ, không chứng minh đúng nghiệp vụ. |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

- **AI**: Claude Code (model Claude Opus 5.5) trong VS Code: giải thích kiến trúc, MCP và giao tiếp
  giữa các agent; viết `src/student_agent/workflow.py` (CP1–CP3: Coordinator, 5 agent chuyên trách,
  Verifier); sửa lỗi `MCP_API_KEY` trong `.env`; chạy 3 thí nghiệm `fault`, `day24 simulate`, lần chạy
  `final`; soạn `ARCHITECTURE.md` và bản nháp báo cáo này; viết hai bài bonus trong `advanced/` (code, test,
  script quay demo). Tôi đã đọc lại code và số liệu.
- **Tài liệu**: `README.md`, `docs/GUIDE.md`, `CHECKPOINTS.md`, `RUBRIC.md`,
  `contracts/schemas/l3a-output-v2.schema.json`, `trace-event-v1.schema.json`,
  `src/student_agent/resilience.py`, nội dung `get_policy` của mock server.
- **Người đã trao đổi**: không có.

## 6. Bonus (nếu làm)

Làm cả hai bài bonus, code trong `advanced/`, hướng dẫn chạy ở
[`advanced/README.md`](../../advanced/README.md). Test: `python -m pytest -q advanced/tests` →
13 passed (client in-process, nguồn MCP giả; không cần mock server).

### 6.1 MCP Apps: màn hình duyệt case (`advanced/case_review/`)

- Server `case-review` (khác Evidence Gateway, chỉ đọc `outputs/` + `traces/`): `review_case`
  gắn `ui://case-review/review.html` (MIME `text/html;profile=mcp-app`), `flag_case` chỉ cho UI
  (`visibility=["app"]`, ghi `review/flags.jsonl`, idempotent), `list_cases`, `list_flagged`.
- `review_case` liên kết từng `evidence_ref` của output với agent đã `tool_result_consumed` nó và
  liệt kê ref "không liên kết". Trên 100 output của lần chạy `final`: 0 ref không liên kết.
- Bảo vệ: `case_id` kiểm bằng `CASE_ID_PATTERN` (test 4 biến thể path traversal, gồm
  `../secrets`); `reason_code` theo `^[A-Z][A-Z0-9_]{2,79}$`; UI render bằng `textContent`, chỉ nhận
  message từ `window.parent`, không tải từ CDN.
- Demo bằng host tự viết `demo_host.py` (MCP client in-process, iframe `sandbox="allow-scripts"`,
  JSON-RPC qua `postMessage`), chụp bằng Edge headless qua DevTools (`advanced/demo/cdp_demo.py`):
  duyệt 3 case và bấm nút "Đánh dấu case" trong UI cho `L3A_MOCK_022`
  (`REFUND_AMOUNT_DOUBT`, vì trách nhiệm chia cho 2 seller như phân tích ở mục 3.3).

![MCP Apps: L3A_MOCK_007](../../advanced/screenshots/mcp_apps_L3A_MOCK_007.png)
![MCP Apps: L3A_MOCK_021](../../advanced/screenshots/mcp_apps_L3A_MOCK_021.png)
![MCP Apps: L3A_MOCK_022](../../advanced/screenshots/mcp_apps_L3A_MOCK_022.png)
![MCP Apps: L3A_MOCK_022 sau khi đánh dấu](../../advanced/screenshots/mcp_apps_L3A_MOCK_022_flagged.png)

### 6.2 AG-UI: tiến trình agent theo thời gian thực (`advanced/agui/`)

- Không sửa `solve_case`: `ObservingGateway` (bọc `ResilientGateway`) phát `TOOL_CALL_START/ARGS/
  END/RESULT` (RESULT chỉ gồm `evidence_ref`, `domain`, `found`); `ObservingSource` (bọc nguồn MCP
  thô) phát `STATE_DELTA /retries/-` mỗi lần gửi bị lỗi; `ObservingTrace` (bọc `TraceWriter`, ghi
  `traces/agui-trace.jsonl`) phát `STEP_STARTED/FINISHED` và `STATE_DELTA /timeline/-`.
- Frontend tự parse SSE từ `fetch` và tự áp JSON Patch; khung chat trả lời chỉ từ output của cùng
  `threadId` (không LLM).
- Demo với `day24 mock-server --fault-rate 0.05` (audit riêng `mock-data/demo-audit.jsonl`): case
  `L3A_MOCK_022`, `get_shipment` lỗi 503 ở lần 1, retry và vẫn hoàn tất (`late_delivery_seller`,
  hoàn 32,65 BRL); sau đó hỏi 3 câu "Hoàn bao nhiêu?", "Ai chịu trách nhiệm?", "Bằng chứng nào?".

![AG-UI: L3A_MOCK_022 với fault-rate 0.05](../../advanced/screenshots/agui_L3A_MOCK_022_retry.png)
