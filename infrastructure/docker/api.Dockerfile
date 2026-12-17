FROM python:3.11.9-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock && useradd --uid 10001 --create-home rst
COPY backend ./backend
COPY alembic.ini ./
RUN mkdir -p /app/data /app/logs && chown -R rst:rst /app/data /app/logs
USER rst
CMD ["uvicorn", "backend.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--access-log"]
