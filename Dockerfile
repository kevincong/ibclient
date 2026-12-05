# The backend API only (FastAPI + the IBKR session). The dashboard, the algos and the
# MCP server run on the host; see docs/setup.md ("Docker") for how to reach TWS.
FROM python:3.15-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Build tools in case a dependency has no wheel for this interpreter.
RUN apt-get update && \
    apt-get install -y --no-install-recommends gcc && \
    rm -rf /var/lib/apt/lists/*

# Dependencies first, for layer caching.
COPY requirements.txt constraints.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt -c constraints.txt

# Application code (backend/config.json is part of it; mount your own over it).
COPY backend/ ./backend/

# Run as a non-root user.
RUN useradd --create-home --uid 1000 app && chown -R app /app
USER app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health')"

CMD ["fastapi", "run", "backend/main.py", "--host", "0.0.0.0", "--port", "8000"]
