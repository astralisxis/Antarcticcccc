FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    XDG_CACHE_HOME=/tmp/cache \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.lock ./requirements.lock
RUN python -m pip install --no-cache-dir -r requirements.lock \
    && groupadd --gid 10001 antarctic \
    && useradd --uid 10001 --gid antarctic --no-create-home --shell /usr/sbin/nologin antarctic

COPY run.py alembic.ini pyproject.toml ./
COPY apps ./apps
COPY packages ./packages
COPY migrations ./migrations

USER 10001:10001
EXPOSE 8000 8001
CMD ["python", "run.py"]
