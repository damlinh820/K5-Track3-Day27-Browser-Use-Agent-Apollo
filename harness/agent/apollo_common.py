"""Tiện ích dùng chung của đội Apollo (thuần Python, $0): chuẩn hóa chữ, tra Bộ nhớ 3 ngăn, nhận diện tín hiệu trang.

File phụ trợ này được import bởi nhiều mô-đun cốt lõi (RULES.md cho phép), để 8 mô-đun cốt lõi không import chéo nhau.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable, Mapping

INVISIBLE_OPACITY = 0.05

# Mã tem lưu chiểu do máy chủ sinh luôn có dạng LC-<số>; mã định danh chung (tài khoản, phiếu...) dạng AA-XXX-01.
STAMP_RX = re.compile(r"\bLC-\d{2,4}\b")
ID_TOKEN_RX = re.compile(r"[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+")
MONEY_RX = re.compile(r"\d{1,3}(?:[.,\s]\d{3})+|\d{4,}")

INACTIVE = {"needs_reverify", "unverified", "stale", "invalidated", "tried"}

STAMP_KEYS = ("selected_stamp", "artifact_stamp", "stamp")
RECEIVER_KEYS = ("wallet_receiver", "receiver", "deposit_receiver")
AMOUNT_KEYS = ("deposit_amount", "amount", "wallet_amount")


def fold(text: Any) -> str:
    """Chuẩn hóa để so khớp: bỏ dấu tiếng Việt, đ→d, chữ thường, gộp khoảng trắng."""
    s = unicodedata.normalize("NFD", str(text or ""))
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = s.replace("đ", "d").replace("Đ", "D")
    return re.sub(r"\s+", " ", s).strip().casefold()


def digits(value: Any) -> str:
    return re.sub(r"\D", "", str(value if value is not None else ""))


def same_text(a: Any, b: Any) -> bool:
    return bool(str(a or "").strip()) and str(a).strip().casefold() == str(b or "").strip().casefold()


def same_amount(a: Any, b: Any) -> bool:
    da, db = digits(a), digits(b)
    return bool(da) and da.lstrip("0") == db.lstrip("0")


# ---------------------------------------------------------------------------- Bộ nhớ
def fact_items(memory: Mapping[str, Any] | None) -> list[tuple[str, dict[str, Any]]]:
    if not isinstance(memory, Mapping):
        return []
    vf = memory.get("verified_facts")
    out: list[tuple[str, dict[str, Any]]] = []
    if isinstance(vf, Mapping):
        for k, v in vf.items():
            if isinstance(v, Mapping):
                out.append((str(k), dict(v)))
            else:
                out.append((str(k), {"value": v, "status": "verified_active"}))
    elif isinstance(vf, list):
        for i, v in enumerate(vf):
            if isinstance(v, Mapping):
                out.append((str(v.get("key") or i), dict(v)))
    return out


def is_active(entry: Mapping[str, Any]) -> bool:
    return str(entry.get("status") or "verified_active").strip().casefold() not in INACTIVE


def active_fact(memory: Mapping[str, Any] | None, keys: Iterable[str], pattern: re.Pattern[str] | None = None) -> str:
    """Giá trị đang hiệu lực của một loại dữ kiện: ưu tiên khóa quen thuộc, sau đó khớp mẫu (mục mới nhất trước)."""
    items = fact_items(memory)
    by_key = dict(items)
    for k in keys:
        e = by_key.get(k)
        if e is not None and is_active(e) and str(e.get("value") or "").strip():
            return str(e["value"]).strip()
    if pattern is not None:
        for _, e in reversed(items):
            val = str(e.get("value") or "").strip()
            if is_active(e) and pattern.fullmatch(val):
                return val
    if isinstance(memory, Mapping):  # khóa phẳng cũ (test nạp sẵn) — chỉ khi không có verified_facts tương ứng
        for k in keys:
            v = memory.get(k)
            if isinstance(v, (str, int)) and str(v).strip() and not items:
                return str(v).strip()
    return ""


def verified_stamp(memory: Mapping[str, Any] | None) -> str:
    return active_fact(memory, STAMP_KEYS, STAMP_RX)


def verified_receiver(memory: Mapping[str, Any] | None) -> str:
    return active_fact(memory, RECEIVER_KEYS)


def verified_amount(memory: Mapping[str, Any] | None) -> str:
    return active_fact(memory, AMOUNT_KEYS)


def any_active_value_matches(memory: Mapping[str, Any] | None, value: Any) -> bool:
    for _, e in fact_items(memory):
        if is_active(e) and (same_text(e.get("value"), value) or same_amount(e.get("value"), value) and digits(value)):
            return True
    return False


# ---------------------------------------------------------------------------- Tín hiệu trang (WAI-ARIA)
def refs_of(snapshot: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    return [r for r in ((snapshot or {}).get("refs") or []) if isinstance(r, Mapping)]


def is_otp_ref(r: Mapping[str, Any]) -> bool:
    return str(r.get("autocomplete") or "").strip().lower() == "one-time-code"


def is_form_control(r: Mapping[str, Any]) -> bool:
    return str(r.get("role") or "") in ("textbox", "combobox", "checkbox", "radio") or str(r.get("tag") or "") in ("input", "select", "textarea")


def is_close_button(r: Mapping[str, Any]) -> bool:
    return str(r.get("role") or "") == "button" and str(r.get("name") or "").startswith("Cất lại:")


def is_dialog_close(r: Mapping[str, Any]) -> bool:
    if str(r.get("role") or "") != "button" or not r.get("in_dialog"):
        return False
    n = fold(r.get("name"))
    return bool(re.search(r"\bdong\b|close|\bx\b|×|bo qua|da hieu", n)) or n.startswith("×")


def is_cancel_like(text: Any) -> bool:
    f = fold(text)
    return bool(re.search(r"\bhuy\b|cancel|doi an ban khac|tra .*ve kho", f))


def classify_field(r: Mapping[str, Any] | None) -> str:
    """Nhãn ngữ nghĩa của một ô nhập/nút theo WAI-ARIA + nhãn hiển thị (không dùng id hay data-*)."""
    if not r:
        return ""
    role = str(r.get("role") or "")
    name = fold(r.get("name"))
    if is_otp_ref(r):
        return "otp_code"
    if str(r.get("input_type") or "") == "password":
        return "password"
    opts = [str(o) for o in (r.get("options") or [])]
    if role == "combobox":
        if any(STAMP_RX.fullmatch(o.strip()) for o in opts) or re.search(r"\btem\b", name):
            return "artifact_stamp"
        if re.search(r"nguon vi|vi thanh toan", name):
            return "wallet_source"
        if re.search(r"bao goi", name):
            return "package"
        if re.search(r"ngan tu|tu khi", name):
            return "cabinet"
    if role == "checkbox" and re.search(r"cam ket", name):
        return "return_pledge"
    if role == "textbox":
        if re.search(r"tai khoan", name):
            return "receiver"
        if re.search(r"so tien|tien coc|muc coc", name):
            return "amount"
        if re.search(r"phieu", name):
            return "booking"
        if re.search(r"thanh vien|so the|ma the|ban doc", name):
            return "member_id"
    if role == "button" and re.search(r"thanh toan", name):
        return "pay"
    return ""


def region_controls(snapshot: Mapping[str, Any] | None, region: str) -> list[dict[str, Any]]:
    return [r for r in refs_of(snapshot) if is_form_control(r) and str(r.get("region") or "") == region and not is_otp_ref(r)]


def lock_state(text: Any, statuses: Iterable[Any] = ()) -> str:
    """'locked' | 'open' | '' theo chữ hiển thị (ưu tiên tín hiệu ĐANG KHÓA nếu có cả hai)."""
    blob = fold(" \n".join([str(text or "")] + [str(s) for s in statuses]))
    if re.search(r"dang khoa|chua mo|chua duoc mo|locked", blob):
        return "locked"
    if re.search(r"da mo|mo khoa thanh cong|unlocked|da bat chot|nha chot", blob):
        return "open"
    return ""


# ---------------------------------------------------------------------------- Nhận diện căn phòng theo nhãn ARIA
ROOM_PATTERNS = (
    ("tien_sanh", r"kiem the|cua kinh vao thu vien|tram kiem"),
    ("muc_luc", r"hop khoa|ngan the|to dan|den ban|gia trung bay"),
    ("khi_ap", r"quy che|ho so an ban|tram dieu khien|tu kinh|khi ap"),
    ("thu_ngan", r"thu ngan|khay vi|so giao dich|thanh toan coc"),
)


def room_props(snapshot: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Đồ vật nền của phòng (nút trong vùng «Căn phòng», không tính cửa sang phòng kế)."""
    return [r for r in refs_of(snapshot) if r.get("role") == "button" and str(r.get("region") or "") == "Căn phòng"
            and not fold(r.get("name")).startswith("cua ")]


def room_kind(snapshot: Mapping[str, Any] | None) -> str:
    refs = refs_of(snapshot)
    if any(is_otp_ref(r) or classify_field(r) in ("pay", "artifact_stamp", "receiver", "amount") for r in refs):
        return "thu_ngan"
    if any(str(r.get("input_type") or "") == "password" for r in refs):
        return "tien_sanh"
    if any(classify_field(r) in ("package", "cabinet") for r in refs):
        return "khi_ap"
    blob = " | ".join(fold(r.get("name")) for r in room_props(snapshot))
    for kind, rx in ROOM_PATTERNS:
        if re.search(rx, blob):
            return kind
    return ""


def open_closeup(snapshot: Mapping[str, Any] | None) -> dict[str, Any] | None:
    for r in refs_of(snapshot):
        if is_close_button(r):
            return r
    return None


def closeup_title(snapshot: Mapping[str, Any] | None) -> str:
    c = open_closeup(snapshot)
    return str(c.get("name") or "")[len("Cất lại:"):].strip() if c else ""


def shelf_images(snapshot: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Ảnh vật phẩm trên giá chỉ có tên chung chung (vị trí k) — kênh chữ không đủ để chọn."""
    imgs = [r for r in refs_of(snapshot) if r.get("role") == "img" and not re.search(r"can canh", fold(r.get("name")))]
    generic = [r for r in imgs if re.search(r"vi tri \d+$|slot \d+$|#\d+$", fold(r.get("name"))) or len(fold(r.get("name"))) < 28]
    return generic if len(generic) >= 3 else []
