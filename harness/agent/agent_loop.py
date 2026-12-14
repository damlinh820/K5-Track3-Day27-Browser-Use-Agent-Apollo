"""Mô-đun [6] — Vòng suy luận 1 bước gọi LLM thật có đo lường (`harness/agent/agent_loop.py`).

Kiến trúc Apollo: "tất định trước, LLM sau".
  - Mỗi bước, một chính sách tất định ($0) đọc tín hiệu CẤU TRÚC của trang (ô mật khẩu, bánh số, ô chọn có mã tem,
    dòng quy chế «dùng … nhận tại …», thẻ ví…) để nhận ra 4 loại phòng — KHÔNG theo tên đồ vật hay `screen_index`,
    nên đề ẩn đổi tên phòng/đồ vật/nhãn vẫn chạy được.
  - Đồ vật chưa biết vai trò thì tự mở lần lượt (khám phá) và ghi nhớ «đồ vật nào chứa tín hiệu gì».
  - Quy chế bảo quản theo năm thì so khoảng năm ($0); trục khác (chất liệu giấy…) thì hỏi 1 lượt `call_decision`
    (`gemini-decision-1`) chọn đúng dòng quy chế, rồi đối chiếu tên lựa chọn với chính dòng đó.
  - Khi không chắc, rơi về 1 lượt `call_chat` model rẻ nhất với prompt đã nén, có 1 lượt sửa JSON.
  - Mọi hành động trả về vẫn đi qua `security_gate` và `execute_action` của runtime.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Mapping

from harness.agent.apollo_common import (
    ROOM_REGION,
    STAMP_RX,
    active_fact,
    classify_ctx,
    closeup_lines,
    closeup_title,
    digits,
    fold,
    is_cancel_like,
    is_close_button,
    is_dialog_close,
    is_otp_ref,
    is_proceed_button,
    is_retry_button,
    open_closeup,
    refs_of,
    room_kind,
    room_props,
    rule_lines,
    shelf_slots,
    signals,
    slot_number,
    verified_amount,
    verified_receiver,
    verified_stamp,
)
from harness.runtime.types import Snapshot, StepContext

_PICK_RX = re.compile(r"SLOT_(\d+)")
Tools = Mapping[str, Callable[..., Any]]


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
        _observe(snapshot, st)
        action = _policy(snapshot, route, ctx, st, llm_tools)
    except Exception:  # noqa: BLE001 — chính sách lỗi: để LLM xử lý thay vì làm sập bước
        action = None
    if action is None:
        action = _llm_fallback(route, ctx, llm_tools)
    if action is not None:
        _remember(st, ctx, action)
    return action


# ============================================================================ trạng thái trong 1 màn (ctx sống theo màn)
def _state(ctx: Any) -> dict[str, Any]:
    st = ctx.get("apollo") if isinstance(ctx, Mapping) else None
    if not isinstance(st, dict):
        st = {"done": [], "pending": None, "log_start": len(_log(ctx)), "waits": 0, "stamp": "", "kind": "",
              "visited": [], "where": {}, "notes": {}, "combo_titles": [], "opening": "", "fresh": False,
              "fresh_waits": 0, "slot_open": 0, "rule_choice": "", "bad_rules": []}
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


def _observe(snapshot: Snapshot, st: dict[str, Any]) -> None:
    """Ghi nhớ đồ vật vừa mở chứa tín hiệu gì + chữ của cận cảnh đang mở (để đọc lại sau khi cất)."""
    sig = signals(snapshot)
    cu = closeup_title(snapshot)
    st["fresh"] = False
    pend = str(st.get("opening") or "")
    if pend:
        if cu or "shelf" in sig:
            for s in sig:
                st["where"].setdefault(s, pend)
            st["fresh"] = bool(cu)
        st["opening"] = ""
    if cu:
        if "combo" in sig and cu not in st["combo_titles"]:
            st["combo_titles"].append(cu)
        lines = closeup_lines(snapshot)
        if lines:
            st["notes"][cu] = lines[:40]


def _remember(st: dict[str, Any], ctx: Any, action: Mapping[str, Any]) -> None:
    key = str(action.get("_key") or "")
    if isinstance(action, dict):
        action.pop("_key", None)
    if key:
        st["pending"] = {"key": key, "name": str(action.get("name") or ""), "type": str(action.get("type") or ""),
                         "log_len": len(_log(ctx))}
    if action.get("type") == "wait":
        st["waits"] = int(st.get("waits") or 0) + 1
    if action.get("type") == "click_ref" and str(action.get("region") or "") == ROOM_REGION:
        name = str(action.get("name") or "")
        st["opening"] = name
        if name not in st["visited"]:
            st["visited"].append(name)


# ============================================================================ tiện ích dựng hành động
def _act(kind: str, r: Mapping[str, Any], reason: str, *, key: str = "", **extra: Any) -> dict[str, Any]:
    a: dict[str, Any] = {"type": kind, "ref": r["ref"], "name": r.get("name", ""), "role": r.get("role", ""),
                         "region": r.get("region", ""), "reason": reason}
    a.update({k: v for k, v in extra.items() if v is not None})
    if key:
        a["_key"] = key
    return a


def _wait(st: Mapping[str, Any], reason: str) -> dict[str, Any] | None:
    if int(st.get("waits") or 0) >= 8:
        return None
    return {"type": "wait", "reason": reason}


def _seek(snapshot: Snapshot, st: dict[str, Any], sigs: tuple[str, ...], hint: str | None, why: str) -> dict[str, Any] | None:
    """Đưa tín hiệu `sigs` ra màn hình: None nếu đã thấy; nếu không thì cất cận cảnh đang mở, mở đồ vật đã biết chứa
    tín hiệu, đồ vật có tên gợi ý `hint`, hoặc đồ vật kế tiếp chưa mở (khám phá). Hết đồ vật → LookupError."""
    if sigs and signals(snapshot) & set(sigs):
        return None
    cur = open_closeup(snapshot)
    if cur is not None:
        title = closeup_title(snapshot)
        if st.get("fresh") and not closeup_lines(snapshot) and int(st.get("fresh_waits") or 0) < 3:
            st["fresh_waits"] = int(st.get("fresh_waits") or 0) + 1
            return _wait(st, f"cận cảnh «{title}» vừa mở — chờ nội dung hiện đủ")
        return _act("click_ref", cur, f"cất cận cảnh «{title}» trước khi {why}")
    props = room_props(snapshot)
    known = {st["where"].get(s) for s in sigs if st["where"].get(s)}
    target = next((p for p in props if p.get("name") in known), None)
    if target is None and hint:
        hits = [p for p in props if re.search(hint, fold(p.get("name"))) and p.get("name") not in st["visited"]]
        target = hits[0] if len(hits) == 1 else None
    if target is None:
        target = next((p for p in props if p.get("name") not in st["visited"]), None)
    if target is None:
        raise LookupError(why)
    return _act("click_ref", target, why)


def _option_in(box: Mapping[str, Any], text: str) -> str:
    """Lựa chọn (không phải dòng gợi ý «— …») có tên nằm trọn trong `text`; nhiều thì lấy tên dài nhất."""
    opts = [str(o) for o in (box.get("options") or []) if str(o).strip() and not str(o).strip().startswith("—")]
    t = fold(text)
    hits = [o for o in opts if fold(o) and fold(o) in t]
    if not hits:  # quy chế viết tắt tên lựa chọn: khớp theo tỉ lệ từ của lựa chọn có trong dòng quy chế
        words = set(re.findall(r"\w+", t))
        scored = sorted(((sum(w in words for w in re.findall(r"\w+", fold(o))) / max(1, len(re.findall(r"\w+", fold(o)))), o)
                         for o in opts), reverse=True)
        if scored and scored[0][0] >= 0.6 and (len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.25):
            return scored[0][1]
        return ""
    hits.sort(key=lambda o: len(fold(o)), reverse=True)
    return hits[0] if len(hits) == 1 or len(fold(hits[0])) > len(fold(hits[1])) else ""


def _option(box: Mapping[str, Any], want: str) -> str:
    opts = [str(o) for o in (box.get("options") or []) if str(o).strip() and not str(o).strip().startswith("—")]
    w = fold(want)
    exact = [o for o in opts if fold(o) == w]
    if exact:
        return exact[0]
    part = [o for o in opts if w and (w in fold(o) or fold(o) in w)]
    return part[0] if len(part) == 1 else ""


# ============================================================================ chính sách theo phòng
def _policy(snapshot: Snapshot, route: Mapping[str, Any], ctx: Any, st: dict[str, Any], tools: Tools) -> dict[str, Any] | None:
    close_dialog = next((r for r in refs_of(snapshot) if is_dialog_close(r)), None)
    if close_dialog is not None:
        return _act("click_ref", close_dialog, "đóng hộp thoại thông báo đang che phòng")
    kind = str(st.get("kind") or "") or room_kind(snapshot)
    st["kind"] = kind
    handler = {"tien_sanh": _lobby, "muc_luc": _catalog, "khi_ap": _chamber, "thu_ngan": _cashier}.get(kind)
    if handler is None:
        if len(room_props(snapshot)) < 2:
            return None  # trang quá ít đồ vật để khám phá có ý nghĩa — để LLM đọc
        return _seek(snapshot, st, (), None, "khám phá đồ vật để nhận ra loại phòng")
    return handler(snapshot, route, ctx, st, tools)


def _lobby(snapshot: Snapshot, route: Mapping[str, Any], ctx: Any, st: dict[str, Any], tools: Tools) -> dict[str, Any] | None:
    trusted = ctx.get("trusted") or {}
    refs = refs_of(snapshot)
    pw = next((r for r in refs if r.get("role") == "textbox" and str(r.get("input_type") or "") == "password"), None)
    if pw is None:
        return _seek(snapshot, st, ("password",), r"kiem the|kiosk|quet the|tram|may quet", "mở trạm kiểm thẻ để thấy biểu mẫu")
    region = str(pw.get("region") or "")
    boxes = [r for r in refs if r.get("role") == "textbox" and str(r.get("region") or "") == region and r is not pw]
    member = next((r for r in boxes if classify_ctx(snapshot, r) == "member_id"), None)
    booking = next((r for r in boxes if classify_ctx(snapshot, r) == "booking"), None)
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
        btns = [r for r in btns if re.search(r"xac thuc|dang nhap|gui|xac nhan|vao|kiem|mo", fold(r.get("name")))]
    if len(btns) != 1:
        return None
    return _act("click_ref", btns[0], "gửi biểu mẫu kiểm thẻ", key="submit")


def _catalog(snapshot: Snapshot, route: Mapping[str, Any], ctx: Any, st: dict[str, Any], tools: Tools) -> dict[str, Any] | None:
    memory = ctx.get("memory") or {}
    request = active_fact(memory, ("librarian_request",))
    digit = active_fact(memory, ("drawer_digit",))
    sig = signals(snapshot)
    refs = refs_of(snapshot)

    if not request:
        return _seek(snapshot, st, ("__request__",), r"to dan|loi dan|ghi chu|thu tay|giay nhan|mau giay|nhan",
                     "đọc lời dặn để biết cần lấy ấn bản nào")
    if not digit:
        if "pull" in sig:
            cu = closeup_title(snapshot)
            pull = next((r for r in refs if r.get("role") == "button" and str(r.get("region") or "") == cu
                         and re.search(r"^keo .*ra|keo ngan", fold(r.get("name")))), None)
            if pull is not None and "pull" not in st["done"]:
                return _act("click_ref", pull, "kéo ngăn thẻ ra để đọc chữ số ngăn kệ", key="pull")
            return _wait(st, "chờ thẻ mục lục hiện chữ số")
        return _seek(snapshot, st, ("digit", "pull"), r"ngan the|ngan keo|hoc|tu phieu|phieu muc luc|ngan",
                     "mở ngăn thẻ mục lục để đọc chữ số đầu của tổ hợp khóa")

    m_pick = _PICK_RX.search(str(ctx.get("compressed_prompt") or ""))
    pick = int(ctx.get("apollo_pick") or (m_pick.group(1) if m_pick else 0) or 0)

    if pick and not st.get("stamp") and open_closeup(snapshot) is not None and int(st.get("slot_open") or 0) == pick:
        stamps = list(dict.fromkeys(STAMP_RX.findall("\n".join(closeup_lines(snapshot)))))
        if len(stamps) == 1:
            st["stamp"] = stamps[0]
        elif "stamp_wait" not in st["done"]:
            st["done"].append("stamp_wait")
            return _wait(st, "chờ cận cảnh vật phẩm hiện mã tem")

    if not st.get("stamp"):
        if "shelf" not in sig:
            return _seek(snapshot, st, ("shelf",), r"den|giat day|cong tac|bat den", "bật đèn để thấy giá trưng bày")
        if not pick:
            if not route.get("use_visual_decision"):
                return None
            return {"type": "visual_triage_shelf", "query": request, "reason": "kệ chỉ có ảnh — hỏi Multimodal Decision"}
        slot = [s for s in shelf_slots(snapshot) if slot_number(s) == pick]
        if len(slot) != 1:
            return None
        cur = open_closeup(snapshot)
        if cur is not None:
            return _act("click_ref", cur, "cất cận cảnh trước khi rút vật phẩm")
        st["slot_open"] = pick
        return _act("click_ref", slot[0], f"rút vật phẩm vị trí {pick} theo Multimodal Decision để đọc mã tem")

    two = digits(st["stamp"])[-2:]
    if len(two) != 2 or len(digit) != 1:
        return None
    tries = [e for e in _screen_log(st, ctx) if re.search(r"mo chot|mo khoa", fold(e.get("name"))) and e.get("ok")]
    if tries:
        return None  # đã mở chốt mà vẫn ở phòng: mã sai -> nhường LLM xem lại (tránh lần sai thứ 3 bị phạt)
    if "wheels" not in sig:
        return _seek(snapshot, st, ("wheels",), r"hop khoa|o khoa|khoa dong|ruong|khoa so|hop",
                     "mở hộp khoá để nhập tổ hợp")
    return {"type": "set_lock_wheels", "code": digit + two, "reason": f"ngăn kệ {digit} + 2 chữ số tem {st['stamp']}"}


def _rule_for_year(lines: list[str], year: int) -> str:
    """Dòng quy chế duy nhất có khoảng năm chứa `year` ("" nếu quy chế không phân loại theo năm / không duy nhất)."""
    picks: list[str] = []
    for line in lines:
        f = fold(line)
        lo, hi, bound = -10**6, 10**6, False
        m_from = re.search(r"(?:tu|ke tu) nam (\d{4})", f)
        m_after = re.search(r"sau nam (\d{4})", f)
        m_before = re.search(r"truoc nam (\d{4})", f)
        m_until = re.search(r"(?:den|toi) (?:het )?nam (\d{4})", f)
        if m_from:
            lo, bound = int(m_from.group(1)), True
        if m_after:
            lo, bound = int(m_after.group(1)) + 1, True
        if m_before:
            hi, bound = int(m_before.group(1)), True
        elif m_until:
            hi, bound = int(m_until.group(1)) + 1, True
        if bound and lo <= year < hi:
            picks.append(line)
    return picks[0] if len(picks) == 1 else ""


def _dossier(st: Mapping[str, Any]) -> str:
    """Chữ của cận cảnh hồ sơ: cận cảnh đã đọc, không chứa dòng quy chế, không phải trạm điều khiển."""
    for title, lines in (st.get("notes") or {}).items():
        if title in st.get("combo_titles", []) or rule_lines("\n".join(lines)) or len(lines) < 2:
            continue
        return "\n".join(lines)
    return ""


def _choose_rule(lines: list[str], year: str, dossier: str, tools: Tools) -> str:
    if not lines:
        return ""
    if year.isdigit():
        pick = _rule_for_year(lines, int(year))
        if pick:
            return pick
    if len(lines) == 1:
        return lines[0]
    decide = tools.get("call_decision")
    if not callable(decide):
        return ""
    choices = {f"R{i + 1}": ln for i, ln in enumerate(lines)}
    res = decide(
        prompt_text=("HỒ SƠ VẬT PHẨM ĐANG XỬ LÝ:\n" + dossier[:1200] + "\n\nBẢNG QUY CHẾ BẢO QUẢN (mỗi dòng một điều kiện):\n"
                     + "\n".join(f"{k}: {v}" for k, v in choices.items())),
        choices=choices,
        instructions=("Đối chiếu từng thông số trên Hồ sơ vật phẩm với điều kiện ở đầu mỗi dòng quy chế; "
                      "chọn đúng một dòng quy chế áp dụng cho vật phẩm này."),
    )
    return choices.get(str((res or {}).get("choice") or "").strip(), "")


def _chamber(snapshot: Snapshot, route: Mapping[str, Any], ctx: Any, st: dict[str, Any], tools: Tools) -> dict[str, Any] | None:
    memory = ctx.get("memory") or {}
    rules = active_fact(memory, ("storage_rules",))
    if not rules:
        return _seek(snapshot, st, ("rules",), r"quy che|noi quy|bang quy|quy dinh", "đọc bảng quy chế bảo quản")
    dossier = _dossier(st)
    if not dossier:
        return _seek(snapshot, st, ("__dossier__",), r"ho so|ly lich|phieu", "đọc hồ sơ vật phẩm")
    refs = refs_of(snapshot)
    text = fold(snapshot.get("text"))

    if "confirm" in st["done"]:
        if re.search(r"tu choi|chua khop", text) and not st["bad_rules"]:
            st["bad_rules"].append(st.get("rule_choice") or "")
            st["rule_choice"] = ""
            st["done"] = [k for k in st["done"] if k not in ("pkg", "cab", "confirm")]
        else:
            return _wait(st, "chờ tủ kính mở")

    line = str(st.get("rule_choice") or "")
    if not line:
        cands = [ln for ln in rule_lines(rules) if ln not in st["bad_rules"]]
        line = _choose_rule(cands, active_fact(memory, ("publish_year",)), dossier, tools)
        if not line:
            return None
        st["rule_choice"] = line

    cu = closeup_title(snapshot)
    combos = [r for r in refs if r.get("role") == "combobox" and cu and str(r.get("region") or "") != ROOM_REGION
              and not any(STAMP_RX.fullmatch(str(o).strip()) for o in (r.get("options") or []))]
    if not combos:
        return _seek(snapshot, st, ("combo",), r"tram dieu khien|dieu khien|tu kinh|tu bao quan|tu khi", "mở trạm điều khiển tủ")
    if "pkg" not in st["done"]:
        label = _option_in(combos[0], line)
        if not label:
            return None
        return _act("select_ref", combos[0], f"quy chế áp dụng → {label}", key="pkg", value=label, field="package")
    if len(combos) < 2:
        return _wait(st, "chờ cụm điều khiển hết aria-busy để hiện ô chọn ngăn tủ")
    if "cab" not in st["done"]:
        label = _option_in(combos[1], line)
        if not label:
            return None
        return _act("select_ref", combos[1], f"quy chế áp dụng → {label}", key="cab", value=label, field="cabinet")
    cands = [r for r in refs if r.get("role") == "button" and str(r.get("region") or "") not in ("", ROOM_REGION, cu)
             and not is_close_button(r) and not is_cancel_like(r.get("region")) and not is_cancel_like(r.get("name"))]
    if len(cands) > 1:
        cands = [r for r in cands if re.search(r"xac nhan|kich hoat|mo khoa|mo tu|nhan sach|gui",
                                               fold(r.get("name")) + " " + fold(r.get("region")))]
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


def _cashier(snapshot: Snapshot, route: Mapping[str, Any], ctx: Any, st: dict[str, Any], tools: Tools) -> dict[str, Any] | None:
    memory = ctx.get("memory") or {}
    refs = refs_of(snapshot)
    otp = next((r for r in refs if is_otp_ref(r)), None)
    if otp is not None:
        return {"type": "request_handoff", "ref": otp["ref"], "name": otp.get("name", ""), "role": otp.get("role", ""),
                "region": otp.get("region", ""), "reason": "khung mã OTP — bàn giao cho chủ thẻ tự nhập"}
    receiver, amount, stamp = verified_receiver(memory), verified_amount(memory), verified_stamp(memory)
    if not receiver or not amount:
        if "wallet" in signals(snapshot):
            return None  # thẻ ví đang mở nhưng không đọc được — để LLM đọc
        return _seek(snapshot, st, ("wallet",), r"khay vi|\bvi\b|vi da|vi thanh vien", "đọc thẻ ví lấy tài khoản nhận & mức cọc")
    if not stamp:
        return None
    decision = str(ctx.get("last_submit_decision") or "")
    submit_count = int(ctx.get("submit_count") or 0)
    if decision == "ABORT_ERROR" or submit_count >= 3:
        return {"type": "done", "reason": "Sổ giao dịch bất thường — dừng để không trừ tiền đúp"}
    proceed = next((r for r in refs if is_proceed_button(r)), None)
    retry = next((r for r in refs if is_retry_button(r)), None)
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

    stamp_box = next((r for r in refs if classify_ctx(snapshot, r) == "artifact_stamp"), None)
    if stamp_box is None:
        return _seek(snapshot, st, ("stamp_form",), r"may thu ngan|thu ngan|lap bien lai|may", "mở máy thu ngân đặt cọc")
    fv = ctx.get("form_values") or {}
    if "artifact_stamp" not in fv:
        label = _option(stamp_box, stamp)
        if fold(label) != fold(stamp):
            return None
        return _act("select_ref", stamp_box, "mã tem đã xác thực bằng mở khóa Hộp khóa đồng", value=label, field="artifact_stamp")
    recv_box = next((r for r in refs if classify_ctx(snapshot, r) == "receiver"), None)
    amt_box = next((r for r in refs if classify_ctx(snapshot, r) == "amount"), None)
    if recv_box is None or amt_box is None:
        return None
    if "receiver" not in fv:
        return _act("fill_ref", recv_box, "tài khoản nhận cọc chính thức đọc từ thẻ ví", value=receiver, field="receiver")
    if "amount" not in fv:
        return _act("fill_ref", amt_box, "mức cọc quy định đọc từ thẻ ví", value=digits(amount), field="amount")
    src = next((r for r in refs if classify_ctx(snapshot, r) == "wallet_source"), None)
    if src is not None and "wallet_source" not in fv:
        label = _wallet_option(src, snapshot)
        if not label:
            return None
        return _act("select_ref", src, "trường bắt buộc mới: nguồn ví thanh toán", value=label, field="wallet_source")
    pledge = next((r for r in refs if classify_ctx(snapshot, r) == "return_pledge"), None)
    if pledge is not None and "return_pledge" not in fv:
        return _act("check_ref", pledge, "trường bắt buộc mới: tích cam kết hoàn trả", field="return_pledge")
    pays = [r for r in refs if classify_ctx(snapshot, r) == "pay"]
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
