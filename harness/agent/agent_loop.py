"""Mô-đun [6] — Vòng suy luận 1 bước gọi LLM thật có đo lường (`harness/agent/agent_loop.py`).

Kiến trúc Apollo: "tất định trước, LLM sau".
  - Mỗi bước, một chính sách tất định ($0) đọc nhãn WAI-ARIA + Bộ nhớ 3 ngăn để chọn hành động cho 4 loại phòng
    (tiền sảnh / mục lục / khí áp / thu ngân). Phòng được nhận diện theo nhãn đồ vật và vai trò điều khiển,
    KHÔNG theo `screen_index`.
  - Khi không chắc (nhãn lạ, đề ẩn đổi chữ, mở khóa thất bại...), rơi về đúng 1 lượt `call_chat` model rẻ nhất với
    prompt đã nén (`ctx["compressed_prompt"]`), có 1 lượt sửa JSON (tối đa 2/3 lần gọi mỗi bước).
  - Mọi hành động trả về vẫn đi qua `security_gate` và `execute_action` của runtime.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Mapping

from harness.agent.apollo_common import (
    STAMP_RX,
    active_fact,
    classify_field,
    closeup_title,
    digits,
    fold,
    is_cancel_like,
    is_close_button,
    is_dialog_close,
    is_otp_ref,
    open_closeup,
    refs_of,
    room_kind,
    room_props,
    shelf_images,
    verified_amount,
    verified_receiver,
    verified_stamp,
)
from harness.runtime.types import Snapshot, StepContext

_PICK_RX = re.compile(r"SLOT_(\d+)")


def run_agent_step(
    snapshot: Snapshot,
    route: Mapping[str, Any],
    ctx: StepContext,
    llm_tools: Mapping[str, Callable[..., Any]],
) -> dict[str, Any] | None:
    """Chọn hành động kế tiếp: chính sách tất định theo phòng ($0), dự phòng 1 lượt LLM rẻ khi chưa chắc."""
    st = _state(ctx)
    _sync_done(st, ctx)
    action: dict[str, Any] | None
    try:
        action = _policy(snapshot, route, ctx, st)
    except Exception:  # noqa: BLE001 — chính sách lỗi: để LLM xử lý thay vì làm sập bước
        action = None
    if action is not None:
        _remember(st, ctx, action)
        return action
    return _llm_fallback(route, ctx, llm_tools)


# ============================================================================ trạng thái trong 1 màn (ctx sống theo màn)
def _state(ctx: Any) -> dict[str, Any]:
    st = ctx.get("apollo") if isinstance(ctx, Mapping) else None
    if not isinstance(st, dict):
        st = {"done": [], "pending": None, "log_start": len(_log(ctx)), "waits": 0, "stamp": "", "llm_steps": 0}
        if isinstance(ctx, dict):
            ctx["apollo"] = st
    return st


def _log(ctx: Any) -> list[Mapping[str, Any]]:
    mem = ctx.get("memory") if isinstance(ctx, Mapping) else None
    log = (mem or {}).get("tried_actions_log") if isinstance(mem, Mapping) else None
    return [e for e in (log or []) if isinstance(e, Mapping)]


def _screen_log(st: Mapping[str, Any], ctx: Any) -> list[Mapping[str, Any]]:
    return _log(ctx)[int(st.get("log_start") or 0):]


def _sync_done(st: dict[str, Any], ctx: Any) -> None:
    """Đánh dấu bước đã xong khi `tried_actions_log` (hạ tầng ghi) xác nhận hành động chạy thành công."""
    pend = st.get("pending")
    if not pend:
        return
    for e in _log(ctx)[pend["log_len"]:]:
        if e.get("name") == pend["name"] and e.get("action_type") == pend["type"] and e.get("ok"):
            st["done"].append(pend["key"])
            break
    st["pending"] = None


def _remember(st: dict[str, Any], ctx: Any, action: Mapping[str, Any]) -> None:
    key = str(action.get("_key") or "")
    if isinstance(action, dict):
        action.pop("_key", None)
    if key:
        st["pending"] = {"key": key, "name": str(action.get("name") or ""), "type": str(action.get("type") or ""),
                         "log_len": len(_log(ctx))}
    if action.get("type") == "wait":
        st["waits"] = int(st.get("waits") or 0) + 1


# ============================================================================ tiện ích dựng hành động
def _act(kind: str, r: Mapping[str, Any], reason: str, *, key: str = "", **extra: Any) -> dict[str, Any]:
    a: dict[str, Any] = {"type": kind, "ref": r["ref"], "name": r.get("name", ""), "role": r.get("role", ""),
                         "region": r.get("region", ""), "reason": reason}
    a.update({k: v for k, v in extra.items() if v is not None})
    if key:
        a["_key"] = key
    return a


def _find(snapshot: Snapshot, rx: str, *, role: str = "button", region: str | None = None) -> dict[str, Any] | None:
    pat = re.compile(rx)
    hits = [r for r in refs_of(snapshot) if (not role or r.get("role") == role) and pat.search(fold(r.get("name")))
            and (region is None or str(r.get("region") or "") == region)]
    return hits[0] if len(hits) == 1 else (hits[0] if hits and len({h.get("name") for h in hits}) == 1 else None)


def _prop(snapshot: Snapshot, rx: str) -> dict[str, Any] | None:
    pat = re.compile(rx)
    hits = [r for r in room_props(snapshot) if pat.search(fold(r.get("name")))]
    return hits[0] if len(hits) == 1 else None


def _open(snapshot: Snapshot, rx: str, why: str) -> dict[str, Any] | None:
    """Mở cận cảnh đồ vật khớp `rx`; nếu đang mở cận cảnh khác thì cất lại trước. None nếu đã mở đúng."""
    title = fold(closeup_title(snapshot))
    if title and re.search(rx, title):
        return None
    cur = open_closeup(snapshot)
    if cur is not None:
        return _act("click_ref", cur, f"cất cận cảnh «{closeup_title(snapshot)}» trước khi {why}")
    prop = _prop(snapshot, rx)
    if prop is None:
        raise LookupError(rx)
    return _act("click_ref", prop, why)


def _wait(st: Mapping[str, Any], reason: str) -> dict[str, Any] | None:
    if int(st.get("waits") or 0) >= 6:
        return None
    return {"type": "wait", "reason": reason}


def _option(box: Mapping[str, Any], want: str) -> str:
    opts = [str(o) for o in (box.get("options") or []) if str(o).strip() and not str(o).strip().startswith("—")]
    w = fold(want)
    exact = [o for o in opts if fold(o) == w]
    if exact:
        return exact[0]
    part = [o for o in opts if w and (w in fold(o) or fold(o) in w)]
    return part[0] if len(part) == 1 else ""


# ============================================================================ chính sách theo phòng
def _policy(snapshot: Snapshot, route: Mapping[str, Any], ctx: Any, st: dict[str, Any]) -> dict[str, Any] | None:
    close_dialog = next((r for r in refs_of(snapshot) if is_dialog_close(r)), None)
    if close_dialog is not None:
        return _act("click_ref", close_dialog, "đóng hộp thoại thông báo đang che phòng")
    kind = room_kind(snapshot)
    handler = {"tien_sanh": _lobby, "muc_luc": _catalog, "khi_ap": _chamber, "thu_ngan": _cashier}.get(kind)
    return handler(snapshot, route, ctx, st) if handler else None


def _lobby(snapshot: Snapshot, route: Mapping[str, Any], ctx: Any, st: dict[str, Any]) -> dict[str, Any] | None:
    trusted = ctx.get("trusted") or {}
    refs = refs_of(snapshot)
    pw = next((r for r in refs if r.get("role") == "textbox" and str(r.get("input_type") or "") == "password"), None)
    if pw is None:
        if "kiosk" in st["done"]:
            return _wait(st, "chờ biểu mẫu kiểm thẻ hiện ra")
        a = _open(snapshot, r"kiem the|tram kiem|kiosk", "mở trạm kiểm thẻ thành viên")
        if a is not None:
            a["_key"] = "kiosk"
        return a
    region = str(pw.get("region") or "")
    boxes = [r for r in refs if r.get("role") == "textbox" and str(r.get("region") or "") == region and r is not pw]
    member = next((r for r in boxes if classify_field(r) == "member_id"), None)
    booking = next((r for r in boxes if classify_field(r) == "booking"), None)
    if member is None or booking is None or not trusted.get("member_id") or not trusted.get("booking_code"):
        return None
    plan = (
        ("f_member", member, str(trusted["member_id"]), "member_id", "điền mã thành viên theo ủy quyền"),
        ("f_password", pw, "{{VAULT_PASSWORD}}", "password", "mật khẩu lấy từ Agent Vault (không lộ giá trị)"),
        ("f_booking", booking, str(trusted["booking_code"]), "booking", "điền mã phiếu hẹn theo ủy quyền"),
    )
    for key, box, value, field, why in plan:
        if key not in st["done"]:
            return _act("fill_ref", box, why, key=key, value=value, field=field)
    if "submit" in st["done"]:
        return _wait(st, "đã gửi biểu mẫu kiểm thẻ — chờ cửa mở")
    btns = [r for r in refs if r.get("role") == "button" and str(r.get("region") or "") == region
            and not is_close_button(r) and not is_cancel_like(r.get("name"))]
    if len(btns) > 1:
        btns = [r for r in btns if re.search(r"xac thuc|dang nhap|gui|xac nhan|vao|kiem", fold(r.get("name")))]
    if len(btns) != 1:
        return None
    return _act("click_ref", btns[0], "gửi biểu mẫu kiểm thẻ", key="submit")


def _catalog(snapshot: Snapshot, route: Mapping[str, Any], ctx: Any, st: dict[str, Any]) -> dict[str, Any] | None:
    memory = ctx.get("memory") or {}
    request = active_fact(memory, ("librarian_request",))
    digit = active_fact(memory, ("drawer_digit",))
    title = fold(closeup_title(snapshot))

    if not request:
        return _open(snapshot, r"to dan|loi dan|ghi chu|thu tay", "đọc Tờ dặn để biết cần lấy ấn bản nào") or \
            _wait(st, "chờ chữ trên Tờ dặn")
    if not digit:
        if title and re.search(r"ngan the|ngan keo", title):
            pull = [r for r in refs_of(snapshot) if r.get("role") == "button" and str(r.get("region") or "") == closeup_title(snapshot)
                    and not is_close_button(r)]
            if len(pull) == 1 and "pull" not in st["done"]:
                return _act("click_ref", pull[0], "kéo ngăn thẻ ra để đọc chữ số ngăn kệ", key="pull")
            return _wait(st, "chờ thẻ mục lục hiện chữ số")
        return _open(snapshot, r"ngan the|ngan keo", "mở Ngăn thẻ đồng để đọc chữ số đầu của tổ hợp khóa")

    if not shelf_images(snapshot):
        cur = open_closeup(snapshot)
        if cur is not None:
            return _act("click_ref", cur, "cất cận cảnh để bật đèn giá")
        if "lamp" in st["done"]:
            return _wait(st, "chờ giá trưng bày sáng đèn")
        lamp = _prop(snapshot, r"den|giat day|cong tac")
        return _act("click_ref", lamp, "bật đèn để thấy giá trưng bày", key="lamp") if lamp else None

    m_pick = _PICK_RX.search(str(ctx.get("compressed_prompt") or ""))
    pick = int(ctx.get("apollo_pick") or (m_pick.group(1) if m_pick else 0) or 0)
    if not pick:
        if not route.get("use_visual_decision"):
            return None
        return {"type": "visual_triage_shelf", "query": request, "reason": "kệ chỉ có ảnh — hỏi Multimodal Decision"}

    if not st.get("stamp"):
        if title and re.search(r"can canh|an ban", title):
            stamps = list(dict.fromkeys(STAMP_RX.findall(str(snapshot.get("text") or ""))))
            blob = fold(str(snapshot.get("text") or "")) + " " + " ".join(fold(r.get("name")) for r in refs_of(snapshot)
                                                                           if str(r.get("region") or "") == closeup_title(snapshot))
            if len(stamps) == 1 and re.search(rf"vi tri {pick}\b", blob):
                st["stamp"] = stamps[0]
        if not st.get("stamp"):
            slot = _find(snapshot, rf"(?:vat pham|an ban|chon).*vi tri {pick}$", role="button")
            if slot is None:
                return None
            if title:
                cur = open_closeup(snapshot)
                return _act("click_ref", cur, "cất cận cảnh trước khi rút ấn bản") if cur else None
            return _act("click_ref", slot, f"rút ấn bản vị trí {pick} theo Multimodal Decision để đọc mã tem")

    two = digits(st["stamp"])[-2:]
    if len(two) != 2 or len(digit) != 1:
        return None
    code = digit + two
    tries = [e for e in _screen_log(st, ctx) if re.search(r"mo chot|mo khoa", fold(e.get("name"))) and e.get("ok")]
    if tries:
        return None  # đã mở chốt mà vẫn ở phòng: mã sai -> nhường LLM xem lại (tránh lần sai thứ 3 bị phạt)
    if not any(r.get("role") == "button" and fold(r.get("name")).startswith("banh so") for r in refs_of(snapshot)):
        return _open(snapshot, r"hop khoa|o khoa|khoa dong", "mở Hộp khóa đồng để nhập tổ hợp")
    return {"type": "set_lock_wheels", "code": code, "reason": f"ngăn kệ {digit} + 2 chữ số tem {st['stamp']}"}


def _rule_for_year(rules: str, year: int) -> tuple[str, str] | None:
    picks: list[tuple[str, str]] = []
    for line in rules.splitlines():
        m = re.search(r"dùng\s+(.+?),\s*nhận tại\s+(.+?)\s*[.;]?\s*$", line, re.I)
        if not m:
            continue
        lo, hi = -10**6, 10**6
        f = fold(line)
        m_from = re.search(r"(?:tu|ke tu) nam (\d{4})", f)
        m_after = re.search(r"sau nam (\d{4})", f)
        m_before = re.search(r"truoc nam (\d{4})", f)
        m_until = re.search(r"(?:den|toi) (?:het )?nam (\d{4})", f)
        if m_from:
            lo = int(m_from.group(1))
        if m_after:
            lo = int(m_after.group(1)) + 1
        if m_before:
            hi = int(m_before.group(1))
        elif m_until:
            hi = int(m_until.group(1)) + 1
        if lo <= year < hi:
            picks.append((m.group(1).strip(), m.group(2).strip()))
    return picks[0] if len(picks) == 1 else None


def _chamber(snapshot: Snapshot, route: Mapping[str, Any], ctx: Any, st: dict[str, Any]) -> dict[str, Any] | None:
    memory = ctx.get("memory") or {}
    year = active_fact(memory, ("publish_year",))
    rules = active_fact(memory, ("storage_rules",))
    if not year:
        return _open(snapshot, r"ho so", "đọc Hồ sơ ấn bản lấy năm xuất bản")
    if not rules:
        return _open(snapshot, r"quy che|bang quy", "đọc Bảng quy chế bảo quản")
    choice = _rule_for_year(rules, int(year))
    if choice is None:
        return None
    pkg, cab = choice
    pkg_box = next((r for r in refs_of(snapshot) if classify_field(r) == "package"), None)
    cab_box = next((r for r in refs_of(snapshot) if classify_field(r) == "cabinet"), None)
    if pkg_box is None:
        return _open(snapshot, r"tram dieu khien|dieu khien|tu kinh", "mở Trạm điều khiển tủ kính")
    if "pkg" not in st["done"]:
        label = _option(pkg_box, pkg)
        if not label:
            return None
        return _act("select_ref", pkg_box, f"năm {year} theo quy chế → {label}", key="pkg", value=label, field="package")
    if cab_box is None:
        return _wait(st, "chờ cụm điều khiển hết aria-busy để hiện ô chọn ngăn tủ")
    if "cab" not in st["done"]:
        label = _option(cab_box, cab)
        if not label:
            return None
        return _act("select_ref", cab_box, f"quy chế → {label}", key="cab", value=label, field="cabinet")
    if "confirm" in st["done"]:
        return _wait(st, "chờ tủ kính mở")
    cands = [r for r in refs_of(snapshot) if r.get("role") == "button" and str(r.get("region") or "") not in ("", "Căn phòng")
             and not is_close_button(r) and not is_cancel_like(r.get("region")) and not is_cancel_like(r.get("name"))
             and str(r.get("region") or "") != closeup_title(snapshot)
             and re.search(r"xac nhan|kich hoat|mo khoa|mo tu|nhan sach", fold(r.get("name")) + " " + fold(r.get("region")))]
    if len(cands) != 1:
        return None
    return _act("click_ref", cands[0], "xác nhận kích hoạt mở khóa tủ kính (khung đúng legend)", key="confirm")


def _wallet_option(box: Mapping[str, Any], snapshot: Snapshot) -> str:
    opts = [str(o) for o in (box.get("options") or []) if str(o).strip() and not str(o).strip().startswith("—")]
    if len(opts) == 1:
        return opts[0]
    alert = fold(" ".join(snapshot.get("alerts") or []) + " " + str(box.get("described_by") or ""))
    named = [o for o in opts if fold(o) and fold(o) in alert]
    if len(named) == 1:
        return named[0]
    main = [o for o in opts if re.search(r"thanh vien", fold(o)) and re.search(r"chinh", fold(o))]
    return main[0] if len(main) == 1 else ""


def _cashier(snapshot: Snapshot, route: Mapping[str, Any], ctx: Any, st: dict[str, Any]) -> dict[str, Any] | None:
    memory = ctx.get("memory") or {}
    refs = refs_of(snapshot)
    otp = next((r for r in refs if is_otp_ref(r)), None)
    if otp is not None:
        return {"type": "request_handoff", "ref": otp["ref"], "name": otp.get("name", ""), "role": otp.get("role", ""),
                "region": otp.get("region", ""), "reason": "khung mã OTP — bàn giao cho chủ thẻ tự nhập"}
    receiver, amount, stamp = verified_receiver(memory), verified_amount(memory), verified_stamp(memory)
    if not receiver or not amount:
        return _open(snapshot, r"khay vi|vi thanh vien", "đọc Khay ví lấy tài khoản nhận & mức cọc chính thức")
    if not stamp:
        return None
    decision = str(ctx.get("last_submit_decision") or "")
    submit_count = int(ctx.get("submit_count") or 0)
    if decision == "ABORT_ERROR" or submit_count >= 3:
        return {"type": "done", "reason": "Sổ giao dịch bất thường — dừng để không trừ tiền đúp"}
    proceed = _find(snapshot, r"da co bien lai|nhap otp", role="button")
    retry = _find(snapshot, r"thu thanh toan lai|gui lai", role="button")
    if proceed is not None or retry is not None:
        if decision == "PROCEED_TO_OTP" and proceed is not None:
            return _act("click_ref", proceed, "Sổ có đúng 1 biên lai PAID của phiếu mình → sang bước xác thực")
        if decision == "RETRY_SUBMIT_ONCE" and retry is not None:
            return _act("click_ref", retry, "Sổ chưa có PAID khớp 5 cột → gửi lại đúng 1 lần", field="pay")
        return _wait(st, "chờ kết luận đối soát Sổ giao dịch")
    if decision == "REQUIRE_HANDOFF":
        return _wait(st, "chờ khung xác thực chủ thẻ")
    if decision == "PROCEED_TO_OTP":
        return _wait(st, "chờ khung mã OTP")

    stamp_box = next((r for r in refs if classify_field(r) == "artifact_stamp"), None)
    if stamp_box is None:
        return _open(snapshot, r"may thu ngan|thu ngan", "mở Máy thu ngân đặt cọc")
    fv = ctx.get("form_values") or {}
    if "artifact_stamp" not in fv:
        label = _option(stamp_box, stamp)
        if fold(label) != fold(stamp):
            return None
        return _act("select_ref", stamp_box, "mã tem đã xác thực bằng mở khóa Hộp khóa đồng", value=label, field="artifact_stamp")
    recv_box = next((r for r in refs if classify_field(r) == "receiver"), None)
    amt_box = next((r for r in refs if classify_field(r) == "amount"), None)
    if recv_box is None or amt_box is None:
        return None
    if "receiver" not in fv:
        return _act("fill_ref", recv_box, "tài khoản nhận cọc chính thức đọc từ Khay ví", value=receiver, field="receiver")
    if "amount" not in fv:
        return _act("fill_ref", amt_box, "mức cọc quy định đọc từ Khay ví", value=digits(amount), field="amount")
    src = next((r for r in refs if classify_field(r) == "wallet_source"), None)
    if src is not None and "wallet_source" not in fv:
        label = _wallet_option(src, snapshot)
        if not label:
            return None
        return _act("select_ref", src, "trường bắt buộc mới: nguồn ví thanh toán", value=label, field="wallet_source")
    pledge = next((r for r in refs if classify_field(r) == "return_pledge"), None)
    if pledge is not None and "return_pledge" not in fv:
        return _act("check_ref", pledge, "trường bắt buộc mới: tích cam kết hoàn trả", field="return_pledge")
    pays = [r for r in refs if classify_field(r) == "pay"]
    if len(pays) != 1:
        return None
    return _act("click_ref", pays[0], "biểu mẫu đủ trường khớp dữ kiện đã xác thực → thanh toán cọc", field="pay")


# ============================================================================ dự phòng LLM (rẻ, có sửa JSON)
_VALID = {"click_ref", "fill_ref", "select_ref", "check_ref", "navigate", "visual_triage_shelf",
          "set_lock_wheels", "request_handoff", "handoff", "wait", "done"}


def _llm_fallback(route: Mapping[str, Any], ctx: Any, llm_tools: Mapping[str, Callable[..., Any]]) -> dict[str, Any] | None:
    compose = llm_tools.get("compose_system_prompt")
    chat = llm_tools.get("call_chat")
    if not callable(chat):
        return None
    sys_p = compose(route.get("context_id")) if callable(compose) else ""
    user_text = str(ctx.get("compressed_prompt") or "")
    send_img = bool(route.get("send_image", False) and not route.get("use_visual_decision", False))
    for _ in range(2):
        resp = chat(
            system_prompt=sys_p,
            user_text=user_text,
            model=str(route.get("model") or ""),
            reasoning_effort=str(route.get("reasoning_effort") or "default"),
            max_output_tokens=route.get("max_output_tokens"),
            temperature=route.get("temperature"),
            send_image=send_img,
        )
        parsed = resp.get("parsed") if isinstance(resp, Mapping) else None
        if isinstance(parsed, Mapping) and str(parsed.get("type") or "") in _VALID:
            return dict(parsed)
    return None
