# Báo cáo Day 24 · Track 3 · Hồ Quốc Toản · 2A202603668

Fork: https://github.com/hoquoctoan1/K5-L3-Track3-Day24-HoQuocToan-2A202603668-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: <điền mã commit>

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

<điền đối chiếu>

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.05` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.2` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? <điền>
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? <điền>
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case? <điền>

## 2. Naive so với resilient (`day24 simulate`)

<điền bảng kết quả `day24 simulate`>

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó: <điền>

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.

### 3.1 Một case `insufficient_evidence`

<điền case_id và phân tích>

### 3.2 Một case có `data_conflicts`

<điền case_id và phân tích>

### 3.3 Một case bạn làm sai hoặc không chắc

<điền case_id, vì sao sai hoặc không chắc, sẽ sửa thế nào>

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | <điền> |
| Lời khiếu nại sinh từ mẫu câu | <điền> |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | <điền> |
| Chấm bằng scorer so với đáp án có sẵn | <điền> |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

<điền>

## 6. Bonus (nếu làm)

<điền: bài nào, thư mục `advanced/...`, cách chạy, ảnh chụp hoặc GIF, test>
