"""Mô-đun [4] — Định tuyến 5 model Gemini, cắt khối `SKILL.md` & bật thị giác kệ ảnh (`harness/agent/router.py`)."""
from __future__ import annotations

from harness.agent.apollo_common import is_otp_ref, room_kind, shelf_images
from harness.runtime.models_catalog import cheapest_chat_model
from harness.runtime.types import ModelRoute, Snapshot, StepContext

# Bậc nâng cấp khi model rẻ nhất lặp lỗi (bậc giá kế tiếp trong models_allowed.json)
UPGRADE_MODEL = "gemini-3.1-flash-lite"


def select_model(snapshot: Snapshot, ctx: StepContext) -> ModelRoute:
    """Chọn model Gemini, khối `context_id` của SKILL.md và cờ thị giác `use_visual_decision`.

    Thiết kế (Apollo):
      - Mặc định model chat rẻ nhất (`cheapest_chat_model()`, hiện là 2.5-flash-lite) với `reasoning_effort="none"`
        và trần 220 token ra: phần lớn bước do chính sách tất định ở `agent_loop` xử lý ($0), LLM chỉ là dự phòng.
      - Kệ có >= 3 ảnh chỉ mang tên chung chung (vị trí k) -> bật `use_visual_decision=True` (công cụ
        `gemini-decision-1` đa phương thức), không phụ thuộc `screen_index`.
      - `context_id` suy từ nhãn WAI-ARIA của đồ vật/điều khiển trong phòng (tien_sanh/muc_luc/khi_ap/thu_ngan)
        để chỉ gửi đúng 1 khối SKILL.md.
      - Lỗi lặp >= 2 hoặc yêu cầu nâng cấp -> lên `gemini-3.1-flash-lite`, effort `low`.
    """
    refs = snapshot.get("refs") or []
    has_alert = bool(snapshot.get("alerts"))
    has_otp_input = any(is_otp_ref(r) for r in refs)
    failures = int(ctx.get("consecutive_failures") or 0)
    upgrade_requested = bool(ctx.get("weak_requested_upgrade"))
    visual = bool(shelf_images(snapshot))
    kind = room_kind(snapshot) or None

    model, effort, role = cheapest_chat_model(), "none", "weak"
    if failures >= 2 or upgrade_requested:
        model, effort, role = UPGRADE_MODEL, "low", "strong"

    reason = f"phòng={kind or '?'}; alert={has_alert}; otp={has_otp_input}; lỗi liên tiếp={failures}"
    return {
        "model": model,
        "reasoning_effort": effort,
        "max_output_tokens": 220,
        "temperature": 0.0,
        "role": role,
        "send_image": False,
        "use_visual_decision": visual,
        "context_id": kind,
        "subgoal": "chọn đúng ấn bản trên kệ ảnh bằng Multimodal Decision" if visual else "",
        "reason": reason,
    }
