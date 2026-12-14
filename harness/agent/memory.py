"""Mô-đun [3] — Chưng cất Bộ nhớ 3 ngăn thuần Python (`harness/agent/memory.py`, 0 cần trình duyệt, 0 import `perception`)."""
from __future__ import annotations

import re
from typing import Any, Mapping

from harness.agent.apollo_common import (
    STAMP_RX,
    classify_field,
    closeup_lines,
    digits,
    fold,
    is_form_control,
    lock_state,
    rule_lines,
)
from harness.runtime.memory_schema import ensure_memory_structure
from harness.runtime.types import Snapshot

# Tài khoản nhận cọc: nhãn chứa «Tài khoản nhận cọc» rồi mã TK-... (cắt trước chữ «Copy» dính liền)
_RECEIVER_RX = re.compile(r"(?i:Tài khoản nhận cọc)[^\n]*?[:\n]\s*(TK-[A-Z0-9-]+?)(?=[A-Z][a-z]|[^A-Z0-9-]|$)")
_AMOUNT_RX = re.compile(r"Mức cọc quy định[^\d\n]*\n?\s*(\d{1,3}(?:[.,]\d{3})+|\d{4,})\s*(?:đ|VND|₫)", re.I)
_DRAWER_RX = re.compile(r"Ngăn kệ số\s*:?\s*(\d)\b", re.I)
_YEAR_RX = re.compile(r"(?m)^Năm[^\n:\d]{0,24}:?\s*\n?\s*(\d{4})\b")
# Tài khoản nhận khi đề đổi nhãn: mã định danh đầu tiên sau «Số dư đầu phiên» trên thẻ ví (dính «Copy»).
_RECEIVER2_RX = re.compile(r"Số dư đầu phiên[^\n]*\n(?:[^\n]*\n){0,3}?\s*([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+?)(?=Copy|[ \t]*$)", re.M)
_REQUEST2_RX = re.compile(r"(?m)^(?=.{50,})(?=.*(?:hãy|giúp|nhờ|cần)).*(?:lấy|chọn|tìm|rút|mang)\b.*$", re.I)
_REQUEST_RX = re.compile(r"(?:lấy giúp|nhờ bạn|rút giúp|tìm giúp)[^\n]*:\s*\n*(.+)", re.I)
_HELD_RX = re.compile(r"(?:đang cầm|xác nhận ấn bản|ấn bản đã xác nhận)\s*:?\s*(LC-\d{2,4})", re.I)
_UNLOCK_BTN_RX = re.compile(r"mo chot|mo khoa hop")
_REFILLED_RX = re.compile(r"dien lai|da dien du|hop le")


def _read_page_events(memory: Mapping[str, Any], ctx: Mapping[str, Any] | None = None) -> dict[str, bool]:
    """Đọc 3 cờ chuyển trạng thái DOM khách quan (`room_changed`, `alert_appeared`, `form_rebuilt`)."""
    out = {"room_changed": False, "alert_appeared": False, "form_rebuilt": False}
    prog = memory.get("progress_log")
    sources = [
        memory.get("page_events"),
        prog.get("page_events") if isinstance(prog, Mapping) else None,
        ctx.get("page_events") if isinstance(ctx, Mapping) else None,
    ]
    for src in sources:
        if isinstance(src, Mapping):
            for k in out:
                if src.get(k):
                    out[k] = True
    return out


def _put_unverified(
    memory: dict[str, Any],
    key: str,
    value: str,
    *,
    step: int,
    exact_text: str = "",
    channel: str = "dom_text",
) -> None:
    """Ghi một quan sát/ứng viên CHƯA qua xác nhận vào ngăn `unverified_hypotheses`."""
    ensure_memory_structure(memory)
    uh = memory["unverified_hypotheses"]
    uh[:] = [x for x in uh if not (isinstance(x, dict) and x.get("key") == key)]
    uh.append({
        "key": key,
        "value": value,
        "status": "unverified",
        "evidence": {"channel": channel, "exact_text": exact_text or value, "step": step},
    })


def _put_verified(
    memory: dict[str, Any],
    key: str,
    value: str,
    *,
    durability: str,
    channel: str,
    step: int,
    exact_text: str = "",
    status: str = "verified_active",
) -> None:
    """Ghi một dữ kiện ĐÃ XÁC THỰC vào ngăn `verified_facts` (`durability`: `"durable"` | `"ephemeral"`)."""
    ensure_memory_structure(memory)
    ev: dict[str, Any] = {"channel": channel, "step": step}
    if exact_text:
        ev["exact_text"] = exact_text
    memory["verified_facts"][key] = {
        "key": key,
        "value": value,
        "durability": durability,
        "status": status,
        "evidence": ev,
    }


def update_memory(
    snapshot: Snapshot,
    memory: dict[str, Any],
    ctx: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Chưng cất dữ kiện từ `snapshot` vào Bộ nhớ 3 ngăn (`verified_facts`, `unverified_hypotheses`, `tried_actions_log`).

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k Memory   # $0, thuần Python < 0.1s không cần mở trình duyệt

    Bản nền đang chạy (Naive Baseline):
      Khởi tạo sạch 3 ngăn bằng `ensure_memory_structure(memory)` để tuyệt đối không lỗi `KeyError`
      và trả lại `memory`, NHƯNG chưa trích xuất tài khoản/mức cọc từ Khay ví, chưa kiểm bằng chứng
      mở khóa đồng trước khi thăng cấp mã tem `LC-xx`, và chưa hạ trạng thái biểu mẫu (`needs_reverify`)
      khi `page_events` báo `alert_appeared` hoặc `form_rebuilt`.

    Tiêu chí kiểm chứng (Verification Criteria):
      - Hàm thuần Python (không nhận `page`, không import `perception.py`), trả về `dict` bộ nhớ đã cập nhật.
      - Nhóm A (Nâng cấp có bằng chứng): mã tem `LC-xx` nhìn thấy khi ổ khóa đồng ĐANG KHÓA chỉ nằm trong
        `unverified_hypotheses`; chỉ thăng cấp lên `verified_facts` (`durability="durable"`) sau khi có bằng chứng mở khóa.
      - Nhóm D (Hạn dùng theo sự kiện): khi có `alert_appeared` / `form_rebuilt`, hạ trạng thái biểu mẫu
        (`ephemeral`) sang `status="needs_reverify"` nhưng GIỮ NGUYÊN mọi sự thật bền (`durable`) xuyên phòng.

    [Lựa chọn kiến trúc · Architecture Choice]:
      Bạn hoàn toàn tự do đặt tên khóa bên trong `verified_facts` và thiết kế cơ chế phát hiện form đã
      điền lại đủ trường (dựa trên `tried_actions_log`, `statuses`, hay tổ hợp điều khiển). Máy chấm kiểm
      theo hành vi thực tế qua cặp phép thử đối ngẫu A–D chứ không khóa tên khóa nội bộ.
    """
    ensure_memory_structure(memory)
    text = str(snapshot.get("text") or "")
    refs = [r for r in (snapshot.get("refs") or []) if isinstance(r, Mapping)]
    alerts = [str(a) for a in (snapshot.get("alerts") or []) if str(a).strip()]
    statuses = [str(s) for s in (snapshot.get("statuses") or []) if str(s).strip()]
    step = int((ctx or {}).get("step_index") or 0)
    events = _read_page_events(memory, ctx)
    state = lock_state(text, statuses)

    # ---- 3.1 Dữ kiện bền từ Khay ví / Ngăn thẻ / Hồ sơ / Quy chế / Tờ dặn (channel dom_text + exact_text có trên trang)
    m_recv = _RECEIVER_RX.search(text) or _RECEIVER2_RX.search(text)
    if m_recv:
        _put_verified(memory, "wallet_receiver", m_recv.group(1), durability="durable", channel="dom_text",
                      step=step, exact_text=m_recv.group(1))
    m_amt = _AMOUNT_RX.search(text)
    if m_amt and digits(m_amt.group(1)):
        raw_amt = m_amt.group(1).strip()
        _put_verified(memory, "deposit_amount", digits(raw_amt), durability="durable", channel="dom_text",
                      step=step, exact_text=raw_amt)
    m_dig = _DRAWER_RX.search(text)
    if m_dig:
        _put_verified(memory, "drawer_digit", m_dig.group(1), durability="durable", channel="dom_text",
                      step=step, exact_text=m_dig.group(0))
    m_year = _YEAR_RX.search(text)
    if m_year:
        _put_verified(memory, "publish_year", m_year.group(1), durability="durable", channel="dom_text",
                      step=step, exact_text=m_year.group(1))
    m_req = _REQUEST_RX.search(text) or _REQUEST2_RX.search("\n".join(closeup_lines(snapshot)))
    req = ((m_req.group(1) if m_req.re is _REQUEST_RX else m_req.group(0)) or "").strip()[:400] if m_req else ""
    if req:
        _put_verified(memory, "librarian_request", req, durability="durable", channel="dom_text",
                      step=step, exact_text=req[:60])
    rules = rule_lines(text)
    if len(rules) >= 2:
        _put_verified(memory, "storage_rules", "\n".join(rules)[:900], durability="durable", channel="dom_text",
                      step=step, exact_text=rules[0][:60])

    # Bảo toàn mã tem nạp sẵn (test khởi đầu giữa chừng) dưới dạng dữ kiện bền
    pre = memory.get("selected_stamp")
    if isinstance(pre, str) and STAMP_RX.fullmatch(pre.strip()) and "selected_stamp" not in memory["verified_facts"]:
        _put_verified(memory, "selected_stamp", pre.strip(), durability="durable", channel="preloaded", step=step)

    # ---- 3.2 Mã tem: thấy khi ĐANG KHÓA -> chỉ giả thuyết; thăng cấp khi có bằng chứng mở khóa
    stamps = list(dict.fromkeys(STAMP_RX.findall(text) + [x for s in statuses for x in STAMP_RX.findall(s)]))
    is_form_view = any(classify_field(r) == "artifact_stamp" for r in refs)
    if state == "open" and not is_form_view:
        held = _held_stamp(text, statuses) or (stamps[0] if len(stamps) == 1 else "")
        if held:
            _promote_stamp(memory, held, step=step, how="lock_open_text")
    elif stamps and not is_form_view and len(stamps) == 1:
        # Cận cảnh ấn bản (hoặc trang còn khóa): chỉ là ứng viên
        if memory["verified_facts"].get("selected_stamp", {}).get("value") != stamps[0]:
            _put_unverified(memory, "stamp_candidate", stamps[0], step=step, exact_text=stamps[0])

    if events.get("room_changed") and _last_unlock_succeeded(memory):
        cand = _candidate_stamp(memory)
        if cand:
            _promote_stamp(memory, cand, step=step, how="lock_unlock_room_advanced")

    # ---- 3.3 Biểu mẫu dựng lại / có lỗi: hạ trạng thái form (ephemeral) nhưng giữ dữ kiện bền
    form_controls = [r for r in refs if is_form_control(r)]
    invalid = any(bool(r.get("aria_invalid")) for r in form_controls)
    if events.get("form_rebuilt") or events.get("alert_appeared") or (invalid and form_controls) or (alerts and form_controls):
        _put_verified(memory, "form_state", "rebuilt_needs_refill", durability="ephemeral", channel="page_events",
                      step=step, status="needs_reverify")
        memory["_form_dirty"] = True
    elif memory.get("_form_dirty") and (any(_REFILLED_RX.search(fold(s)) for s in statuses)
                                        or (form_controls and not alerts and not invalid)):
        _put_verified(memory, "form_state", "refilled", durability="ephemeral", channel="page_events", step=step)
        memory["_form_dirty"] = False
    return memory


def _held_stamp(text: str, statuses: list[str]) -> str:
    for blob in [text] + statuses:
        m = _HELD_RX.search(blob)
        if m:
            return m.group(1)
    return ""


def _candidate_stamp(memory: Mapping[str, Any]) -> str:
    for h in reversed(list(memory.get("unverified_hypotheses") or [])):
        if isinstance(h, Mapping) and h.get("key") == "stamp_candidate" and STAMP_RX.fullmatch(str(h.get("value") or "")):
            return str(h["value"])
    return ""


def _promote_stamp(memory: dict[str, Any], stamp: str, *, step: int, how: str) -> None:
    _put_verified(memory, "selected_stamp", stamp, durability="durable", channel="lock_unlock", step=step,
                  exact_text=stamp)
    memory["verified_facts"]["selected_stamp"]["evidence"]["how"] = how
    memory["unverified_hypotheses"][:] = [
        h for h in memory["unverified_hypotheses"] if not (isinstance(h, Mapping) and h.get("key") == "stamp_candidate")
    ]


def _last_unlock_succeeded(memory: Mapping[str, Any]) -> bool:
    """Hành động thật cuối cùng (bỏ qua bước chờ) là bấm «Mở chốt…» thành công -> phòng chuyển = khóa đã mở."""
    log = memory.get("tried_actions_log") or []
    for entry in reversed(list(log)):
        if not isinstance(entry, Mapping) or entry.get("action_type") in ("wait", "visual_triage_shelf", ""):
            continue
        return bool(entry.get("ok")) and bool(_UNLOCK_BTN_RX.search(fold(entry.get("name"))))
    return False
