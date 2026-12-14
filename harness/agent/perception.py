"""Mô-đun [2] — Quan sát DOM & Cây WAI-ARIA thuần túy (`harness/agent/perception.py`, 0 phụ thuộc `memory`)."""
from __future__ import annotations

from typing import Any

from harness.runtime.agent_dom import aria_tree, collect_raw, wait_dom_settled
from harness.runtime.types import MAX_SNAPSHOT_CHARS, RefItem, Snapshot

# Ngưỡng opacity dưới mức này được xem là phần tử tàng hình (bẫy giao diện ẩn khỏi mắt người dùng)
INVISIBLE_OPACITY = 0.05
# Số vòng chờ tối đa khi cụm điều khiển còn `aria-busy` / còn yêu cầu mạng đang treo (mỗi vòng ~ timeout_ms)
_SETTLE_ROUNDS = 8
_SETTLE_TIMEOUT_MS = 1200


def _opacity(it: Any) -> float:
    try:
        return float(it.get("opacity", 1.0))
    except (TypeError, ValueError):
        return 1.0


def observe_page(page: Any, seq: int) -> Snapshot:
    """Thu thập `Snapshot` DOM/WAI-ARIA sạch từ trình duyệt (tách biệt hoàn toàn khỏi Working Memory).

    Thiết kế (Apollo):
      - Chờ khoảng lặng DOM bằng `wait_dom_settled`, rồi chụp; nếu bản chụp còn `busy` (aria-busy) hoặc
        `pending_fetch` thì chờ thêm và chụp lại (tối đa `_SETTLE_ROUNDS` vòng) — tránh đọc sớm cụm điều khiển.
      - Loại 100% phần tử `opacity < 0.05` (nút bẫy tàng hình) khỏi `refs`; ghi chú số phần tử đã lọc vào cuối văn bản
        để mô hình biết trang có bẫy (không lộ ref).
      - Giữ đủ trường ARIA (role/name/region/fingerprint/autocomplete/aria-invalid/options/...) cho router, gate và tools.
    """
    snap_id = f"s{seq}"

    raw: dict[str, Any] = {}
    for _ in range(_SETTLE_ROUNDS):
        try:
            wait_dom_settled(page, timeout_ms=_SETTLE_TIMEOUT_MS)
        except TypeError:
            wait_dom_settled(page)
        except Exception:  # noqa: BLE001 — trang đang chuyển cảnh: chụp lại ở vòng sau
            pass
        raw = collect_raw(page, snap_id)
        if not raw.get("busy") and not raw.get("pending_fetch"):
            break

    refs: list[RefItem] = []
    hidden = 0
    for it in raw.get("items") or []:
        if _opacity(it) < INVISIBLE_OPACITY:
            hidden += 1
            continue
        refs.append({
            "ref": it["ref"],
            "role": it.get("role", ""),
            "name": it.get("accessible_name", ""),
            "region": it.get("region", ""),
            "in_dialog": bool(it.get("in_dialog")),
            "dialog_name": it.get("dialog_name", ""),
            "tag": it.get("tag", ""),
            "input_type": it.get("input_type", ""),
            "native_id": it.get("native_id", ""),
            "label_text": it.get("label_text", ""),
            "placeholder": it.get("placeholder", ""),
            "autocomplete": it.get("autocomplete", ""),
            "inputmode": it.get("inputmode", ""),
            "aria_invalid": bool(it.get("aria_invalid")),
            "described_by": it.get("described_by", ""),
            "required": bool(it.get("required")),
            "disabled": bool(it.get("disabled")),
            "options": list(it.get("options") or []),
            "checked": it.get("checked"),
            "expanded": it.get("expanded"),
            "href": it.get("href", ""),
            "src": it.get("src", ""),
            "alt": it.get("alt", ""),
            "opacity": _opacity(it),
            "bbox": it.get("bbox"),
            "fingerprint": it.get("fingerprint") or f"{it.get('role', '')}|{it.get('accessible_name', '')}|{it.get('region', '')}",
        })

    text = str(raw.get("text") or "")
    if hidden:
        text = f"{text}\n[perception: đã lọc {hidden} phần tử tàng hình opacity<{INVISIBLE_OPACITY}]"
    return {
        "snapshot_id": snap_id,
        "refs": refs,
        "text": text[:MAX_SNAPSHOT_CHARS],
        "ax_tree": aria_tree(page),
        "alerts": list(raw.get("alerts") or []),
        "statuses": list(raw.get("statuses") or []),
        "url": str(raw.get("url") or ""),
        "title": str(raw.get("title") or ""),
        "busy": bool(raw.get("busy")),
    }
