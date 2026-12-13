FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=UTC
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY NOTICE ./
COPY vessel/ ./vessel/
RUN pip install --no-cache-dir --retries 10 --timeout 60 -e '.[dev]'
# Read at runtime for version-update notices (vessel/core/lifecycle.py).
COPY UPDATES.md ./
COPY tests/ ./tests/
COPY instances/example/ ./instances/example/
CMD ["pytest", "-q"]

