# Kiro Gateway - Docker Image
# Optimized single-stage build

FROM python:3.10-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    ADMIN_DB_PATH=/app/data/admin.db

# Create non-root user for security
RUN groupadd -r kiro && useradd -r -g kiro kiro

WORKDIR /app
RUN chown kiro:kiro /app

# Install dependencies first (better layer caching)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code (includes admin_web/ and kiro/admin/)
COPY --chown=kiro:kiro . .

# Strip any local-only files that slipped past .dockerignore
RUN rm -f credentials.json state.json admin.db

# Runtime data directory (admin.db lives here, bind-mounted by compose).
# Also the debug_logs dir (only used when DEBUG_MODE != off).
RUN mkdir -p /app/data /app/debug_logs \
    && chown -R kiro:kiro /app/data /app/debug_logs

USER kiro

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD python -c "import httpx; httpx.get('http://localhost:8000/health', timeout=5)"

CMD ["python", "main.py"]

