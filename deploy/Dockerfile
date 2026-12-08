# 기술가치평가 워크벤치 이미지 (웹·워커 공용). 빌드 컨텍스트는 저장소 루트.
#   docker build -f deploy/Dockerfile -t tve-workbench .
# 사내 TLS 검사 프록시 뒤에서 빌드할 때는 CA 묶음을 빌드 비밀로 넘긴다 (이미지에 남지 않음):
#   docker build --secret id=ca_bundle,src=/path/ca.crt -f deploy/Dockerfile -t tve-workbench .
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.5.11 /uv /usr/local/bin/uv
WORKDIR /src
COPY engine engine
COPY core core
RUN --mount=type=secret,id=ca_bundle,required=false \
    if [ -f /run/secrets/ca_bundle ]; then export SSL_CERT_FILE=/run/secrets/ca_bundle; fi \
 && uv venv /opt/venv --python /usr/local/bin/python3 \
 && uv pip install --python /opt/venv/bin/python --no-cache ./engine "./core[postgres,anthropic]"

FROM python:3.12-slim
# HWP 변환이 필요하면 --build-arg WITH_LIBREOFFICE=1 (이미지 크기 증가)
ARG WITH_LIBREOFFICE=0
RUN if [ "$WITH_LIBREOFFICE" = "1" ]; then \
      apt-get update && apt-get install -y --no-install-recommends libreoffice-writer-nogui \
      && rm -rf /var/lib/apt/lists/*; fi \
 && useradd --uid 10001 --create-home --shell /usr/sbin/nologin tve \
 && mkdir -p /data/blobs && chown -R tve /data
COPY --from=build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TVE_BLOB_DIR=/data/blobs \
    TVE_INLINE_JOBS=0 \
    TVE_SECURE_COOKIES=1
USER tve
WORKDIR /home/tve
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"
CMD ["uvicorn", "tve_core.web.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--no-access-log"]
