FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/playwright \
    BROWSER_HANDOFF=1
ARG APP_REVISION=local
ENV APP_REVISION=${APP_REVISION}
LABEL org.opencontainers.image.revision=${APP_REVISION}

WORKDIR /app
COPY requirements.txt ./
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 libgomp1 \
        nginx-light novnc websockify x11vnc xvfb xauth \
    && python -m pip install --no-cache-dir -r requirements.txt python-dupan==0.0.1.3.8 \
    && python -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

COPY *.py ./
COPY review_static/ ./review_static/
COPY nginx.conf ./
COPY data/*.example.json ./data/
RUN groupadd --gid 1000 app && useradd --uid 1000 --gid 1000 --create-home app \
    && chown app:app /app/data
USER app
EXPOSE 8501
HEALTHCHECK --interval=5s --timeout=3s --start-period=10s --retries=5 \
    CMD ["python", "-c", "import urllib.request; [urllib.request.urlopen('http://127.0.0.1:8501'+path, timeout=1).close() for path in ('/_stcore/health', '/review/health')]"]
CMD ["python", "container_start.py"]
