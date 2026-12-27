FROM --platform=linux/amd64 python:3.12-slim-bookworm

# Chạy sạch trên hệ thống file chỉ đọc (Vòng 2: --read-only, uid 65534, không mạng)
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    LITELLM_LOCAL_MODEL_COST_MAP=True

# Cài đặt đầy đủ thư viện trước (bao gồm bắt buộc harbor==0.27.0)
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --prefer-binary -r /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt

# Bắt buộc đặt WORKDIR và chỉ COPY đúng gói mã nguồn harness (không copy .env.team hay kit)
WORKDIR /harness
COPY sovereign_agent /harness/sovereign_agent

# Đảm bảo người dùng không phải root (uid 65534) đọc được toàn bộ mã nguồn harness
RUN chmod -R a+rX /harness
