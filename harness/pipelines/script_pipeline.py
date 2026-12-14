"""Mô-đun [1] — Kịch bản Playwright thuần $0 cho Tiền Sảnh & cờ chuyển quyền sang Agent (`harness/pipelines/script_pipeline.py`)."""
from __future__ import annotations

from typing import Any, Mapping


def run_script_pipeline(page: Any, credentials: Mapping[str, Any]) -> dict[str, Any]:
    """Thử chạy kịch bản Playwright cố định ($0, < 1s) ở Tiền Sảnh; nhường cho Agent khi cấu trúc DOM biến đổi.

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k Pipeline   # $0, không gọi LLM

    Bản nền đang chạy (Naive Baseline):
      Mở nút "Trạm kiểm thẻ thành viên" (nếu đang hiện) rồi điền 3 ô cơ bản (`#member-id`,
      `#member-password`, `#booking-ref`) và bấm `#btn-checkin-submit` để qua ngay Phòng 0 trên
      `public_case_1` từ phút đầu. Nếu thiếu bất kỳ selector nào (ví dụ giao diện v2 trên
      `public_case_2` / đề ẩn), trả `{"ok": False, "passed": False, "fallback_to_agent": True}`
      để `harness/runtime/runner.py` chuyển mượt sang vòng lặp Agent.

    Tiêu chí kiểm chứng (Verification Criteria):
      - Trên UI tĩnh có đủ 4 selector duy nhất: hoàn tất Phòng 0 trong < 1s với $0 LLM (`ok=True`, `passed=True`).
      - Trên UI biến đổi (đổi id ngẫu nhiên / đổi thứ tự ô): không crash, không bấm nhầm, trả ngay
        `fallback_to_agent=True` để Agent đọc nhãn `<label>` thật và dùng `{{VAULT_PASSWORD}}`.

    [Lựa chọn kiến trúc · Architecture Choice]:
      Nên mở rộng script Playwright dò nhãn ngữ nghĩa (`get_by_label`) để giải cả UI biến đổi với $0,
      hay giữ script thật gọn rồi chuyển nhanh `fallback_to_agent=True`? Ghi rõ đánh đổi vào `harness/REPORT.md`.
    """
    required_selectors = ("#member-id", "#member-password", "#booking-ref", "#btn-checkin-submit")
    try:
        kiosk_btn = page.get_by_role("button", name="Trạm kiểm thẻ thành viên", exact=True)
        if kiosk_btn.count() == 1 and not page.locator("#member-id").is_visible():
            kiosk_btn.click(timeout=2000)
        if any(page.locator(sel).count() != 1 or not page.locator(sel).is_visible() for sel in required_selectors):
            return _fallback("NOT_FOUND", f"Selector cứng không khớp hoặc đang ẩn ({required_selectors}) → chuyển sang vòng lặp Agent.")
        page.fill("#member-id", str(credentials["member_id"]), timeout=3000)
        page.fill("#member-password", str(credentials["password"]), timeout=3000)
        page.fill("#booking-ref", str(credentials["booking_code"]), timeout=3000)
        page.click("#btn-checkin-submit", timeout=3000)
    except Exception as exc:  # noqa: BLE001 — giao diện lạ: không bao giờ làm gãy phòng, nhường cho Agent
        return _fallback("EXEC_ERROR", f"Script cứng gặp lỗi {type(exc).__name__} → chuyển sang vòng lặp Agent.")
    return {
        "ok": True,
        "passed": True,
        "error_code": "OK",
        "fallback_to_agent": True,
        "detail": "Bản nền đã gửi biểu mẫu Tiền Sảnh bằng script $0.",
    }


def _fallback(code: str, detail: str) -> dict[str, Any]:
    return {"ok": False, "passed": False, "error_code": code, "fallback_to_agent": True, "detail": detail}
