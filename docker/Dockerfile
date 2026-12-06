FROM ghcr.io/astral-sh/uv:0.13.4 AS uv
FROM public.ecr.aws/docker/library/python:3.12-slim
COPY --from=uv /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev --no-editable

ARG BUILD_ID
RUN test -n "$BUILD_ID"
ENV BUILD_ID=$BUILD_ID PYTHONUNBUFFERED=1
USER 65532:65532
EXPOSE 8080
CMD ["/app/.venv/bin/uvicorn", "agentcore_strands_terraform.server:app", "--host", "0.0.0.0", "--port", "8080"]
