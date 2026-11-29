FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/workspace/backend \
    HF_HOME=/var/cache/llnet/huggingface \
    TOKENIZERS_PARALLELISM=false
WORKDIR /workspace
RUN python -m pip install --no-cache-dir --timeout 120 --retries 5 \
      torch==2.5.1 --index-url https://download.pytorch.org/whl/cpu \
 && python -m pip install --no-cache-dir --timeout 120 --retries 5 \
      'sentence-transformers==3.4.1' 'transformers==4.49.0' 'fastapi>=0.115,<1' \
      'uvicorn>=0.30,<1' 'httpx>=0.27,<1' 'pydantic>=2.8,<3' 'jsonschema==4.23.0'
RUN python -m pip check \
 && python -c "import torch, transformers, sentence_transformers; print('BGE dependencies:', torch.__version__, transformers.__version__, sentence_transformers.__version__)"
COPY backend/app/__init__.py backend/app/paths.py /workspace/backend/app/
COPY backend/app/intents/__init__.py backend/app/intents/contracts.py backend/app/intents/guards.py /workspace/backend/app/intents/
COPY backend/app/intents/retrieval /workspace/backend/app/intents/retrieval
COPY backend/app/intents/routing /workspace/backend/app/intents/routing
COPY backend/app/capabilities/__init__.py backend/app/capabilities/registry.py /workspace/backend/app/capabilities/
COPY contracts/intent-v1 /workspace/contracts/intent-v1
COPY data/intents/stage5a /workspace/data/intents/stage5a
COPY data/intents/corpora /workspace/data/intents/corpora
COPY data/intents/routing /workspace/data/intents/routing
COPY prompts/intents/v1 /workspace/prompts/intents/v1
COPY scripts/retrieve_examples.py /workspace/scripts/retrieve_examples.py
COPY backend/tests/__init__.py /workspace/backend/tests/__init__.py
COPY backend/tests/retrieval /workspace/backend/tests/retrieval
RUN mkdir -p /var/cache/llnet/huggingface /var/cache/llnet/index
EXPOSE 8092
CMD ["uvicorn", "app.intents.retrieval.main:app", "--host", "0.0.0.0", "--port", "8092"]
