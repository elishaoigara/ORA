# ORA personal AI core on Render Free: ONE Python service.
#
# Phase 1 removed the embedded WhatsApp bridge (Node/Baileys) and Telegram bot,
# so the image is Python-only and the API no longer supervises a child process.
# All durable state lives in Postgres (Supabase via DATABASE_URL); the container
# filesystem stays ephemeral, which suits Render Free's spin-down/recreate cycle.
#
# See docs/RENDER_FREE_BUDGET.md for the instance-hours budget.

FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PORT=8000 APP_ENV=production

WORKDIR /app
COPY backend/requirements-mini.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY backend/ ./
EXPOSE 8000
CMD ["sh", "-c", "uvicorn next_api:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1 --limit-concurrency 32 --timeout-keep-alive 5"]
