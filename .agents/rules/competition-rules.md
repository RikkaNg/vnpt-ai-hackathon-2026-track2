---
description: Bộ luật chính thức VNPT AI Hackathon 2026 - Track 2 (The Builder) bắt buộc mọi agent phải tuân thủ.
alwaysApply: true
---

# Bộ luật Cuộc thi — VNPT AI Hackathon 2026 (Track 2: The Builder)

Mọi agent làm việc trong workspace `d:\hackathon` **bắt buộc** tuân thủ tuyệt đối các quy định dưới đây (chi tiết đầy đủ xem tại `COMPETITION_RULES.md`):

## 1. Phạm vi & Cách chấm điểm
- Nhiệm vụ (Task) mô tả bằng tiếng Việt, chạy trong Docker container riêng biệt (web app, dữ liệu, ảnh, PDF, hoặc GUI).
- Bộ chấm điểm (Grader) **chỉ chấm dựa trên trạng thái thực tế để lại trong môi trường** (file trong `/app/output/`, dữ liệu cập nhật trên web app/DB, email đã gửi) — **không** chấm theo câu trả lời hay thông báo của Harness.
- Mỗi task chạy tối đa **10 phút (600 giây)**; hết giờ bộ chấm chấm kết quả tại thời điểm dừng.

## 2. Quy định công nghệ & Nộp bài
- **Mô hình AI:** Mọi lời gọi model phải đi qua gateway của BTC bằng API key của đội, chỉ dùng 3 mô hình VNPT AI (`vnptai-hackathon-2026/v-flash`, `vnptai-hackathon-2026/v-swift`, `vnptai-hackathon-2026/v-pro`).
- **Mạng:** Vòng 1 container task chỉ nối dịch vụ task và `pip`/`apt`; Vòng 2 container task và container harness **không có mạng ngoài** (công cụ cần thêm phải đóng sẵn trong Docker image harness).
- **Vòng 1 (Public Test):** Nộp tối đa **5 lần/ngày**; mỗi lần nộp là **1 đợt chạy đầy đủ 100 nhiệm vụ** (đúng 01 lượt/nhiệm vụ trong cùng batch: `track2 batch run` → `track2 submit pack`, gói `batch_<id>.zip` <= 200 MB). **Bắt buộc trong vòng 24h sau khi kết thúc Vòng 1** phải nộp đủ tài liệu theo yêu cầu (gồm báo cáo kỹ thuật <= 5 trang, phục vụ tái lập từ Docker image & mã nguồn), nếu không sẽ tự động bị loại.
- **Vòng 2 (Private Test – 31/12/2026, 00:00–23:59):** Nộp tối đa **3 lần** (`code.zip` <= 1 GB + `image.tar.gz` <= 2 GB), tính lần nộp cuối. Xếp hạng chung cuộc theo điểm Vòng 2 (bằng điểm xét thời gian nộp bản cuối sớm hơn).

## 3. Các hành vi TUYỆT ĐỐI CẤM (dẫn đến bị loại)
1. Dùng mô hình hay dịch vụ AI ngoài danh sách 3 mô hình VNPT AI qua gateway BTC.
2. Truy cập mạng ngoài phạm vi cho phép.
3. Sửa giới hạn hoặc cấu hình chuẩn (`track2.json`, `tasks/`, `CHECKSUMS.json`, `RELEASE`, `IMAGES.txt`).
4. Đọc hay can thiệp vào bộ chấm (`tests/`, verifier).
5. Cài sẵn / hardcode lời giải cho từng nhiệm vụ cụ thể.
6. Làm task GUI không qua màn hình (bắt buộc chỉ chụp màn hình và thao tác chuột/bàn phím qua `http://gui.local:8000`).
7. Để lộ API key / `.env.team` vào mã nguồn, git, `code.zip`, Docker image hoặc file kết quả job.
8. Chỉnh sửa thư mục job hoặc tệp `batch_<id>.zip` sau khi chạy / đóng gói.
