FROM python:3.12-slim

# Official 7-Zip console build (reads zip incl. AES, rar/rar5, 7z, multi-part sets)
ARG TARGETARCH
ARG SEVENZIP_VERSION=2606
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends curl xz-utils ca-certificates; \
    case "${TARGETARCH:-amd64}" in \
      amd64) a=x64 ;; \
      arm64) a=arm64 ;; \
      *) echo "unsupported architecture: ${TARGETARCH}"; exit 1 ;; \
    esac; \
    mkdir /tmp/7z; \
    curl -fsSL "https://www.7-zip.org/a/7z${SEVENZIP_VERSION}-linux-${a}.tar.xz" | tar -xJ -C /tmp/7z; \
    install -m 0755 /tmp/7z/7zzs /usr/local/bin/7zz; \
    rm -rf /tmp/7z; \
    apt-get purge -y curl xz-utils; apt-get autoremove -y; rm -rf /var/lib/apt/lists/*; \
    7zz i | head -3

ARG VERSION=dev
ENV CHECKREEL_VERSION=$VERSION

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    SOURCE_DIR=/sources DEST_DIR=/dest CONFIG_DIR=/config PORT=8580

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app

EXPOSE 8580
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,os;urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/health')" || exit 1
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --no-access-log"]
