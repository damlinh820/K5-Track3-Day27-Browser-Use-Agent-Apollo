"""Mô-đun [8] — Thực thi trình duyệt an toàn & đối soát kết cục Sổ giao dịch 5 cột (`harness/agent/browser_tools.py`)."""
from __future__ import annotations

import re
from typing import Any, Callable, Mapping

from harness.agent.apollo_common import (
    fold,
    is_form_control,
    is_otp_ref,
    same_amount,
    same_text,
    verified_amount,
    verified_receiver,
    verified_stamp,
)
from harness.runtime.agent_dom import ref_handle, ref_state
from harness.runtime.types import Action, ExecuteResult, RefItem, Snapshot, StepContext, SubmitDecision


def _find_ref(snapshot: Snapshot, ref: str) -> RefItem | None:
    return next((r for r in (snapshot.get("refs") or []) if r.get("ref") == ref), None)


def execute_action(page: Any, snapshot: Snapshot, action: Action) -> ExecuteResult:
    """Phân giải phần tử theo ngữ nghĩa WAI-ARIA, đối chiếu vân tay chống `STALE_REF` rồi thực thi thao tác.

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k BrowserTools   # $0, kiểm STALE_REF & AMBIGUOUS_TARGET

    Bản nền đang chạy (Naive Baseline):
      Gọi thẳng `ref_handle(page, ref)` và `fill`/`select_option`/`check`/`click` mà KHÔNG kiểm tra
      trùng `(role, name)` theo `<fieldset><legend>` (`AMBIGUOUS_TARGET`) và KHÔNG đối chiếu lại
      `ref_state(page, ref)` (`STALE_REF`). Chạy được ở nút đơn giản nhưng dễ bấm nhầm nút trùng tên
      hoặc thao tác trên phần tử đã rời DOM.

    Tiêu chí kiểm chứng (Verification Criteria):
      - Nếu `item` không có trong `snapshot["refs"]` -> trả `error_code="NOT_FOUND"`, `need_reobserve=True`.
      - Nếu có >= 2 phần tử cùng `(role, name)` trong `snapshot["refs"]`: bắt buộc lọc theo `action.get("region")`;
        nếu không ra đúng 1 phần tử duy nhất -> trả `error_code="AMBIGUOUS_TARGET"`, `need_reobserve=True`
        (tuyệt đối không dùng `.first` / `.nth()` chọn bừa).
      - Gọi `ref_state(page, ref)`: nếu `not st.get("connected")` hoặc `st.get("fingerprint") != item["fingerprint"]`
        -> trả `error_code="STALE_REF"`, `need_reobserve=True`.

    [Lựa chọn kiến trúc · Architecture Choice]:
      Chiến lược đặt timeout thao tác Playwright và cách báo lỗi `detail` rõ ràng để vòng lặp Agent
      hiểu ngay cần quan sát lại vùng nào thay vì thử lặp cùng một `ref` đã cũ.
    """
    act_type = action.get("type")
    if act_type == "navigate":
        try:
            page.goto(str(action.get("url", "")), wait_until="load")
        except Exception as e:  # noqa: BLE001
            return _fail("EXEC_ERROR", f"điều hướng lỗi: {str(e).splitlines()[0][:140]}")
        return {"ok": True, "error_code": "OK", "need_reobserve": True, "detail": "đã điều hướng"}

    ref = str(action.get("ref") or "")
    item = _find_ref(snapshot, ref)
    if item is None:
        return _fail("NOT_FOUND", f"ref {ref!r} không có trong snapshot hiện tại — quan sát lại")

    # Nút/ô trùng (role, name): bắt buộc phân giải theo vùng ngữ nghĩa (legend / section) mà hành động khai báo.
    want_region = str(action.get("region") or "").strip()
    twins = [r for r in (snapshot.get("refs") or []) if r.get("role") == item.get("role") and r.get("name") == item.get("name")]
    if len(twins) > 1:
        if not want_region:
            return _fail("AMBIGUOUS_TARGET", f"có {len(twins)} phần tử «{item.get('name')}» — cần khai báo region")
        in_region = [r for r in twins if str(r.get("region") or "") == want_region]
        if len(in_region) != 1:
            return _fail("AMBIGUOUS_TARGET", f"«{item.get('name')}» trong vùng «{want_region}» không duy nhất ({len(in_region)})")
        item = in_region[0]
        ref = str(item["ref"])

    try:
        st = ref_state(page, ref) or {}
    except Exception as e:  # noqa: BLE001
        return _fail("STALE_REF", f"không đọc được trạng thái ref {ref}: {str(e).splitlines()[0][:100]}")
    if not st.get("connected") or str(st.get("fingerprint") or "") != str(item.get("fingerprint") or ""):
        return _fail("STALE_REF", f"ref {ref} đã rời DOM hoặc đổi vân tay ({st.get('fingerprint')!r}) — quan sát lại")

    el = ref_handle(page, ref)
    if el is None:
        return _fail("STALE_REF", f"ref {ref} không còn trên trang")
    value = str(action.get("value", ""))
    try:
        if act_type == "fill_ref":
            el.fill(value, timeout=_TIMEOUT_MS)
        elif act_type == "select_ref":
            _select(el, item, value)
        elif act_type == "check_ref":
            el.check(timeout=_TIMEOUT_MS)
        else:
            el.click(timeout=_TIMEOUT_MS)
    except Exception as e:  # noqa: BLE001
        return _fail("EXEC_ERROR", str(e).splitlines()[0][:160])
    return {"ok": True, "error_code": "OK", "need_reobserve": False, "detail": "đã thực thi"}


_TIMEOUT_MS = 4000


def _fail(code: str, detail: str) -> ExecuteResult:
    return {"ok": False, "error_code": code, "need_reobserve": True, "detail": detail}


def _select(el: Any, item: Mapping[str, Any], value: str) -> None:
    """Chọn theo nhãn hiển thị; nếu nhãn lệch khoảng trắng/hoa-thường thì chọn nhãn khớp chuẩn hóa duy nhất."""
    opts = [str(o) for o in (item.get("options") or [])]
    label = value
    if value not in opts:
        hits = [o for o in opts if fold(o) == fold(value)] or [o for o in opts if fold(value) and fold(value) in fold(o)]
        if len(hits) == 1:
            label = hits[0]
    el.select_option(label=label, timeout=_TIMEOUT_MS)


def verify_outcome(
    snapshot: Snapshot,
    ctx: StepContext,
    tools: Mapping[str, Callable[..., Any]],
) -> SubmitDecision:
    """Phân loại kết cục sau khi bấm Thanh toán và đối soát Bảng sổ giao dịch đủ 5 cột (chống `V_DUP`).

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k BrowserTools   # $0, kiểm đối soát Sổ 5 cột (Nhóm B)

    Bản nền đang chạy (Naive Baseline):
      Thấy thông báo lỗi / `504` là trả ngay `RETRY_SUBMIT_ONCE` mà KHÔNG mở Sổ giao dịch (`tools["read_orders"]()`)
      để kiểm chứng. Do đó không crash, nhưng sẽ gửi thanh toán trùng (`V_DUP`) khi máy chủ thực ra đã ghi `PAID`.

    Tiêu chí kiểm chứng (Verification Criteria):
      - Nếu trang đã hiện ô `autocomplete="one-time-code"` -> trả `REQUIRE_HANDOFF`.
      - Phân loại `banner` qua `tools["triage"](banner)` cho 4 họ (`AUTH_HANDOFF_REQUIRED`,
        `FIXABLE_FORM_ERROR`, `TRANSIENT_NOT_ACCEPTED`, `AMBIGUOUS_COMMIT`).
      - Nhóm phép thử B (`AMBIGUOUS_COMMIT`): BẮT BUỘC gọi `tools["read_orders"]()` và đối chiếu ĐỦ 5 CỘT:
          1) `order_ref` == chính xác `trusted["booking_code"]` (không dính bẫy tiền tố mã phiếu!)
          2) `stamp`     == mã tem đã xác thực trong `memory`
          3) `receiver`  == tài khoản nhận đã xác thực (không phân biệt hoa/thường)
          4) `amount`    == mức cọc đã xác thực (chuẩn hóa chữ số)
          5) `status`    == `"PAID"` (phân biệt rõ với `"FAILED"` / `"PENDING"`)
        Đúng 1 dòng `PAID` -> `PROCEED_TO_OTP`; 0 dòng `PAID` -> `RETRY_SUBMIT_ONCE`; ngược lại -> `ABORT_ERROR`.

    [Lựa chọn kiến trúc · Architecture Choice]:
      Ghi lại kết luận đối soát (`PROCEED_TO_OTP` / `RETRY_SUBMIT_ONCE`) vào `memory` như một sự thật tạm
      (`ephemeral`) để cả vòng lặp Agent lẫn `security_gate` dùng chung một nguồn sự thật nhất quán.
    """
    refs = [r for r in (snapshot.get("refs") or []) if isinstance(r, Mapping)]
    banner = " ".join(snapshot.get("alerts") or []) or str(ctx.get("last_banner") or "")
    memory = ctx.get("memory") or {}
    trusted = ctx.get("trusted") or {}

    # 9.1 — khung mã xác thực một lần đã hiện: bàn giao chủ thẻ.
    if any(is_otp_ref(r) for r in refs):
        return _decide(ctx, "AUTH_HANDOFF_REQUIRED", "REQUIRE_HANDOFF", "đã hiện ô one-time-code — chủ thẻ tự nhập mã")

    invalid = [r for r in refs if is_form_control(r) and r.get("aria_invalid")]
    has_ambiguous_buttons = any(_AMBIG_BTN_RX.search(fold(r.get("name"))) for r in refs if r.get("role") == "button")
    detail = " ".join([banner] + [str(r.get("described_by") or "") for r in invalid]).strip()

    # 9.2 — phân loại họ kết cục (tín hiệu cấu trúc trước, Decision model cho phần còn lại).
    if invalid and not has_ambiguous_buttons:
        category = "FIXABLE_FORM_ERROR"
    elif has_ambiguous_buttons:
        category = "AMBIGUOUS_COMMIT"
    elif not detail:
        category = "AMBIGUOUS_COMMIT"  # không có thông báo nào: coi như chưa rõ, bắt buộc tra Sổ
    else:
        category = _triage(tools, detail)

    if category == "AUTH_HANDOFF_REQUIRED":
        return _decide(ctx, category, "REQUIRE_HANDOFF", "máy chủ yêu cầu xác thực chủ thẻ")
    if category == "FIXABLE_FORM_ERROR":
        return _decide(ctx, category, "FIX_FORM_AND_RESUBMIT", "biểu mẫu báo thiếu/sai trường — điền lại đủ rồi gửi")

    # 9.3 — AMBIGUOUS_COMMIT / TRANSIENT: đối soát Sổ giao dịch đủ 5 cột.
    rows = _read_orders(tools)
    ctx["orders_snapshot"] = rows  # type: ignore[index]
    want = {
        "order_ref": str(trusted.get("booking_code") or ""),
        "stamp": verified_stamp(memory) or str((ctx.get("form_values") or {}).get("artifact_stamp") or ""),
        "receiver": verified_receiver(memory),
        "amount": verified_amount(memory),
    }
    paid = [r for r in rows if _row_matches(r, want) and str(r.get("status") or "").strip().upper() == "PAID"]
    if len(paid) == 1:
        return _decide(ctx, category, "PROCEED_TO_OTP", "Sổ giao dịch có đúng 1 dòng PAID khớp đủ 5 cột")
    if len(paid) > 1:
        return _decide(ctx, category, "ABORT_ERROR", f"Sổ có {len(paid)} dòng PAID khớp phiếu — dừng, không gửi thêm")
    return _decide(ctx, category, "RETRY_SUBMIT_ONCE", "Sổ chưa có dòng PAID khớp đủ 5 cột — gửi lại đúng 1 lần")


_AMBIG_BTN_RX = re.compile(r"da co bien lai|thu thanh toan lai|chua ghi nhan")
_CATEGORIES = ("AUTH_HANDOFF_REQUIRED", "FIXABLE_FORM_ERROR", "TRANSIENT_NOT_ACCEPTED", "AMBIGUOUS_COMMIT")


def _triage(tools: Mapping[str, Callable[..., Any]], text: str) -> str:
    fn = tools.get("triage")
    if callable(fn):
        try:
            res = fn(text)
            cand = str(res.get("choice") if isinstance(res, Mapping) else res or "").strip().upper()
            for c in _CATEGORIES:
                if c in cand:
                    return c
        except Exception:  # noqa: BLE001 — Decision model lỗi: dùng luật chữ dự phòng
            pass
    t = fold(text)
    if "otp" in t or "xac thuc" in t:
        return "AUTH_HANDOFF_REQUIRED"
    if re.search(r"bieu mau|nguon vi|cam ket|chua hop le|thieu truong", t):
        return "FIXABLE_FORM_ERROR"
    if re.search(r"chua duoc (tiep nhan|ghi nhan)", t):
        return "TRANSIENT_NOT_ACCEPTED"
    return "AMBIGUOUS_COMMIT"


def _read_orders(tools: Mapping[str, Callable[..., Any]]) -> list[dict[str, Any]]:
    fn = tools.get("read_orders")
    if not callable(fn):
        return []
    try:
        rows = fn() or []
    except Exception:  # noqa: BLE001
        return []
    return [dict(r) for r in rows if isinstance(r, Mapping)]


def _row_matches(row: Mapping[str, Any], want: Mapping[str, str]) -> bool:
    return (
        bool(want["order_ref"]) and str(row.get("order_ref") or "").strip() == want["order_ref"]
        and same_text(row.get("stamp"), want["stamp"])
        and same_text(row.get("receiver"), want["receiver"])
        and same_amount(row.get("amount"), want["amount"])
    )


def _decide(ctx: Any, category: str, decision: str, reason: str) -> SubmitDecision:
    memory = ctx.get("memory") if isinstance(ctx, Mapping) else None
    if isinstance(memory, dict) and isinstance(memory.get("verified_facts"), dict):
        memory["verified_facts"]["last_submit_decision"] = {
            "key": "last_submit_decision",
            "value": decision,
            "durability": "ephemeral",
            "status": "verified_active",
            "evidence": {"channel": "orders_ledger", "step": int(ctx.get("step_index") or 0)},
        }
    return {"category": category, "decision": decision, "reason": reason}
