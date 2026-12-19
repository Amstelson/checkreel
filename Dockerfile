FROM python:3.12-slim

# 7-Zip from Debian: "7zip" reads zip (incl. AES), 7z and multi-part sets,
# "7zip-rar" (from Debian's non-free section) adds RAR/RAR5.
RUN set -eux; \
    sed -i 's/^Components: main$/Components: main non-free/' /etc/apt/sources.list.d/debian.sources; \
    apt-get update; \
    apt-get install -y --no-install-recommends 7zip 7zip-rar; \
    rm -rf /var/lib/apt/lists/*; \
    7z i | head -3; \
    7z i | grep -qi "rar5"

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
