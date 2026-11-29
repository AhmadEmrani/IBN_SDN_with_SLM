FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/workspace/backend
WORKDIR /workspace
RUN pip install --no-cache-dir 'fastapi==0.115.12' 'uvicorn==0.34.2' 'httpx==0.28.1' 'jsonschema==4.23.0' \
 && pip check
COPY backend/app/__init__.py backend/app/paths.py /workspace/backend/app/
COPY backend/app/intents /workspace/backend/app/intents
COPY backend/app/capabilities /workspace/backend/app/capabilities
COPY contracts/intent-v1 /workspace/contracts/intent-v1
COPY data/intents/stage5a /workspace/data/intents/stage5a
COPY data/intents/corpora /workspace/data/intents/corpora
COPY data/intents/contexts /workspace/data/intents/contexts
COPY backend/tests/__init__.py /workspace/backend/tests/__init__.py
COPY backend/tests/intents /workspace/backend/tests/intents
COPY backend/tests/capabilities /workspace/backend/tests/capabilities
COPY backend/tests/architecture /workspace/backend/tests/architecture
EXPOSE 8094
CMD ["uvicorn", "app.intents.orchestrator.main:app", "--host", "0.0.0.0", "--port", "8094"]
