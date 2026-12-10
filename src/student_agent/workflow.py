from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .resilience import ResilientGateway
from .trace import TraceWriter

# ---------------------------------------------------------------------------
# Tác dụng: Hằng số dùng chung cho cả workflow.
#   - Tên các agent (xuất hiện ở actor/target trong trace).
#   - Sai số tiền khi so sánh số thực (BRL, 2 chữ số thập phân).
#   - Các mức độ tin cậy.
# Đầu vào: không có.
# Đầu ra: các hằng số.
# ---------------------------------------------------------------------------
COORDINATOR = "coordinator"
ORDER_AGENT = "order-agent"
PAYMENT_AGENT = "payment-agent"
SHIPMENT_AGENT = "shipment-agent"
REFUND_AGENT = "refund-agent"
POLICY_AGENT = "policy-agent"
VERIFIER = "verifier"

MONEY_TOLERANCE = 0.01
CONFIDENCE_HIGH = 0.9
CONFIDENCE_CLAIM_REJECTED = 0.85
CONFIDENCE_DOWNGRADED = 0.4
CONFIDENCE_LOW = 0.2

# ---------------------------------------------------------------------------
# Tác dụng: Bảng tra "vấn đề -> luật nghiệp vụ cần xác nhận".
#   Mỗi primary_issue (hoặc nhánh unsupported_claim) ứng với một topic của
#   get_policy và khoá luật phải có trong nội dung policy.
# Đầu vào: không có.
# Đầu ra: dict {rule_id: (topic, rule_key)}.
# ---------------------------------------------------------------------------
POLICY_RULES: dict[str, tuple[str, str]] = {
    "canceled_order_paid": ("refund", "canceled_or_unavailable_after_payment"),
    "unavailable_order_paid": ("refund", "canceled_or_unavailable_after_payment"),
    "duplicate_charge": ("payments", "duplicate_capture"),
    "payment_mismatch": ("payments", "overcharge"),
    "valid_split_payment": ("payments", "split_payment"),
    "payment_claim_rejected": ("payments", "overcharge"),
    "late_delivery_seller": ("late_delivery", "responsibility"),
    "late_delivery_logistics": ("late_delivery", "responsibility"),
    "delivery_claim_rejected": ("late_delivery", "definition"),
    "refund_pending": ("refund_sla", "pending_within_sla"),
    "refund_failed": ("refund_sla", "failed_refund"),
}

# ---------------------------------------------------------------------------
# Tác dụng: Miền evidence liên quan tới từng primary_issue (theo bảng 11 loại
#   vấn đề trong docs/GUIDE.md, cộng policy đã áp dụng). Output chỉ trích dẫn
#   evidence thuộc các miền này để không trích ref không liên quan.
# Đầu vào: không có.
# Đầu ra: dict {primary_issue: tập domain}.
# ---------------------------------------------------------------------------
RELEVANT_DOMAINS: dict[str, frozenset[str]] = {
    "canceled_order_paid": frozenset({"order", "payment", "policy"}),
    "unavailable_order_paid": frozenset({"order", "item", "payment", "policy"}),
    "late_delivery_seller": frozenset({"order", "item", "shipment", "policy"}),
    "late_delivery_logistics": frozenset({"order", "item", "shipment", "policy"}),
    "valid_split_payment": frozenset({"order", "item", "payment", "policy"}),
    "payment_mismatch": frozenset({"order", "item", "payment", "policy"}),
    "duplicate_charge": frozenset({"order", "payment", "policy"}),
    "refund_pending": frozenset({"order", "refund", "policy"}),
    "refund_failed": frozenset({"order", "refund", "policy"}),
}

# ---------------------------------------------------------------------------
# Tác dụng: Luật từ khoá để Coordinator đoán khách đang khiếu nại về gì.
#   Chỉ dùng để GIAO VIỆC cho đúng agent, không dùng để kết luận (kết luận
#   luôn dựa trên evidence từ MCP).
# Đầu vào: không có (regex được dùng trong _detect_intent).
# Đầu ra: các regex đã biên dịch.
# ---------------------------------------------------------------------------
_REFUND_STATUS_RE = re.compile(
    r"where is (the|my) refund|haven'?t received (my|the) refund|refund .*not (yet )?received",
    re.IGNORECASE,
)
_DELIVERY_RE = re.compile(r"\blate\b|after the promise|never received", re.IGNORECASE)
_PAYMENT_RE = re.compile(
    r"charg|payment|amount taken|paid|out of stock|unavailable|canceled|cancelled",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Tác dụng: "Bộ nhớ làm việc" của một case, dùng chung giữa Coordinator và các
#   agent: case_id, gateway, trace, evidence_ref đã dùng và các id thực thể
#   đã thấy trong evidence (để verifier đối chiếu).
# Đầu vào (khi khởi tạo):
#   - cid: case_id đang xử lý.
#   - gateway: ResilientGateway để gọi tool MCP.
#   - trace: TraceWriter để ghi event.
# Đầu ra: object CaseContext.
# ---------------------------------------------------------------------------
@dataclass
class CaseContext:
    cid: str
    gateway: ResilientGateway
    trace: TraceWriter
    used_refs: list[str] = field(default_factory=list)
    ref_domains: dict[str, str] = field(default_factory=dict)
    seen_ids: set[str] = field(default_factory=set)

    # -----------------------------------------------------------------------
    # Tác dụng: Coordinator giao việc cho một agent (event task_assigned).
    # Đầu vào: agent (tên agent nhận việc), code (mã nhiệm vụ, vd LOOKUP_ORDER).
    # Đầu ra: không trả về; ghi 1 event vào trace.
    # -----------------------------------------------------------------------
    def assign(self, agent: str, code: str) -> None:
        self.trace.emit(case_id=self.cid, event_type="task_assigned", actor=COORDINATOR,
                        target=agent, decision_code=code)

    # -----------------------------------------------------------------------
    # Tác dụng: Agent gọi một tool MCP qua gateway, ghi tool_result_consumed
    #   và lưu evidence_ref (kèm domain) vào used_refs / ref_domains.
    # Đầu vào: agent (ai gọi), tool (tên tool), **args (tham số tool).
    # Đầu ra: dict evidence {evidence_ref, data, ...}. Raise GatewayError nếu
    #   nguồn không truy cập được (CLI sẽ ghi fallback cho cả case).
    # -----------------------------------------------------------------------
    async def fetch(self, agent: str, tool: str, **args: str) -> dict[str, Any]:
        evidence = await self.gateway.call(tool, case_id=self.cid, **args)
        ref = evidence["evidence_ref"]
        self.trace.emit(case_id=self.cid, event_type="tool_result_consumed", actor=agent,
                        tool_name=tool, evidence_refs=[ref])
        if ref not in self.used_refs:
            self.used_refs.append(ref)
            self.ref_domains[ref] = evidence.get("domain", "")
        return evidence

    # -----------------------------------------------------------------------
    # Tác dụng: Agent trả kết quả về Coordinator (event handoff).
    # Đầu vào: agent (ai trả), code (mã kết quả), refs (evidence làm căn cứ).
    # Đầu ra: không trả về; ghi 1 event vào trace.
    # -----------------------------------------------------------------------
    def handoff(self, agent: str, code: str, refs: list[str]) -> None:
        self.trace.emit(case_id=self.cid, event_type="handoff", actor=agent,
                        target=COORDINATOR, decision_code=code, evidence_refs=refs)


# ---------------------------------------------------------------------------
# Tác dụng: Làm tròn tiền về 2 chữ số thập phân.
# Đầu vào: value (số tiền).
# Đầu ra: float đã làm tròn.
# ---------------------------------------------------------------------------
def _money(value: float) -> float:
    return round(value + 0.0, 2)


# ---------------------------------------------------------------------------
# Tác dụng: Đổi chuỗi thời gian của dữ liệu ("2018-08-27 18:06:38" hoặc ISO có
#   "Z") thành datetime không múi giờ để so sánh.
# Đầu vào: value (chuỗi thời gian hoặc None).
# Đầu ra: datetime, hoặc None nếu value rỗng.
# ---------------------------------------------------------------------------
def _ts(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "").replace("T", " "))


# ---------------------------------------------------------------------------
# Tác dụng: Coordinator đọc lời khách để chọn agent chuyên trách.
# Đầu vào: message (customer_message).
# Đầu ra: "refund_status" | "delivery" | "payment" | "unknown".
# ---------------------------------------------------------------------------
def _detect_intent(message: str) -> str:
    if _REFUND_STATUS_RE.search(message):
        return "refund_status"
    if _DELIVERY_RE.search(message):
        return "delivery"
    if _PAYMENT_RE.search(message):
        return "payment"
    return "unknown"


# ---------------------------------------------------------------------------
# Tác dụng: Tạo một finding với giá trị mặc định. Finding là "báo cáo" agent
#   chuyên trách gửi về Coordinator, Coordinator ghép thành output.
# Đầu vào:
#   - defaults: dict giá trị mặc định riêng của agent (tuỳ chọn).
#   - **values: các trường muốn ghi đè (ưu tiên cao nhất).
# Đầu ra: dict finding đầy đủ trường.
# ---------------------------------------------------------------------------
def _finding(defaults: dict[str, Any] | None = None, **values: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "primary_issue": "insufficient_evidence", "case_status": "needs_investigation",
        "confidence": CONFIDENCE_LOW, "rule": None, "payment_references": [],
        "shipment_ids": [], "refund_lines": [], "cause_code": "INSUFFICIENT_EVIDENCE",
        "parties": [{"party_type": "unknown", "party_id": None}],
        "actions": ["ESCALATE_TO_MANUAL_REVIEW"], "data_conflicts": [],
    }
    base.update(defaults or {})
    base.update(values)
    return base


# ---------------------------------------------------------------------------
# Tác dụng: ORDER AGENT. Tra đơn hàng và các item của đơn.
#   Gọi get_order; nếu đơn tồn tại thì gọi tiếp get_order_items.
# Đầu vào:
#   - ctx: CaseContext của case.
#   - order_id: mã đơn lấy từ referenced_order_ids (có thể None).
# Đầu ra: dict tóm tắt: found, status, delivered_at (theo order), item_ids,
#   seller_ids, items_total (tiền hàng + ship), freight_total,
#   latest_shipping_limit. Raise GatewayError nếu MCP không truy cập được.
# ---------------------------------------------------------------------------
async def order_agent(ctx: CaseContext, order_id: str | None) -> dict[str, Any]:
    result: dict[str, Any] = {"found": False, "status": None, "delivered_at": None,
                              "item_ids": [], "seller_ids": [], "items_total": 0.0,
                              "freight_total": 0.0, "latest_shipping_limit": None}
    if not order_id:
        ctx.handoff(ORDER_AGENT, "NO_ORDER_REFERENCED", [])
        return result

    order = await ctx.fetch(ORDER_AGENT, "get_order", order_id=order_id)
    refs = [order["evidence_ref"]]
    # found=false vẫn là evidence: server khẳng định "không có đơn này".
    if not order["data"].get("found", True):
        ctx.handoff(ORDER_AGENT, "ORDER_NOT_FOUND", refs)
        return result
    ctx.seen_ids.add(order_id)

    items = await ctx.fetch(ORDER_AGENT, "get_order_items", order_id=order_id)
    refs.append(items["evidence_ref"])
    rows = items["data"].get("items", [])
    limits = [_ts(r.get("shipping_limit_date")) for r in rows]
    result.update(
        found=True,
        status=order["data"].get("order_status"),
        delivered_at=order["data"].get("order_delivered_customer_date"),
        item_ids=[r["item_id"] for r in rows],
        seller_ids=list(dict.fromkeys(r["seller_id"] for r in rows)),
        items_total=_money(sum(r["price"] + r["freight_value"] for r in rows)),
        freight_total=_money(sum(r["freight_value"] for r in rows)),
        latest_shipping_limit=max((t for t in limits if t), default=None),
    )
    ctx.seen_ids.update(result["item_ids"] + result["seller_ids"])
    ctx.handoff(ORDER_AGENT, "ORDER_FOUND", refs)
    return result


# ---------------------------------------------------------------------------
# Tác dụng: PAYMENT AGENT. Lấy các lần capture của đơn và phân loại vấn đề
#   thanh toán theo thứ tự ưu tiên:
#     1. đơn canceled + có tiền bị thu   -> canceled_order_paid (hoàn toàn bộ)
#     2. đơn unavailable + có tiền bị thu -> unavailable_order_paid (hoàn toàn bộ)
#     3. 2 capture cùng authorization_id và cùng số tiền -> duplicate_charge
#     4. tổng capture > tiền hàng + ship  -> payment_mismatch (hoàn phần chênh)
#     5. nhiều capture, tổng đúng         -> valid_split_payment (không hoàn)
#     6. còn lại: dữ liệu không ủng hộ lời khách -> unsupported_claim
# Đầu vào:
#   - ctx: CaseContext.
#   - order_id: mã đơn.
#   - order: kết quả của order_agent.
# Đầu ra: dict finding (xem _finding). Raise GatewayError nếu MCP lỗi.
# ---------------------------------------------------------------------------
async def payment_agent(ctx: CaseContext, order_id: str, order: dict[str, Any]) -> dict[str, Any]:
    evidence = await ctx.fetch(PAYMENT_AGENT, "get_payments", order_id=order_id)
    refs = [evidence["evidence_ref"]]
    captures = [p for p in evidence["data"].get("payments", []) if p.get("status") == "captured"]
    captures.sort(key=lambda p: p.get("payment_sequential", 0))
    paid = _money(sum(p["payment_value"] for p in captures))
    pay_refs = [p["payment_reference"] for p in captures]
    ctx.seen_ids.update(pay_refs)
    status = order["status"]
    # Mặc định của nhánh có vấn đề cần xử lý (nhánh khác ghi đè khi gọi _finding).
    defaults = {"case_status": "action_required", "confidence": CONFIDENCE_HIGH,
                "payment_references": pay_refs}

    # Khối 1-2: đơn huỷ / hết hàng nhưng đã bị thu tiền -> hoàn toàn bộ, entity là order_id.
    if status in ("canceled", "unavailable") and paid > 0:
        issue = "canceled_order_paid" if status == "canceled" else "unavailable_order_paid"
        finding = _finding(
            defaults, primary_issue=issue, rule=issue,
            cause_code="ORDER_CANCELED_AFTER_PAYMENT" if status == "canceled"
            else "ITEM_UNAVAILABLE_AFTER_PAYMENT",
            refund_lines=[{"reason_code": issue.upper(), "amount_brl": paid,
                           "entity_id": order_id}],
            parties=[{"party_type": "seller", "party_id": s} for s in order["seller_ids"]]
            or [{"party_type": "platform", "party_id": None}],
            actions=["REFUND_FULL_CAPTURED_AMOUNT", "NOTIFY_CUSTOMER"],
        )
        ctx.handoff(PAYMENT_AGENT, issue.upper(), refs)
        return finding

    # Khối 3: tìm capture trùng (cùng authorization_id + cùng số tiền).
    groups: dict[tuple[str, float], list[dict[str, Any]]] = defaultdict(list)
    for p in captures:
        groups[(p["authorization_id"], _money(p["payment_value"]))].append(p)
    duplicates = [p for group in groups.values() for p in group[1:]]
    if duplicates:
        finding = _finding(
            defaults, primary_issue="duplicate_charge", rule="duplicate_charge",
            cause_code="DUPLICATE_CAPTURE",
            refund_lines=[{"reason_code": "DUPLICATE_CAPTURE",
                           "amount_brl": _money(p["payment_value"]),
                           "entity_id": p["payment_reference"]} for p in duplicates],
            parties=[{"party_type": "payment_provider", "party_id": None}],
            actions=["REFUND_DUPLICATE_CAPTURE", "NOTIFY_CUSTOMER"],
        )
        ctx.handoff(PAYMENT_AGENT, "DUPLICATE_CHARGE", refs)
        return finding

    expected = order["items_total"]
    # Khối 4: thu thừa so với tiền hàng + phí ship -> hoàn phần chênh lệch.
    if expected > 0 and paid - expected > MONEY_TOLERANCE:
        entity = pay_refs[-1] if len(pay_refs) == 1 else order_id
        finding = _finding(
            defaults, primary_issue="payment_mismatch", rule="payment_mismatch",
            cause_code="OVERCHARGE",
            refund_lines=[{"reason_code": "OVERCHARGE_DIFFERENCE",
                           "amount_brl": _money(paid - expected), "entity_id": entity}],
            parties=[{"party_type": "platform", "party_id": None}],
            actions=["REFUND_OVERCHARGE_DIFFERENCE", "NOTIFY_CUSTOMER"],
        )
        ctx.handoff(PAYMENT_AGENT, "PAYMENT_MISMATCH", refs)
        return finding

    # Khối 5: nhiều capture nhưng tổng đúng -> trả nhiều phần hợp lệ, không hoàn.
    if len(captures) > 1 and abs(paid - expected) <= MONEY_TOLERANCE:
        finding = _finding(
            defaults, primary_issue="valid_split_payment", rule="valid_split_payment",
            case_status="no_action", cause_code="VALID_SPLIT_PAYMENT", parties=[],
            actions=["EXPLAIN_SPLIT_PAYMENT_TO_CUSTOMER"],
        )
        ctx.handoff(PAYMENT_AGENT, "VALID_SPLIT_PAYMENT", refs)
        return finding

    # Khối 6: evidence không ủng hộ lời khách (vd khách nói thu thừa nhưng tổng đúng).
    finding = _finding(
        defaults, primary_issue="unsupported_claim", rule="payment_claim_rejected",
        case_status="no_action", confidence=CONFIDENCE_CLAIM_REJECTED,
        cause_code="CLAIM_NOT_SUPPORTED_BY_PAYMENTS", parties=[],
        actions=["INFORM_CUSTOMER_NO_ISSUE_FOUND"],
    )
    ctx.handoff(PAYMENT_AGENT, "UNSUPPORTED_CLAIM", refs)
    return finding


# ---------------------------------------------------------------------------
# Tác dụng: SHIPMENT AGENT. Kiểm tra khiếu nại giao hàng.
#   - Ngày giao lấy theo shipment (carrier tracking). Nếu lệch với ngày giao
#     trong order -> ghi data_conflict (Coordinator sẽ nhờ Policy agent xác
#     nhận nguồn nào được tin, topic data_sources).
#   - Trễ = NGÀY delivered_at > NGÀY estimated_delivery_date (ngày lịch).
#   - Trễ: bàn giao sau shipping_limit_date muộn nhất của item (so cả giờ)
#     -> late_delivery_seller, ngược lại -> late_delivery_logistics.
#     Bồi thường = tổng freight_value của đơn.
#   - Không trễ -> unsupported_claim (evidence nói ngược lời khách).
#   - Chưa giao / không có shipment -> insufficient_evidence.
# Đầu vào:
#   - ctx: CaseContext.
#   - order_id: mã đơn.
#   - order: kết quả order_agent (delivered_at, freight_total,
#     latest_shipping_limit, seller_ids).
# Đầu ra: dict finding. Raise GatewayError nếu MCP lỗi.
# ---------------------------------------------------------------------------
async def shipment_agent(ctx: CaseContext, order_id: str, order: dict[str, Any]) -> dict[str, Any]:
    evidence = await ctx.fetch(SHIPMENT_AGENT, "get_shipment", order_id=order_id)
    refs = [evidence["evidence_ref"]]
    ship = evidence["data"]
    if not ship.get("found", True):
        ctx.handoff(SHIPMENT_AGENT, "SHIPMENT_NOT_FOUND", refs)
        return _finding(cause_code="SHIPMENT_NOT_FOUND")

    shipment_id = ship.get("shipment_id")
    ctx.seen_ids.add(shipment_id)
    delivered = _ts(ship.get("delivered_at"))
    estimated = _ts(ship.get("estimated_delivery_date"))
    if delivered is None or estimated is None:
        ctx.handoff(SHIPMENT_AGENT, "NOT_DELIVERED_YET", refs)
        return _finding(cause_code="SHIPMENT_NOT_DELIVERED", shipment_ids=[shipment_id])

    # Khối xung đột nguồn: ngày giao trong order khác ngày giao của hãng vận chuyển.
    conflicts = []
    order_delivered = _ts(order["delivered_at"])
    if order_delivered is not None and order_delivered != delivered:
        conflicts.append({"field": "delivered_at", "sources": ["order", "shipment"],
                          "selected_source": "shipment",
                          "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE"})

    # Khối không trễ: so theo ngày lịch -> lời khách không được evidence ủng hộ.
    if delivered.date() <= estimated.date():
        ctx.handoff(SHIPMENT_AGENT, "DELIVERED_ON_TIME", refs)
        return _finding(
            primary_issue="unsupported_claim", rule="delivery_claim_rejected",
            case_status="no_action", confidence=CONFIDENCE_CLAIM_REJECTED,
            cause_code="DELIVERED_ON_TIME", parties=[], shipment_ids=[shipment_id],
            actions=["INFORM_CUSTOMER_DELIVERED_ON_TIME"], data_conflicts=conflicts,
        )

    # Khối trễ: xác định bên chịu trách nhiệm bằng mốc bàn giao (so cả giờ).
    handed = _ts(ship.get("handed_to_carrier_at"))
    limit = order["latest_shipping_limit"] or _ts(ship.get("shipping_limit_date"))
    seller_late = handed is not None and limit is not None and handed > limit
    if seller_late:
        issue, cause = "late_delivery_seller", "SELLER_HANDED_OVER_LATE"
        parties = [{"party_type": "seller", "party_id": s} for s in order["seller_ids"]]
    else:
        issue, cause = "late_delivery_logistics", "CARRIER_DELIVERED_LATE"
        parties = [{"party_type": "logistics_provider", "party_id": ship.get("carrier_id")}]
    ctx.handoff(SHIPMENT_AGENT, issue.upper(), refs)
    return _finding(
        primary_issue=issue, rule=issue, case_status="action_required",
        confidence=CONFIDENCE_HIGH, cause_code=cause, parties=parties,
        shipment_ids=[shipment_id], data_conflicts=conflicts,
        refund_lines=[{"reason_code": "LATE_DELIVERY_FREIGHT_REFUND",
                       "amount_brl": order["freight_total"], "entity_id": order_id}],
        actions=["REFUND_FREIGHT", "NOTIFY_CUSTOMER"],
    )


# ---------------------------------------------------------------------------
# Tác dụng: REFUND AGENT. Kiểm tra trạng thái lệnh hoàn tiền đã có.
#   - status=failed -> refund_failed: hoàn lại toàn bộ số tiền (entity
#     refund_id), lỗi thuộc payment provider.
#   - status=pending và ngày khách khiếu nại <= expected_by -> refund_pending:
#     không hoàn mới, báo khách ngày dự kiến.
#   - pending nhưng đã quá hạn -> refund_pending, cần escalate.
#   - không có lệnh hoàn nào -> trả None để Coordinator chuyển Payment agent.
# Đầu vào:
#   - ctx: CaseContext.
#   - order_id: mã đơn.
#   - received_at: thời điểm khách gửi khiếu nại (từ input).
# Đầu ra: dict finding, hoặc None nếu đơn chưa có lệnh hoàn tiền.
#   Raise GatewayError nếu MCP lỗi.
# ---------------------------------------------------------------------------
async def refund_agent(ctx: CaseContext, order_id: str, received_at: str | None
                       ) -> dict[str, Any] | None:
    evidence = await ctx.fetch(REFUND_AGENT, "get_refunds", order_id=order_id)
    refs = [evidence["evidence_ref"]]
    refunds = evidence["data"].get("refunds", [])
    if not refunds:
        ctx.handoff(REFUND_AGENT, "NO_REFUND_FOUND", refs)
        return None

    refund = refunds[-1]
    pay_refs = [r["payment_reference"] for r in refunds if r.get("payment_reference")]
    ctx.seen_ids.update(pay_refs + [r["refund_id"] for r in refunds])
    if refund.get("status") == "failed":
        ctx.handoff(REFUND_AGENT, "REFUND_FAILED", refs)
        return _finding(
            primary_issue="refund_failed", rule="refund_failed", case_status="action_required",
            confidence=CONFIDENCE_HIGH, payment_references=pay_refs,
            cause_code="REFUND_FAILED_AT_PAYMENT_PROVIDER",
            parties=[{"party_type": "payment_provider", "party_id": None}],
            refund_lines=[{"reason_code": "REISSUE_FAILED_REFUND",
                           "amount_brl": _money(refund["amount"]),
                           "entity_id": refund["refund_id"]}],
            actions=["REISSUE_REFUND", "NOTIFY_CUSTOMER"],
        )

    if refund.get("status") == "pending":
        received, expected_by = _ts(received_at), _ts(refund.get("expected_by"))
        within_sla = received is None or expected_by is None or received <= expected_by
        ctx.handoff(REFUND_AGENT, "REFUND_PENDING" if within_sla else "REFUND_OVERDUE", refs)
        return _finding(
            primary_issue="refund_pending", rule="refund_pending",
            case_status="no_action" if within_sla else "action_required",
            confidence=CONFIDENCE_HIGH if within_sla else CONFIDENCE_DOWNGRADED,
            payment_references=pay_refs,
            cause_code="REFUND_WITHIN_SLA" if within_sla else "REFUND_PAST_SLA",
            parties=[] if within_sla else [{"party_type": "payment_provider", "party_id": None}],
            actions=["INFORM_CUSTOMER_EXPECTED_REFUND_DATE"] if within_sla
            else ["ESCALATE_OVERDUE_REFUND"],
        )

    ctx.handoff(REFUND_AGENT, "REFUND_STATUS_UNKNOWN", refs)
    return _finding(cause_code="REFUND_STATUS_UNKNOWN", payment_references=pay_refs)


# ---------------------------------------------------------------------------
# Tác dụng: POLICY AGENT. Lấy luật nghiệp vụ thật qua get_policy và xác nhận
#   luật mà agent chuyên trách đã áp dụng có trong policy. Ghi policy_decided.
# Đầu vào:
#   - ctx: CaseContext.
#   - topic: chủ đề policy (refund, payments, late_delivery, refund_sla,
#     data_sources).
#   - rule_key: khoá luật cần có trong nội dung policy.
# Đầu ra: True nếu policy có luật đó, False nếu không (Coordinator sẽ hạ cấp
#   kết luận). Raise GatewayError nếu MCP lỗi.
# ---------------------------------------------------------------------------
async def policy_agent(ctx: CaseContext, topic: str, rule_key: str) -> bool:
    evidence = await ctx.fetch(POLICY_AGENT, "get_policy", topic=topic)
    refs = [evidence["evidence_ref"]]
    confirmed = bool(evidence["data"].get(rule_key))
    if confirmed:
        ctx.trace.emit(case_id=ctx.cid, event_type="policy_decided", actor=POLICY_AGENT,
                       decision_code=rule_key.upper(), evidence_refs=refs)
    ctx.handoff(POLICY_AGENT, "POLICY_CONFIRMED" if confirmed else "POLICY_RULE_MISSING", refs)
    return confirmed


# ---------------------------------------------------------------------------
# Tác dụng: Chọn evidence_ref để trích dẫn trong output theo primary_issue.
# Đầu vào: ctx (used_refs, ref_domains), issue (primary_issue).
# Đầu ra: list evidence_ref (giữ thứ tự nhận, tối đa 30).
# ---------------------------------------------------------------------------
def _cited_refs(ctx: CaseContext, issue: str) -> list[str]:
    domains = RELEVANT_DOMAINS.get(issue)
    refs = [r for r in ctx.used_refs if domains is None or ctx.ref_domains.get(r) in domains]
    return refs[:30]


# ---------------------------------------------------------------------------
# Tác dụng: Coordinator ghép finding thành output đúng schema
#   day24-l3a-output-v2. evidence_refs chỉ gồm ref thuộc miền liên quan tới
#   primary_issue (RELEVANT_DOMAINS); unsupported_claim / insufficient_evidence
#   giữ mọi ref đã dùng vì chúng là căn cứ bác bỏ / căn cứ "không tìm thấy".
# Đầu vào:
#   - ctx: CaseContext (case_id, used_refs).
#   - order_id: mã đơn (có thể None).
#   - order: kết quả order_agent.
#   - finding: kết quả của agent chuyên trách.
# Đầu ra: dict output hoàn chỉnh (9 field bắt buộc).
# ---------------------------------------------------------------------------
def _build_output(ctx: CaseContext, order_id: str | None, order: dict[str, Any],
                  finding: dict[str, Any]) -> dict[str, Any]:
    refund_lines = finding["refund_lines"]
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": ctx.cid,
        "assessment": {
            "primary_issue": finding["primary_issue"],
            "case_status": finding["case_status"],
            "confidence": finding["confidence"],
        },
        "affected_entities": {
            "order_ids": [order_id] if order_id else [],
            "item_ids": order["item_ids"],
            "seller_ids": order["seller_ids"],
            "payment_references": finding["payment_references"],
            "shipment_ids": finding["shipment_ids"],
        },
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": finding["cause_code"], "rank": 1}],
            "responsible_parties": finding["parties"],
        },
        "evidence_refs": _cited_refs(ctx, finding["primary_issue"]),
        "data_conflicts": finding["data_conflicts"],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": _money(sum(line["amount_brl"] for line in refund_lines)),
            "refund_lines": refund_lines,
        },
        "resolution_actions": finding["actions"],
    }


# ---------------------------------------------------------------------------
# Tác dụng: VERIFIER. Kiểm chéo output nháp trước khi chốt (không gọi tool):
#   1. tổng refund_lines = recommended_refund_brl;
#   2. no_action -> không hoàn tiền; action_required -> có hành động;
#   3. mọi evidence_ref là ref thật nhận trong case này;
#   4. entity trong affected_entities đã xuất hiện trong evidence;
#   5. insufficient_evidence -> confidence thấp, không hoàn tiền;
#   6. confidence trong [0, 1].
#   Lỗi nào -> HẠ CẤP: case_status=needs_investigation, confidence thấp,
#   không hoàn tiền, escalate. Ghi verification_completed.
# Đầu vào:
#   - ctx: CaseContext (used_refs, seen_ids).
#   - output: dict output nháp từ _build_output.
# Đầu ra: dict output đã kiểm (có thể đã bị hạ cấp).
# ---------------------------------------------------------------------------
def verifier(ctx: CaseContext, output: dict[str, Any]) -> dict[str, Any]:
    assessment = output["assessment"]
    money = output["financial_resolution"]
    lines_total = _money(sum(line["amount_brl"] for line in money["refund_lines"]))
    entities = output["affected_entities"]
    entity_ids = [i for key in ("item_ids", "seller_ids", "payment_references", "shipment_ids")
                  for i in entities[key]]
    has_order = bool(entities["order_ids"]) and assessment["primary_issue"] != "insufficient_evidence"

    problems: list[str] = []
    if abs(lines_total - money["recommended_refund_brl"]) > MONEY_TOLERANCE:
        problems.append("REFUND_TOTAL_MISMATCH")
    if assessment["case_status"] == "no_action" and money["recommended_refund_brl"] > 0:
        problems.append("NO_ACTION_WITH_REFUND")
    if assessment["case_status"] == "action_required" and not output["resolution_actions"]:
        problems.append("ACTION_REQUIRED_WITHOUT_ACTION")
    if any(ref not in ctx.used_refs for ref in output["evidence_refs"]):
        problems.append("UNKNOWN_EVIDENCE_REF")
    if any(i not in ctx.seen_ids for i in entity_ids) or (
            has_order and any(o not in ctx.seen_ids for o in entities["order_ids"])):
        problems.append("ENTITY_NOT_IN_EVIDENCE")
    if assessment["primary_issue"] == "insufficient_evidence" and (
            assessment["confidence"] > 0.5 or money["recommended_refund_brl"] > 0):
        problems.append("INSUFFICIENT_EVIDENCE_OVERCONFIDENT")
    if not 0 <= assessment["confidence"] <= 1:
        problems.append("CONFIDENCE_OUT_OF_RANGE")

    if problems:
        # Hạ cấp kết luận, không "sửa cho đẹp".
        assessment.update(case_status="needs_investigation",
                          confidence=min(assessment["confidence"], CONFIDENCE_DOWNGRADED))
        output["financial_resolution"].update(recommended_refund_brl=0, refund_lines=[])
        output["resolution_actions"] = ["ESCALATE_TO_MANUAL_REVIEW"]

    ctx.trace.emit(case_id=ctx.cid, event_type="verification_completed", actor=VERIFIER,
                   target=COORDINATOR, decision_code="PASS" if not problems else problems[0],
                   evidence_refs=output["evidence_refs"][:20])
    return output


# ---------------------------------------------------------------------------
# Tác dụng: COORDINATOR - điểm vào của workflow multi-agent L3A.
#   1. Giao Order agent tra đơn (LOOKUP_ORDER). Đơn không tồn tại ->
#      insufficient_evidence (trích ref found=false).
#   2. Đọc lời khách, giao agent chuyên trách:
#        refund_status -> Refund agent (không có lệnh hoàn -> Payment agent)
#        delivery      -> Shipment agent
#        payment / đơn canceled|unavailable -> Payment agent
#   3. Có data_conflict -> Policy agent xác nhận nguồn tin cậy (data_sources).
#   4. Policy agent xác nhận luật cho kết luận; thiếu luật -> hạ cấp.
#   5. Ghép output, giao Verifier kiểm rồi trả về.
#   Coordinator KHÔNG tự gọi tool.
# Đầu vào:
#   - case: dict input (case_id, referenced_order_ids, customer_message,
#     received_at, ...).
#   - gateway: ResilientGateway (idempotent, có retry).
#   - trace: TraceWriter.
# Đầu ra: dict output theo schema l3a-output-v2. GatewayError (nếu có) được
#   để lan ra ngoài cho CLI ghi fallback.
# ---------------------------------------------------------------------------
async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    ctx = CaseContext(case["case_id"], gateway, trace)
    order_ids = case.get("referenced_order_ids") or []
    order_id = order_ids[0] if order_ids else None

    # Bước 1: Order agent.
    ctx.assign(ORDER_AGENT, "LOOKUP_ORDER")
    order = await order_agent(ctx, order_id)

    if not order["found"]:
        finding = _finding(cause_code="ORDER_NOT_FOUND" if order_id else "NO_ORDER_REFERENCED")
    else:
        # Bước 2: chọn agent chuyên trách theo lời khách + trạng thái đơn.
        intent = _detect_intent(case.get("customer_message", ""))
        finding = None
        if intent == "refund_status":
            ctx.assign(REFUND_AGENT, "CHECK_REFUND_STATUS")
            finding = await refund_agent(ctx, order_id, case.get("received_at"))
        elif intent == "delivery" and order["status"] not in ("canceled", "unavailable"):
            ctx.assign(SHIPMENT_AGENT, "CHECK_DELIVERY")
            finding = await shipment_agent(ctx, order_id, order)
        if finding is None:
            ctx.assign(PAYMENT_AGENT, "CHECK_PAYMENTS")
            finding = await payment_agent(ctx, order_id, order)

        # Bước 3: xung đột nguồn -> hỏi policy data_sources.
        if finding["data_conflicts"]:
            ctx.assign(POLICY_AGENT, "RESOLVE_DATA_CONFLICT")
            if not await policy_agent(ctx, "data_sources", "delivery_date"):
                finding.update(case_status="needs_investigation",
                               confidence=CONFIDENCE_DOWNGRADED)

        # Bước 4: xác nhận luật nghiệp vụ cho kết luận.
        if finding["rule"] in POLICY_RULES:
            topic, rule_key = POLICY_RULES[finding["rule"]]
            ctx.assign(POLICY_AGENT, f"CONFIRM_{topic.upper()}_POLICY")
            if not await policy_agent(ctx, topic, rule_key):
                finding.update(case_status="needs_investigation",
                               confidence=CONFIDENCE_DOWNGRADED)

    # Bước 5: ghép output rồi giao Verifier kiểm.
    draft = _build_output(ctx, order_id, order, finding)
    ctx.assign(VERIFIER, "VERIFY_OUTPUT")
    return verifier(ctx, draft)
