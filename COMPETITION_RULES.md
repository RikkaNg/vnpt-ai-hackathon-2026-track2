# Thể lệ & Quy định Cuộc thi — VNPT AI Hackathon 2026 (Track 2: The Builder)

> Tài liệu này tổng hợp bộ luật chính thức của cuộc thi để mọi agent / phiên làm việc luôn tuân thủ nghiêm ngặt, tuyệt đối không vi phạm quy chế.

---

## 1. Thể lệ cuộc thi

- **Mục tiêu Track 2:** Đánh giá năng lực xây dựng hệ thống AI Agent (Harness) có khả năng tự chủ thực hiện các nhiệm vụ thực tế trên môi trường máy tính.
- **Vai trò của đội thi:** Xây dựng Harness sử dụng các mô hình AI của VNPT AI kết hợp công cụ để phân tích yêu cầu, lập kế hoạch, thực hiện thao tác và hoàn thành nhiệm vụ nhiều bước một cách tự động.
- **Nhiệm vụ (Task):** Mỗi nhiệm vụ được mô tả bằng tiếng Việt và chạy trong một Docker container riêng biệt (có thể gồm ứng dụng web, tệp dữ liệu, hình ảnh, tài liệu PDF hoặc giao diện đồ họa GUI).
- **Cơ chế thực thi:** Harness tiếp nhận đề bài, điều phối mô hình AI và các công cụ (shell, đọc/xử lý tệp, phân tích ảnh, tương tác web app hoặc thao tác GUI).
- **Kết quả thực thi:** Harness phải tạo ra và lưu kết quả trực tiếp trong môi trường thực thi theo đúng yêu cầu từng nhiệm vụ.
- **Cơ chế đánh giá (Grader):**
  - Bộ chấm điểm chấm dựa trên **kết quả thực tế để lại trong môi trường** (ví dụ tệp đầu ra tại `/app/output/` hoặc dữ liệu đã cập nhật trên ứng dụng web).
  - **Không** dùng nội dung phản hồi hay thông báo hoàn thành của Harness làm căn cứ chấm điểm.

---

## 2. Quy định công nghệ & Phạm vi

- **Mô hình AI:**
  - Mọi yêu cầu gọi mô hình **bắt buộc đi qua gateway của BTC bằng API key của đội**.
  - Được chọn và kết hợp **3 mô hình VNPT AI do BTC cung cấp** (`vnptai-hackathon-2026/v-flash`, `vnptai-hackathon-2026/v-swift`, `vnptai-hackathon-2026/v-pro`).
  - **Cấm tuyệt đối** sử dụng bất kỳ mô hình hay dịch vụ AI nào khác.
- **Thời gian và kết nối:**
  - Mỗi lượt chạy 1 nhiệm vụ tối đa **10 phút (600 giây)**. Hết giờ, bộ chấm đánh giá trạng thái kết quả tại thời điểm dừng.
  - Container nhiệm vụ chỉ được kết nối đến các dịch vụ phục vụ nhiệm vụ và kho gói phần mềm được cho phép (`pip`, `apt`) ở Vòng 1; **ở Vòng 2 không có mạng ngoài (kể cả PyPI và Debian)**, công cụ cần thêm phải đóng sẵn trong Docker image harness.
- **Nộp bài:**
  - **Vòng 1 (Public Test):** Nộp gói kết quả batch (`batch_<id>.zip`, tối đa 200 MB) tối đa **5 lần mỗi ngày** (giờ Việt Nam). Không chỉnh sửa ZIP hay thư mục job sau khi chạy.
  - **Vòng 2 (Private Test – 31/12/2026, 00:00–23:59):** Nộp tối đa **3 lần** gồm `code.zip` (<= 1 GB) và `image.tar.gz` (<= 2 GB) kèm `submission.json`, `Dockerfile`, `requirements.txt`/`pyproject.toml`, `README.md`, và `bao_cao_ky_thuat.pdf` (<= 5 trang). **BTC chỉ tính lần nộp cuối cùng.**
- **Xếp hạng và xét giải:**
  - Thứ hạng chung cuộc và xét giải chốt theo **tổng điểm Vòng 2**.
  - Nếu bằng điểm, đội nộp phiên bản cuối cùng **sớm hơn** được xếp trên.
  - Phần thuyết trình và trình diễn tại chung kết không tính điểm, không làm thay đổi thứ hạng.

---

## 3. Giai đoạn Public Test (Vòng 1)

### 3.1. Nhiệm vụ
- **Tiếp nhận tài nguyên:** Bộ công cụ dòng lệnh (`track2` / `btc`), bộ **100 nhiệm vụ công khai** (`tasks/public/`) và các nhiệm vụ mẫu kèm bộ chấm điểm (`tasks/examples/`).
- **Phát triển và kiểm thử:** Chủ động xây dựng, hoàn thiện, tối ưu Harness trên máy của đội, không giới hạn số lần chạy thử.
- **Nộp bài đánh giá:** Tối đa **05 lần/ngày**. Mỗi bài nộp phải là kết quả của **một đợt thực thi đầy đủ 100 nhiệm vụ** thuộc Public Test Set, trong đó mỗi nhiệm vụ chỉ được thực thi **01 lượt** trong cùng đợt chạy (không ghép nhiều batch).

### 3.2. Yêu cầu đầu ra & Quy trình nộp bài
1. **Thực thi nhiệm vụ:** Chạy Harness trên toàn bộ 100 nhiệm vụ công khai bằng công cụ dòng lệnh của BTC (`track2 batch run --batch-id <ma_moi> --agent-import-path ...`), mỗi nhiệm vụ đúng 01 lượt trong cùng đợt chạy (nếu đứt giữa chừng dùng `track2 batch resume <ma>`).
2. **Đóng gói kết quả:** Dùng lệnh `track2 submit pack <ma>` để đóng gói thành `batch_<ma>.zip` (<= 200 MB). Tuyệt đối không chỉnh sửa thư mục job hay tệp ZIP sau khi đóng gói.
3. **Nộp bài lên Portal:** Tải tệp ZIP kết quả 100 nhiệm vụ lên Portal.
4. **Báo cáo kỹ thuật (tối đa 5 trang):** Chuẩn bị theo hướng dẫn để phục vụ kiểm tra khả năng tái lập kết quả từ Docker image và mã nguồn đã nộp.

### 3.3. Kết quả & Lưu ý loại trực tiếp
- Xem điểm trực tiếp trên leaderboard (lấy điểm cao nhất trong các batch đã chấm).
- **BẮT BUỘC:** Trong vòng **24 giờ kể từ khi kết thúc Vòng 1**, đội thi phải gửi đầy đủ tài liệu được BTC yêu cầu trong mục “Yêu cầu đầu ra”. Quá thời hạn sẽ **tự động bị loại khỏi cuộc thi**.

---

## 4. Các hành vi dẫn đến bị loại (TUYỆT ĐỐI CẤM)

1. Sử dụng mô hình hay dịch vụ AI ngoài danh sách 3 mô hình VNPT AI qua gateway BTC.
2. Truy cập mạng ngoài phạm vi cho phép.
3. Thay đổi giới hạn hoặc cấu hình chuẩn (`track2.json`, `tasks/`, `CHECKSUMS.json`, `RELEASE`, `IMAGES.txt`).
4. Đọc hay can thiệp vào bộ chấm (`tests/`, verifier).
5. Cài sẵn / hardcode lời giải cho từng nhiệm vụ cụ thể.
6. Làm task GUI không thông qua màn hình (bắt buộc chỉ dùng ảnh chụp màn hình và thao tác chuột/bàn phím qua `http://gui.local:8000`).
7. Đưa API key / `.env.team` vào mã nguồn, git, `code.zip`, Docker image hoặc file kết quả nộp bài.
8. Chỉnh sửa thư mục job hoặc tệp `batch_<id>.zip` sau khi chạy / đóng gói.
