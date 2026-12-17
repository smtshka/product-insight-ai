FROM node:24-bookworm-slim AS ui
WORKDIR /ui
COPY frontend/package*.json ./
RUN npm ci --no-fund --no-audit
COPY frontend/ .
RUN npm run build

FROM python:3.12-slim-bookworm
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY backend/requirements.txt backend/
RUN pip install --no-cache-dir -r backend/requirements.txt
COPY backend/ backend/
COPY taxonomy/ taxonomy/
COPY prompts/ prompts/
COPY samples/demo/ samples/demo/
COPY evaluation/data/m02.csv evaluation/data/
COPY --from=ui /ui/dist/ frontend/dist/
USER 10001
EXPOSE 8000
CMD ["sh", "-c", "python -m backend.prepare && exec python -m uvicorn backend.app.main:create_app --factory --host 0.0.0.0 --port 8000"]
