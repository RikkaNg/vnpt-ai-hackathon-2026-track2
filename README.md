# VNPT AI Hackathon 2026 — Track 2: The Builder (`SovereignAgent`)

Harness AI Agent tự chủ (`sovereign_agent.agent:SovereignAgent`) xây dựng trên nền Harbor `0.27.0` và 3 mô hình VNPT AI (`v-pro`, `v-swift`, `v-flash`).

## Cấu trúc chính

- `kit/sovereign_agent/`: Mã nguồn harness chính:
  - `config.py`: Ánh xạ động `VNPTAI_MODELS` (tương thích Vòng 1 & Vòng 2) và cấu hình vận hành.
  - `llm.py`: `LLMClient` (`AsyncOpenAI`) + `GlobalRatePacer` điều tiết request/token theo cửa sổ trượt 60s.
  - `trajectory.py`: Ghi `trajectory.json` chuẩn `ATIF-v1.8` (Harbor `0.27.0`) sau từng bước kèm `response_id`.
  - `tools.py`: Bộ công cụ offline phía harness + container (`run_shell`, `read_file`, `write_file`, `inspect_document` PDF/XLSX/DOCX, `inspect_image` hỗ trợ crop + crosscheck + PDF page, `run_harness_python` kèm kiểm chứng Excel bằng LibreOffice, `gui_screenshot` lưới tọa độ 1280×720, `gui_action` chuỗi thao tác nối tiếp, `finish`).
  - `prompts.py`: System prompt chuyên biệt cho chế độ CLI/Data/Web và chế độ GUI Desktop.
  - `agent.py`: Lớp `SovereignAgent(BaseAgent)` với nén ngữ cảnh, chống lặp, tự kiểm chứng lần cuối bằng `v-pro`.
- `COMPETITION_RULES.md`: Tổng hợp thể lệ và quy định cuộc thi.

## Bảo mật
- **Không bao giờ** commit `api-keys.json` hoặc `kit/.env.team` vào git (đã chặn cứng trong `.gitignore`).
- Khi chạy local, tạo `kit/.env.team` theo hướng dẫn của BTC (`VNPTAI_API_KEY`, `VNPTAI_BASE_URL`, `VNPTAI_MODELS`).
