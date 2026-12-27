# SovereignAgent — Hướng dẫn dựng Docker image & đóng gói nộp bài (Track 2 - Vòng 2)

Tài liệu này hướng dẫn dựng Docker image và tự kiểm chứng gói nộp bài (`code.zip` và `image.tar.gz`) cho **VNPT AI Hackathon 2026 — Track 2: The Builder (Vòng 2 - Private Test)**.

## 1. Cấu trúc gói nộp `code.zip`

```text
.
├── submission.json          # Khai báo lớp agent: sovereign_agent.agent:SovereignAgent
├── Dockerfile               # Dockerfile chính thức đã dùng để dựng image nộp
├── requirements.txt         # Danh sách thư viện (bắt buộc có harbor==0.27.0)
├── README.md                # File hướng dẫn này
├── bao_cao_ky_thuat.pdf     # Báo cáo kỹ thuật (<= 5 trang)
└── sovereign_agent/         # Mã nguồn harness (khớp từng file với /harness/sovereign_agent trong image)
    ├── __init__.py
    ├── agent.py
    ├── config.py
    ├── llm.py
    ├── prompts.py
    ├── requirements.txt
    ├── tools.py
    └── trajectory.py
```

> **Lưu ý bảo mật:** Tuyệt đối **không** đưa `.env.team`, `api-keys.json` hay bất kỳ khóa API/thông tin bí mật nào vào thư mục này, `code.zip` hay Docker image.

---

## 2. Dựng Docker image từ mã nguồn

Trên Windows, chạy toàn bộ lệnh bên dưới trong **terminal WSL (Ubuntu)** (không chạy trong PowerShell hay CMD) tại thư mục gốc chứa `Dockerfile` và `submission.json`:

```bash
docker build --platform linux/amd64 -t sovereign-harness:v1 .
```

*(Đội có thể đặt tên tag khác miễn không bắt đầu bằng `btc-` hay `doi/` và không trùng tên image nền như `python` hay `ubuntu`.)*

---

## 3. Tự kiểm tra image theo đúng giới hạn Vòng 2

Chạy kiểm tra import lớp `SovereignAgent` dưới cấu hình hộp cát giống hệt môi trường chấm Vòng 2 (không mạng, hệ thống file chỉ đọc, người dùng `uid 65534`, 2 vCPU, 4 GB RAM):

```bash
docker run --rm --network none --read-only --user 65534:65534 \
  --tmpfs /tmp:size=1g --tmpfs /work:size=1g -e HOME=/work \
  --cap-drop ALL --security-opt no-new-privileges --memory 4g --cpus 2 \
  -e LITELLM_LOCAL_MODEL_COST_MAP=True --entrypoint python sovereign-harness:v1 -c "
import importlib, importlib.metadata, platform
from harbor.agents.base import BaseAgent
m, c = 'sovereign_agent.agent:SovereignAgent'.split(':')
cls = getattr(importlib.import_module(m), c)
assert issubclass(cls, BaseAgent), 'lớp agent phải là lớp con BaseAgent'
print('OK', platform.python_version(), 'harbor', importlib.metadata.version('harbor'))
"

docker image inspect -f '{{.Architecture}} {{.Config.WorkingDir}}' sovereign-harness:v1
```

**Kết quả mong đợi:**
- Dòng 1: `OK 3.12.x harbor 0.27.0`
- Dòng 2: `amd64 /harness`

Kiểm tra nhanh thêm rằng mã nguồn trong `sovereign_agent/` khớp 100% với `/harness/sovereign_agent/` trong image và mọi thư viện offline import thành công:

```bash
docker run --rm --network none --read-only --user 65534:65534 \
  --tmpfs /tmp:size=1g --tmpfs /work:size=1g -e HOME=/work \
  --entrypoint python sovereign-harness:v1 -c "
import openai, PIL, openpyxl, pymupdf, docx, bs4, lxml
print('ALL OFFLINE LIBS OK')
"
```

---

## 4. Xuất `image.tar.gz`, đóng gói `code.zip` và tính SHA-256

### Cách tự động (khuyến nghị)
Từ WSL trong thư mục `d:\hackathon` (`/mnt/d/hackathon`), chạy script đóng gói trọn gói:

```bash
bash submission_tools/pack_v2.sh sovereign-harness:v1
```

Script sẽ tự động:
1. Đồng bộ mã nguồn mới nhất từ `kit/sovereign_agent/` sang `submission/sovereign_agent/` (loại sạch `__pycache__` / `*.pyc`).
2. Quét kiểm tra không có `.env.team` hay khóa API rò rỉ.
3. Dựng Docker image `linux/amd64` và chạy bộ kiểm tra hộp cát Vòng 2 của BTC.
4. Đối chiếu SHA-256 từng file trong `sovereign_agent/` giữa thư mục nộp và bên trong image.
5. Tạo `dist/code.zip` (kiểm tra `<= 1 GB`) và `dist/image.tar.gz` (kiểm tra `<= 2 GB`) rồi in mã `sha256sum`.

### Cách thủ công (tại thư mục `submission/`)
```bash
# 1. Xuất image.tar.gz (đảm bảo <= 2 GB)
docker save sovereign-harness:v1 | gzip > ../dist/image.tar.gz

# 2. Đóng gói code.zip (đảm bảo <= 1 GB, không chứa __pycache__ hay .env*)
zip -r ../dist/code.zip submission.json Dockerfile requirements.txt README.md bao_cao_ky_thuat.pdf sovereign_agent \
  -x "*/__pycache__/*" "*.pyc"

# 3. Tính mã sha256 để điền lên Portal
sha256sum ../dist/image.tar.gz ../dist/code.zip
```

---

## 5. Checklist trước khi nộp lên Portal (31/12/2026, 00:00–23:59)

- [ ] Đã điền đầy đủ thông tin đội & điểm Vòng 1 vào `bao_cao_ky_thuat.pdf` và kiểm tra số trang `<= 5`.
- [ ] `submission.json` nằm ở gốc `code.zip` và đúng `"sovereign_agent.agent:SovereignAgent"`.
- [ ] Mọi file trong `sovereign_agent/` của `code.zip` khớp từng byte với `/harness/sovereign_agent/` trong `image.tar.gz`.
- [ ] Không có API key / `.env.team` trong `code.zip` hoặc image.
- [ ] Đã tải `code.zip` và `image.tar.gz` lên Google Drive, bật chia sẻ **"Bất kỳ ai có đường liên kết"** (quyền xem), điền link trực tiếp tới từng file (`/file/d/...`) và đúng mã `sha256sum` lên Portal.
