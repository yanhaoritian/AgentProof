ARG PYTHON_IMAGE=python:3.12.11-slim@sha256:47ae396f09c1303b8653019811a8498470603d7ffefc29cb07c88f1f8cb3d19f
FROM ${PYTHON_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt requirements-dev.txt /app/
RUN pip install --no-cache-dir -r requirements-dev.txt "setuptools==83.0.0" "wheel==0.47.0"

COPY pyproject.toml README.md /app/
COPY src /app/src
RUN pip install --no-cache-dir --no-deps --no-build-isolation -e .

COPY alembic.ini /app/alembic.ini
COPY migrations /app/migrations
COPY apps /app/apps
COPY fixtures /app/fixtures
COPY tests /app/tests
COPY web /app/web

RUN addgroup --system agentproof \
    && adduser --system --ingroup agentproof agentproof \
    && mkdir -p /data/artifacts \
    && chown -R agentproof:agentproof /app /data/artifacts

USER agentproof

CMD ["uvicorn", "apps.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
