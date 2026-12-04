FROM ghcr.io/astral-sh/uv:0.11.7 AS uv
FROM python:3.13-slim
COPY --from=uv /uv /bin/uv
WORKDIR /app/user_agent
ENV PYTHONNOUSERSITE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --python /usr/local/bin/python
COPY main.py ./
COPY diagnostic_agent ./diagnostic_agent
EXPOSE 8088
CMD ["/app/user_agent/.venv/bin/python", "main.py"]
