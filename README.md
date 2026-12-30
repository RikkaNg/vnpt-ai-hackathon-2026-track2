# VNPT AI Hackathon 2026 — Track 2: The Builder (`SovereignAgent`)

Harness AI Agent tự chủ (`sovereign_agent.agent:SovereignAgent`) xây dựng trên nền Harbor `0.27.0` và 3 mô hình VNPT AI (`v-pro`, `v-swift`, `v-flash`), tương thích vận hành ngoại tuyến chuẩn Vòng 1 & Vòng 2.

---

## Tiến trình cập nhật & Kết quả đánh giá

### 1. Điểm kiểm thử trên bộ nhiệm vụ mẫu có bộ chấm (`tasks/examples/`)

| Phiên bản / Đợt chạy | Ngày | Phạm vi | Điểm (`reward`) | Đạt 1.0 (`f`) | Partial (`p`) | Integrity Gate (`g`) | Token (in / out) | Cập nhật trọng tâm đi kèm |
|---|---|---|---:|---:|---:|---:|---:|---|
| `v0.1.0` — `test_examples_v1` | 25/12 | 6/6 task (`d1..d6`) | **0.833** | 5/6 (83.3%) | 0.833 | **1.00** | 1.16M / 108K | Phiên bản nền tảng: vòng lặp ReAct, 9 công cụ offline phía harness, tường lửa thư mục gốc, ATIF-v1.8. Rớt `d3` do `deadline`. |
| `v0.1.0` — `test_examples_v2` | 25/12 | 2/2 hồi quy (`d3`, `d4`) | **1.000** | 2/2 (100%) | 1.000 | **1.00** | 654K / 33K | Tối ưu xử lý dữ liệu cũ & đọc hóa đơn Vision → hoàn thiện 6/6 dạng bài mẫu. |
| `v0.2.0` — `test_examples_v3` | 26/12 | 6/6 task (`d1..d6`) | **0.753** | 4/6 (66.7%) | 0.839 | **1.00** | 1.57M / 71K | Bổ sung `GlobalRatePacer`, hỗ trợ `x11_screen` (12 task `DISPLAY=:99`), `update_brief`, nén ngữ cảnh bảo vệ quy chế. |
| `v0.2.0` — `test_examples_v3d` | 26/12 | 2/2 hồi quy | **1.000** | 2/2 (100%) | 1.000 | **1.00** | 610K / 49K | Tinh chỉnh timeout & pacer sau vòng tinh lọc `v3b`/`v3c` (0.143 → 0.330 → **1.000**). |
| `v0.3.0` — `test_check_before_b7` | 27/12 | 6/6 task (`d1..d6`) | **0.896** | 5/6 (83.3%) | **0.958** | **1.00** | 1.40M / 117K | Bật Planner có điều kiện, rà soát ngữ nghĩa trước `finish`, nén lịch sử an toàn, khóa khẩn cấp ≤60s/45s, `6/6` kết thúc sạch (`finished`). |

### 2. Tiến độ chạy Batch Vòng 1 (Public Test — 100 nhiệm vụ)

> Bộ Public Test không kèm verifier cục bộ nên điểm chính thức chỉ chấm trên Portal BTC; bảng dưới ghi nhận tỷ lệ hoàn thành (`finished_ok`), thời gian trung bình và phân bổ mô hình thực tế của từng batch.

| Batch | Phiên bản | Ngày chạy | Hoàn thành (`finished_ok`) | Thời gian TB | Tổng token | Phân bổ 3 mô hình | Điểm Portal | Ghi chú kỹ thuật |
|---|---|---|---:|---:|---:|---|---|---|
| `b0001`–`b0003` | `v0.1.0` | 25–26/12 | Chạy thử (3–6 task) | ~398s | ~2.6M | Chủ yếu `v-pro` | — | Phát hiện lỗi đọc ảnh lặp bước, thiếu điều tiết rate-limit 429 và thiếu hỗ trợ X11. |
| `b0004` (`batch_b0004.zip`) | `v0.2.0` | 26/12 | **57 / 100** | 436s | 29.75M | `pro` 17.31M · `swift` 8.29M · `flash` 4.15M | *(Cập nhật từ Portal)* | Batch đủ 100 task đầu tiên; còn 43 task chạm `budget_exceeded`/`deadline` (chủ yếu `d4`, `d5`, `d1` tồn kho & GUI). |
| `b0006` (`batch_b0006.zip`) | `v0.2.5` | 26–27/12 | **96 / 100** | **363s** | 40.31M | `pro` 28.05M · `swift` 10.53M · `flash` 1.73M | *(Cập nhật từ Portal)* | **Bước nhảy lớn (+39 task xong, giảm 73s/task):** `d1`, `d2`, `d4`, `d6` đạt **100%** xong (`17/17`, `17/17`, `16/16`, `17/17`), `d5` 15/16, `d3` 14/17. Chỉ còn 4 task chạm timeout. |
| `b0007` (`batch_b0007.zip`) | `v0.3.0` | 27/12 | **94 / 100** | 379s | 36.79M | `pro` 21.81M · `swift` 13.34M · `flash` 1.64M | **67.1** | Áp dụng `v0.3.0` (Planner có điều kiện, `reasoning_execution="low"` cho CLI, OCR cache, semantic review); `d2`/`d5`/`d6` đạt 100% xong. |
| `b0014` (`batch_b0014.zip`) | `v0.3.0+` | 27–28/12 | **96 / 100** | **357s** | **36.11M** | `pro` 21.34M · `swift` 12.67M · `flash` 2.10M | **72.7** | **Mốc cao nhất (+5.6 điểm vs `b0007`):** bổ sung circuit breaker theo model, tắt Planner mặc định (-10s/task), nâng cấp `tools.py`; `d1` (17/17), `d2` (17/17), `d4` (16/16), `d6` (17/17) đạt **100%**, `d3` 15/17, `d5` 14/16. |

### 3. Nhật ký nâng cấp chính (`v0.1.0` → `v0.3.0`)

- **`v0.1.0` (25/12) — Nền tảng SovereignAgent:**
  - Kế thừa `BaseAgent` (Harbor `0.27.0`), `ModelRegistry` ánh xạ động hậu tố `v-pro`/`v-swift`/`v-flash` (không phụ thuộc thứ tự `VNPTAI_MODELS` giữa Vòng 1 & Vòng 2).
  - Bộ công cụ xử lý ngoại tuyến phía harness (`inspect_document`, `inspect_image` hỗ trợ `crop_box` + đối chiếu chéo song song `v-pro`/`v-swift`, `run_harness_python` + kiểm chứng công thức Excel qua LibreOffice, `gui_screenshot` lưới 100px + zoom 2×, `finish` tự kiểm JSON/CSV/XLSX).
  - Chuẩn bị sẵn bộ đóng gói Vòng 2 (`submission/Dockerfile`, `submission/submission.json`, `submission/bao_cao_ky_thuat.pdf`, `submission_tools/pack_v2.sh`).
- **`v0.2.0` → `v0.2.5` (26/12) — Tăng tốc & ổn định từ 57/100 lên 96/100 task xong (`b0006`):**
  - `GlobalRatePacer` điều tiết cửa sổ trượt 60 giây với cơ chế đặt trước `est_tokens` (in-flight reservation) và `finalize_usage`, kết hợp fallback `pro → swift → flash` khi gặp 429/5xx/timeout.
  - Bổ sung công cụ **`x11_screen`** cho nhóm 12 task Desktop X11 (`DISPLAY=:99` / `xdotool`) và gộp chuỗi nhiều thao tác trong 1 lần gọi `gui_action`.
  - Bổ sung **`update_brief`** ghim quy chế/tiến độ vào system prompt, **OCR cache** lưu `.md` tại `/tmp/_ocr_cache/` tránh đọc lại tốn token, chế độ lọc nhanh PDF/XLSX/DOCX 0-token (`query`) và chế độ ảnh nhanh (`fast=True`).
  - Thực thi song song thật (`asyncio.gather`) cho các tool chỉ-đọc; thêm **chụp SHA-256 thư mục nguồn** ở đầu task để `finish()` kiểm chứng Integrity Gate trước khi kết thúc.
  - Mốc **khẩn cấp ≤45–60s**: khóa các tool đọc/khám phá mới, ép chốt và ghi đầu ra hợp lệ kịp trước deadline 600s.
- **`v0.3.0` (27/12) — Nâng độ chính xác nghiệp vụ (`test_check_before_b7`: `p = 0.958`, `reward = 0.896`):**
  - **Planner nhẹ có điều kiện (`_should_use_planner`, `_plan_task`):** tự bật 1 lượt lập kế hoạch cấu trúc cho task CLI phức tạp (đề dài, nhiều nguồn đối chiếu/đầu ra) và ghim vào system prompt.
  - Giữ `reasoning_execution = "low"` trên luồng CLI (`v-pro`) để giảm sai sót khi viết script/áp quy chế; chỉ tràn tải chủ động sang `v-swift`/`v-flash` ở chế độ khẩn cấp hoặc bước GUI/X11 cơ học.
  - **Tự rà soát ngữ nghĩa (`_semantic_review`)** tối đa 1 lần trước khi `finish()` (khi còn >75s) để bắt lỗi thiếu trường/sai quy chế.
  - Nén ngữ cảnh bảo vệ kết quả `inspect_document` (quy chế/bảng biểu) và chỉ nén khi lịch sử vượt ngưỡng, kèm công cụ theo dõi tiến độ theo domain [submission_tools/check_job.py](submission_tools/check_job.py).
- **`v0.3.0+` (27–28/12) — Tối ưu ổn định & đạt 72.7 điểm Public (`b0014`, 96/100 hoàn thành, TB 357s):**
  - Bổ sung **circuit breaker theo model** trong `llm.py` & `config.py` (tự khóa tạm 3–15 phút nếu 1 model gặp 429/timeout liên tiếp để đi thẳng model dự phòng, tránh mất ~20s/bước thử lại vô ích).
  - Tắt mặc định Planner (`planner_enabled = False`) sau đánh giá trên `b0007` giúp tiết kiệm ~10s/task, kết hợp nâng cấp bộ công cụ trong `tools.py` và đồng bộ 100% SHA-256 giữa `kit/sovereign_agent/` và `submission/sovereign_agent/`.

---

## Cấu trúc thư mục

- `kit/sovereign_agent/`: Mã nguồn harness chính:
  - `config.py`: Ánh xạ động `VNPTAI_MODELS` và tham số vận hành (`v0.3.0`).
  - `llm.py`: `LLMClient` (`AsyncOpenAI`) + `GlobalRatePacer` điều tiết theo cửa sổ trượt 60s và fallback đa mô hình.
  - `trajectory.py`: Ghi `trajectory.json` chuẩn `ATIF-v1.8` sau từng bước kèm `response_id`.
  - `tools.py`: Bộ công cụ ngoại tuyến phía harness + container (`run_shell`, `read_file`, `write_file`, `inspect_document`, `inspect_image`, `run_harness_python`, `gui_screenshot`, `gui_action`, `x11_screen`, `update_brief`, `finish`).
  - `prompts.py`: System prompt chuyên biệt cho CLI/Data/Web và GUI Desktop.
  - `agent.py`: Lớp `SovereignAgent(BaseAgent)` với Planner có điều kiện, nén ngữ cảnh, chống lặp, kiểm chứng SHA-256 & rà soát ngữ nghĩa.
- `submission/`: Hồ sơ đóng gói sẵn cho Vòng 2 (`Dockerfile`, `submission.json`, `requirements.txt`, `README.md`, `bao_cao_ky_thuat.pdf`, `sovereign_agent/`).
- `submission_tools/`: Công cụ tạo báo cáo PDF (`build_report.py`, `bao_cao_ky_thuat.html`), đóng gói tự động WSL (`pack_v2.sh`) và kiểm tra tiến độ batch (`check_job.py`).
- `COMPETITION_RULES.md`: Tổng hợp thể lệ và quy định cuộc thi.

---

## Bảo mật
- **Tuyệt đối không** commit `api-keys.json`, `kit/.env.team` hay dữ liệu job/task vào git (đã chặn cứng trong `.gitignore`).
- Khi chạy local, tạo `kit/.env.team` theo hướng dẫn của BTC (`VNPTAI_API_KEY`, `VNPTAI_BASE_URL`, `VNPTAI_MODELS`).
