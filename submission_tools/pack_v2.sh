#!/usr/bin/env bash
# Đóng gói và tự kiểm chứng hoàn chỉnh bài nộp Vòng 2 (code.zip + image.tar.gz)
# Chạy trong terminal WSL (Ubuntu):
#   cd /mnt/d/hackathon
#   bash submission_tools/pack_v2.sh sovereign-harness:v1

set -euo pipefail

IMAGE_TAG="${1:-sovereign-harness:v1}"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
KIT_PKG="${ROOT_DIR}/kit/sovereign_agent"
SUB_DIR="${ROOT_DIR}/submission"
DIST_DIR="${ROOT_DIR}/dist"

# Kiểm tra tên image hợp lệ theo mục 5 của BTC
if [[ "${IMAGE_TAG}" == btc-* || "${IMAGE_TAG}" == doi/* || "${IMAGE_TAG}" == python* || "${IMAGE_TAG}" == ubuntu* ]]; then
  echo "[LOI] Ten image '${IMAGE_TAG}' vi pham quy dinh dat ten cua BTC!" >&2
  exit 1
fi

echo "==> [1/7] Dong bo ma nguon sach tu kit/sovereign_agent -> submission/sovereign_agent"
rm -rf "${SUB_DIR}/sovereign_agent"
mkdir -p "${SUB_DIR}/sovereign_agent"
find "${KIT_PKG}" -maxdepth 1 -type f ! -name "*.pyc" ! -name "*.pyo" -exec cp -p {} "${SUB_DIR}/sovereign_agent/" \;
# Đồng bộ requirements.txt ở gốc submission với gói harness
cp -p "${KIT_PKG}/requirements.txt" "${SUB_DIR}/requirements.txt"

echo "==> [2/7] Kiem tra cac file bat buoc & quet ro ri bi mat"
for req in submission.json Dockerfile requirements.txt README.md bao_cao_ky_thuat.pdf; do
  if [[ ! -f "${SUB_DIR}/${req}" ]]; then
    echo "[LOI] Thieu file bat buoc: ${SUB_DIR}/${req}" >&2
    exit 1
  fi
done

if find "${SUB_DIR}" -name ".env*" -o -name "api-keys.json" | grep -q .; then
  echo "[LOI] Phat hien file bi mat (.env* / api-keys.json) trong submission/!" >&2
  exit 1
fi

if grep -rnE "VNPTAI_API_KEY\s*=|sk-[A-Za-z0-9_-]{20,}|api\.genai\.vnpt\.vn" "${SUB_DIR}/sovereign_agent" "${SUB_DIR}/Dockerfile" "${SUB_DIR}/submission.json" >/dev/null 2>&1; then
  echo "[CANH BAO] Phat hien chuoi nghi ngo chua key/URL hardcode trong ma nguon! Hay kiem tra lai." >&2
  exit 1
fi

AGENT_IMPORT_PATH="$(python3 -c "import json; print(json.load(open('${SUB_DIR}/submission.json'))['agent_import_path'])")"
echo "    agent_import_path = ${AGENT_IMPORT_PATH}"

echo "==> [3/7] Dung Docker image (linux/amd64): ${IMAGE_TAG}"
docker build --platform linux/amd64 -t "${IMAGE_TAG}" "${SUB_DIR}"

echo "==> [4/7] Tu kiem image theo dung hop cat Vong 2 cua BTC"
docker run --rm --network none --read-only --user 65534:65534 \
  --tmpfs /tmp:size=1g --tmpfs /work:size=1g -e HOME=/work \
  --cap-drop ALL --security-opt no-new-privileges --memory 4g --cpus 2 \
  -e LITELLM_LOCAL_MODEL_COST_MAP=True --entrypoint python "${IMAGE_TAG}" -c "
import importlib, importlib.metadata, platform
from harbor.agents.base import BaseAgent
m, c = '${AGENT_IMPORT_PATH}'.split(':')
cls = getattr(importlib.import_module(m), c)
assert issubclass(cls, BaseAgent), 'lop agent phai la lop con BaseAgent'
print('OK', platform.python_version(), 'harbor', importlib.metadata.version('harbor'))
import openai, PIL, openpyxl, pymupdf, docx, bs4, lxml
print('ALL OFFLINE LIBS OK')
"

INSPECT_OUT="$(docker image inspect -f '{{.Architecture}} {{.Config.WorkingDir}}' "${IMAGE_TAG}")"
echo "    Image inspect: ${INSPECT_OUT}"
if [[ "${INSPECT_OUT}" != "amd64 /harness" ]]; then
  echo "[LOI] Image inspect khong dung 'amd64 /harness': ${INSPECT_OUT}" >&2
  exit 1
fi

echo "==> [5/7] Doi chieu SHA-256 tung file trong sovereign_agent/ (host vs image)"
HOST_HASHES="$(cd "${SUB_DIR}" && find sovereign_agent -type f | sort | xargs sha256sum)"
IMG_HASHES="$(docker run --rm --network none --read-only --user 65534:65534 --entrypoint sh "${IMAGE_TAG}" -c 'cd /harness && find sovereign_agent -type f | sort | xargs sha256sum')"
if [[ "${HOST_HASHES}" != "${IMG_HASHES}" ]]; then
  echo "[LOI] Ma nguon trong submission/sovereign_agent KHONG KHOP voi /harness/sovereign_agent trong image!" >&2
  diff -u <(echo "${HOST_HASHES}") <(echo "${IMG_HASHES}") || true
  exit 1
fi
echo "    SHA-256 khop 100% tung file!"

echo "==> [6/7] Xuat dist/image.tar.gz va dist/code.zip"
mkdir -p "${DIST_DIR}"
rm -f "${DIST_DIR}/image.tar.gz" "${DIST_DIR}/code.zip"

docker save "${IMAGE_TAG}" | gzip -c > "${DIST_DIR}/image.tar.gz"

(
  cd "${SUB_DIR}"
  zip -r "${DIST_DIR}/code.zip" \
    submission.json \
    Dockerfile \
    requirements.txt \
    README.md \
    bao_cao_ky_thuat.pdf \
    sovereign_agent \
    -x "*/__pycache__/*" "*.pyc" "*.pyo"
)

# Kiểm tra giới hạn dung lượng: code.zip <= 1 GB, image.tar.gz <= 2 GB
CODE_BYTES="$(stat -c%s "${DIST_DIR}/code.zip")"
IMG_BYTES="$(stat -c%s "${DIST_DIR}/image.tar.gz")"
if (( CODE_BYTES > 1073741824 )); then
  echo "[LOI] code.zip vuot 1 GB (${CODE_BYTES} bytes)!" >&2
  exit 1
fi
if (( IMG_BYTES > 2147483648 )); then
  echo "[LOI] image.tar.gz vuot 2 GB (${IMG_BYTES} bytes)!" >&2
  exit 1
fi

echo "==> [7/7] Hoan tat! Ma SHA-256 de dien len Portal:"
ls -lh "${DIST_DIR}/image.tar.gz" "${DIST_DIR}/code.zip"
sha256sum "${DIST_DIR}/image.tar.gz" "${DIST_DIR}/code.zip"
