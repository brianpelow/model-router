# The local gateway (framework section 13, batch 6). Fake providers by default, so it
# runs with no account and no key. Configure with MR_* variables (src/model_router/local.py).
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1

RUN pip install --no-cache-dir uv==0.11.32 \
    && useradd --create-home --uid 10001 router

WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE NOTICE ./
COPY schema ./schema
COPY src ./src
COPY examples ./examples
RUN uv sync --locked --no-dev --extra server \
    && mkdir -p /app/.router \
    && chown -R router:router /app/.router

USER router
ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2)"
CMD ["router", "serve", "--host", "0.0.0.0", "--port", "8080"]
