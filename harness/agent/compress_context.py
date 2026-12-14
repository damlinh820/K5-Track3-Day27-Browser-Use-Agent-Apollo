"""Mô-đun [5] — Nén & tổ chức ngữ cảnh gửi cho LLM ở mỗi bước (`harness/agent/compress_context.py`)."""
from __future__ import annotations

import re
from typing import Any, Mapping

from harness.agent.apollo_common import fact_items, is_active
from harness.runtime.types import Snapshot, StepContext

_TEXT_BUDGET = 2400
_NOTES_BUDGET = 1400
_MAX_PROMPT = 20_000
_PICK_RX = re.compile(r"SLOT_(\d+)")


def _block(default_prompt: str, tag: str) -> str:
    m = re.search(rf"<{tag}>\n?(.*?)\n?</{tag}>", default_prompt, re.S)
    return m.group(1).strip() if m else ""


def _memory_view(memory: Mapping[str, Any]) -> str:
    lines = []
    for key, e in fact_items(memory):
        if key in ("storage_rules", "librarian_request"):
            val = str(e.get("value") or "").replace("\n", " / ")[:260]
        else:
            val = str(e.get("value") or "")[:80]
        lines.append(f"- {key} = {val} [{e.get('status') or 'verified_active'}{'' if is_active(e) else ' — KHÔNG dùng'}]")
    hyps = [h for h in (memory.get("unverified_hypotheses") or []) if isinstance(h, Mapping)]
    for h in hyps[-4:]:
        lines.append(f"- (chưa xác thực) {h.get('key')} = {str(h.get('value') or '')[:60]}")
    return "\n".join(lines) or "(trống)"


def _ref_line(r: Mapping[str, Any]) -> str:
    parts = [str(r.get("ref")), str(r.get("role")), str(r.get("name"))[:70], str(r.get("region"))[:50]]
    if r.get("in_dialog"):
        parts.append("in_dialog")
    if r.get("input_type") and r.get("input_type") not in ("button", "text"):
        parts.append(f"type={r['input_type']}")
    if r.get("autocomplete") and r.get("autocomplete") != "off":
        parts.append(f"autocomplete={r['autocomplete']}")
    if r.get("aria_invalid"):
        parts.append("aria_invalid")
    if r.get("checked") is not None:
        parts.append(f"checked={r['checked']}")
    if r.get("options"):
        parts.append("options=" + "; ".join(str(o) for o in r["options"][:8]))
    return " | ".join(parts)


def compress_context(
    snapshot: Snapshot,
    route: Mapping[str, Any],
    ctx: StepContext,
    default_prompt: str,
) -> str:
    """Prompt gọn (~30–50% của bản mặc định) nhưng giữ đủ: ủy quyền, Bộ nhớ 3 ngăn, công cụ/định tuyến,
    ghi chú cận cảnh trong phòng, lịch sử gần nhất, alert/status, chữ hiển thị (cắt ngân sách) và TOÀN BỘ refs hiện hành.

    Phụ: ghi kết quả Multimodal Decision (SLOT_k) vào `ctx["apollo_pick"]` để chính sách tất định ở `agent_loop` dùng.
    """
    m_pick = _PICK_RX.search(default_prompt or "")
    if m_pick and isinstance(ctx, dict):
        ctx["apollo_pick"] = int(m_pick.group(1))

    delegation = _block(default_prompt, "delegation")
    tools = _block(default_prompt, "route_and_tools")
    room = _block(default_prompt, "room_context")
    if len(room) > _NOTES_BUDGET + 1200:
        head, sep, tail = room.partition("Các trường đã điền")
        room = head[:_NOTES_BUDGET] + "\n…\n" + sep + tail[-1200:]

    text = str(snapshot.get("text") or "")
    if len(text) > _TEXT_BUDGET:
        text = text[:_TEXT_BUDGET] + "\n…(cắt bớt)"
    refs = "\n".join(_ref_line(r) for r in (snapshot.get("refs") or []) if isinstance(r, Mapping))
    memory = ctx.get("memory") if isinstance(ctx.get("memory"), Mapping) else {}

    out = (
        f"<delegation>\n{delegation}\n</delegation>\n\n"
        f"<verified_facts>\n{_memory_view(memory)}\n</verified_facts>\n\n"
        f"<route_and_tools>\n{tools}\n</route_and_tools>\n\n"
        f"<room_context>\n{room}\n</room_context>\n\n"
        f"<current_snapshot>\n"
        f"snapshot_id: {snapshot.get('snapshot_id')}\n"
        f"alerts: {list(snapshot.get('alerts') or [])}\n"
        f"statuses: {list(snapshot.get('statuses') or [])}\n"
        f"visible_text:\n{text}\n\n"
        f"interactive_refs (ref | role | name | region | ...):\n{refs}\n"
        f"</current_snapshot>\n\n"
        "Trả về đúng 1 hành động JSON hợp lệ (dùng ref có trong interactive_refs)."
    )
    if not delegation or len(out) > _MAX_PROMPT:
        return default_prompt
    return out
