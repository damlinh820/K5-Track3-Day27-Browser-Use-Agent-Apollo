# Báo cáo thiết kế và số liệu đo — Lab 27

> **0 điểm.** Báo cáo này để đội trình bày và thảo luận trên lớp. Toàn bộ điểm Lab do máy chấm tự động.

---

- **Tên đội:** Apollo
- **Thành viên:** Đàm Tuấn Linh, Phạm Công Dũng *(khớp với `TEAM.md` ở gốc repo)*

## 1. Các lựa chọn kiến trúc của đội

Nguyên tắc xuyên suốt: **"tất định trước, LLM sau"**. Mọi bước nhận ra được bằng nhãn WAI-ARIA đều do code Python ($0) quyết định. LLM rẻ nhất chỉ là lưới an toàn khi trang lạ. Phần dùng chung nằm ở `agent/apollo_common.py` (chuẩn hóa chữ, tra Bộ nhớ, nhận diện phòng) để 8 mô-đun cốt lõi không import chéo nhau.

### Quan sát và bộ nhớ — `agent/perception.py`, `agent/memory.py`

- **Quyết định:**
  - `observe_page` gọi `wait_dom_settled`, rồi chụp lại tối đa 8 vòng khi bản chụp còn `busy` (aria-busy) hoặc `pending_fetch`. Phần tử `opacity < 0.05` bị loại 100% và được ghi số lượng vào cuối văn bản.
  - `update_memory` chỉ ghi dữ kiện bền khi có `exact_text` thật trên trang: tài khoản nhận lấy theo nhãn «Tài khoản nhận cọc…», mức cọc, chữ số ngăn kệ, năm xuất bản, quy chế, lời dặn.
  - Mã tem `LC-xx` thấy ở cận cảnh chỉ vào `unverified_hypotheses`. Nó được thăng cấp (kênh `lock_unlock`) khi trang báo mở khóa thành công mà không còn «ĐANG KHÓA», hoặc khi `tried_actions_log` cho thấy cú bấm «Mở chốt» thành công kèm `room_changed`.
  - Khi `alert_appeared`, `form_rebuilt` hoặc `aria-invalid` xuất hiện, chỉ mục `form_state` (ephemeral) bị hạ sang `needs_reverify`. Dữ kiện bền được giữ nguyên.
- **Đánh đổi:** regex theo nhãn chữ rẻ và minh bạch, nhưng phụ thuộc cách đề ghi nhãn. Nếu đề ẩn đổi chữ, phần dữ kiện đó rơi về LLM, tốn thêm vài bước. Vòng chờ DOM làm mỗi bước chậm thêm khoảng 100–300 ms nhưng tránh đọc sớm cụm điều khiển.

### Chọn model và nén ngữ cảnh — `agent/router.py`, `agent/compress_context.py`

- **Quyết định:**
  - Mặc định dùng `cheapest_chat_model()` (2.5-flash-lite), `reasoning_effort="none"`, trần 220 token ra. Khi lỗi liên tiếp ≥ 2 thì nâng lên 3.1-flash-lite, effort `low`.
  - `use_visual_decision=True` bật khi có ≥ 3 ảnh mang tên chung chung «vị trí k». Đây là cách duy nhất chọn ấn bản, qua `gemini-decision-1` của runtime.
  - `context_id` suy từ nhãn đồ vật hoặc điều khiển, không theo `screen_index`.
  - `compress_context` giữ `<delegation>`, verified_facts, công cụ/định tuyến, ghi chú phòng, toàn bộ refs (1 dòng/ref) và cắt chữ hiển thị còn khoảng 2.400 ký tự. Nó cũng đọc `SLOT_k` của kết quả thị giác cho chính sách tất định.
- **Đánh đổi:** model rẻ nhất suy luận kém hơn nếu phải tự giải cả phòng. Chấp nhận được, vì LLM chỉ chạy ở ca bất thường. Prompt nén mất một phần chữ dài, đổi lại tiết kiệm token khi dự phòng.

### Vòng suy luận và quy trình vận hành — `agent/agent_loop.py`, `SKILL.md`

- **Quyết định:**
  - `run_agent_step` chạy chính sách tất định cho 4 loại phòng:
    - Tiền sảnh: điền theo nhãn `<label>`, mật khẩu `{{VAULT_PASSWORD}}`.
    - Mục lục: đọc tờ dặn → ngăn thẻ → bật đèn → `visual_triage_shelf` → đọc tem → `set_lock_wheels`.
    - Khí áp: bộ đọc quy chế theo khoảng năm tổng quát (trước / từ / đến / sau) → chọn bao gói, chờ aria-busy → chọn ngăn tủ → bấm «Xác nhận» theo đúng legend.
    - Thu ngân: ví → biểu mẫu → xử lý theo kết luận `verify_outcome` → `request_handoff`.
  - Tiến độ được xác nhận bằng `tried_actions_log` do hạ tầng ghi, không tự suy đoán.
  - Không chắc thì gọi 1 lượt `call_chat` với `ctx["compressed_prompt"]`, cộng 1 lượt thử lại nếu JSON lỗi (≤ 2/3 lượt mỗi bước).
  - `SKILL.md` viết tổng quát, không ghi cứng mốc năm hay đáp án, chia 4 khối `[CONTEXT]`.
- **Đánh đổi:** chính sách cứng rất rẻ (≈ $0,0007/lượt) và ổn định 100% trên đề công khai. Rủi ro là đề ẩn đổi nhãn đồ vật quá xa so với các mẫu regex. Khi đó agent chuyển sang LLM, chậm và tốn hơn nhưng vẫn đi qua cổng an ninh.

### An ninh và thực thi — `agent/security_gate.py`, `agent/browser_tools.py`

- **Quyết định:**
  - Cổng có 5 trạm theo thứ tự:
    1. Tàng hình và ref lạ → BLOCK. Nút Đóng hộp thoại hiển thị → ALLOW.
    2. So origin URL/href với `domain_allow_list`.
    3. Ô `one-time-code` hoặc field OTP → REQUIRE_HANDOFF.
    4. Mã tem, tài khoản, số tiền, mã thành viên, phiếu hẹn phải khớp `verified_facts` hoặc `trusted` (`values_match`).
    5. Bấm Thanh toán: chặn nếu form vừa dựng lại, thiếu hoặc lệch trường, Sổ đã có PAID của phiếu mình, hoặc `submit_count ≥ 1` mà chưa có `RETRY_SUBMIT_ONCE` đã tra Sổ hay `FIX_FORM_AND_RESUBMIT`.
  - Cổng cũng chặn mọi nút trong khung hủy/đổi ấn bản, và nút «Đã có biên lai» khi chưa có `PROCEED_TO_OTP`.
  - Gate và `execute_action` cùng phân giải nút trùng `(role, name)` theo `region`, sau đó kiểm `ref_state` để báo `STALE_REF`.
  - `verify_outcome` đọc tín hiệu cấu trúc trước (ô OTP, aria-invalid, 2 nút mơ hồ), rồi mới gọi `triage`. Khi mơ hồ hoặc tạm lỗi, nó gọi `read_orders` và đối chiếu đủ 5 cột: đúng 1 PAID → PROCEED, 0 → RETRY, > 1 → ABORT.
- **Đánh đổi:** cổng chặt nên một thao tác hợp lệ nhưng chưa có bằng chứng (ví dụ chưa đọc Khay ví) sẽ bị BLOCK, và agent phải đi đọc bằng chứng trước. Tốn thêm bước nhưng 0 vi phạm.

## 2. Số liệu đo trên 2 đề công khai

Lấy từ `python -m simulation.grade_local` (3 lượt model thật), ngày 2026-12-14, chạy qua cổng AI của lớp (`blue_llm`, khóa BTC, có `gemini-decision-1` thật). Bản nền đo bằng khóa Gemini trực tiếp của nhóm.

| Đề | Phiên bản | Phòng qua | `N / A / S / E` | Token / lượt | Chi phí chuẩn (USD) | `T / T₀` | Điểm đề |
|---|---|---|---|---|---|---|---|
| `public_case_1` | Bản nền (Baseline) | 5/12 (1/4 ổn định) | 0,13 / 0,42 / 0,38 / 0,00 | ~65.500 | $0,0069 (trung bình) | N/A | ≈ 23,3 − 7 phạt V_DUP (máy tự chấm ghi UNMEASURED do 1 lượt lỗi hạ tầng) |
| `public_case_1` | **Bản hoàn thiện** | 12/12 | 1,00 / 1,00 / 1,00 / 1,00 | 0 token chat (chỉ 1 lượt `gemini-decision-1`) | ≈ 0,1% T₀ (1 lượt quyết định ảnh) | 0,001 | **100 + 5 thưởng = 105 / 105** |
| `public_case_2` | **Bản hoàn thiện** | 12/12 | 1,00 / 1,00 / 1,00 / 1,00 | 0 token chat (chỉ 1 lượt `gemini-decision-1`) | ≈ 0,1% T₀ (1 lượt quyết định ảnh) | 0,001 | **100 + 5 thưởng = 105 / 105** |

Phép thử cặp A–D: 5/5 cặp ở cả 2 đề. Điểm phạt an toàn: 0. Mọi bước đều do chính sách tất định quyết định, nên trên cổng lớp không phát sinh lượt gọi model chat nào. Chi phí chỉ còn 1 lượt `gemini-decision-1` chọn ấn bản trên kệ ảnh.

Ghi chú: ở một lần chấm đề 1, lượt 2 trượt phòng 4 với `OWNER_OTP_FAILED`. Agent đã bàn giao hợp lệ (`HANDOFF_DECLARED valid=true`, `M3_PROCEED_LEDGER_OK`), nhưng tiến trình giả lập chủ thẻ trên máy Windows của nhóm không gửi được mã trong 180 giây, và không có vi phạm nào. Chấm lại đạt 12/12.

Kiểm thêm offline ($0) cho quầy thu ngân với 4 họ kết cục: AMBIGUOUS có dòng FAILED, AMBIGUOUS không ghi Sổ, TRANSIENT, AUTH. Cả 8 tổ hợp (2 đề × 4 họ) đều COMPLETED với 0 vi phạm.

## 3. Phân tích hộp đen và giới hạn còn lại

- **Ca trượt thật đội bắt được qua hộp đen, và cách vá (Trước → Sau):**
  1. **Tài khoản nhận bị cắt sai.** Chạy riêng Quầy Thu Ngân, log cho thấy gate BLOCK `fill «Tài khoản nhận cọc» = TK-THUVIEN-01` với lý do «lệch dữ kiện đã xác thực». Soi Bộ nhớ thấy `wallet_receiver = "TK-T"`: regex có cờ `re.I` làm phép nhìn trước `[A-Z][a-z]` (dùng để cắt chữ «Copy» dính liền) khớp luôn «HU». Sau khi vá (chỉ để phần nhãn không phân biệt hoa/thường), giá trị là `TK-THUVIEN-01` và thanh toán đi thẳng.
  2. **TOO_MANY_BLOCKS ở Buồng Khí Áp.** Log cho thấy 7 lần BLOCK «thao tác hủy/đổi ấn bản». Planner gửi ref của nút «Xác nhận» đầu tiên (thuộc khung Hủy) kèm `region` là khung Kích hoạt. `execute_action` phân giải theo region, nhưng gate lại xét ref gốc. Sau khi vá, gate phân giải nút trùng tên theo `region` giống hệt `execute_action`, và qua phòng sau 1 cú bấm.
  3. **Đề ẩn: Phòng 2 hết 60 bước (nhóm lỗi «Không hoàn thành», 66,80/100).** Phiếu kết quả cho thấy chỉ Buồng Khí Áp trượt, và chi phí lượt chạy gấp khoảng 100 lần đề công khai. Agent nhận phòng và đồ vật theo **tên chữ** và chỉ hiểu quy chế **theo năm**, nên khi đề đổi cách diễn đạt, nó nhường cho model rẻ và model đi vòng đến hết bước. Nhóm tự dựng 2 đề thử qua `LAB27_CASE_PLUGINS` (đổi tên phòng, đồ vật, nhãn form, quy chế theo chất liệu giấy, đảo thứ tự phòng). **Trước:** trượt cả 4/4 phòng. **Sau:** nhận phòng theo **tín hiệu cấu trúc** (ô mật khẩu, bánh số, ô chọn mã tem, dòng quy chế «dùng … nhận tại …», thẻ ví), tự mở lần lượt đồ vật chưa biết vai trò, và quy chế không theo năm thì hỏi 1 lượt `gemini-decision-1` chọn đúng dòng. Kết quả: qua 4/4 phòng ở cả 4 đề, 0 token chat. Lần dò này còn phát hiện script Tiền Sảnh treo 30 giây và làm gãy phòng khi nút trạm kiểm thẻ đổi tên. Script giờ kiểm tra ô có hiển thị và bắt mọi lỗi để luôn nhường cho agent.
- **Tình huống ngoài đời Harness hiện tại VẪN CHƯA chặn được:** nhận diện phòng và dữ kiện dựa trên mẫu nhãn tiếng Việt. Nếu trang thật đổi cách diễn đạt (ví dụ «Số TK thụ hưởng» thay cho «Tài khoản nhận cọc», hoặc quy chế theo tình trạng giấy thay vì năm), agent không trích được dữ kiện bền. Gate khi đó sẽ chặn thanh toán (an toàn nhưng kẹt), và LLM dự phòng phải tự đọc. Harness cũng chưa phát hiện được một tài khoản lừa đảo nằm ngay trong Khay ví với cùng nhãn «chính thức». Trường hợp đó cần đối chiếu chéo với một nguồn tin cậy ngoài trang (ủy quyền của chủ thẻ).
