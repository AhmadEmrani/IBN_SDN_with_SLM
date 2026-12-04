FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/service
WORKDIR /service
COPY backend/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir --timeout 120 --retries 8 -r requirements.txt
COPY clients/cli/requirements-tui.txt ./requirements-tui.txt
RUN pip install --no-cache-dir --timeout 120 --retries 8 -r requirements-tui.txt
COPY backend/app/__init__.py backend/app/config.py backend/app/paths.py ./app/
COPY backend/app/policy ./app/policy
COPY clients ./clients
COPY backend/app/infrastructure ./app/infrastructure
COPY backend/app/capabilities/__init__.py ./app/capabilities/__init__.py
COPY backend/app/capabilities/firewall/__init__.py backend/app/capabilities/firewall/schema.py backend/app/capabilities/firewall/compiler.py ./app/capabilities/firewall/
COPY backend/app/capabilities/lab_topology.py backend/app/capabilities/traffic_match.py backend/app/capabilities/lab_plan.py ./app/capabilities/
COPY backend/app/capabilities/rate_limit/__init__.py backend/app/capabilities/rate_limit/schema.py backend/app/capabilities/rate_limit/compiler.py ./app/capabilities/rate_limit/
COPY backend/app/capabilities/load_profile/__init__.py backend/app/capabilities/load_profile/schema.py backend/app/capabilities/load_profile/compiler.py ./app/capabilities/load_profile/
COPY backend/app/static ./app/static
COPY backend/alembic.ini ./alembic.ini
COPY backend/migrations ./migrations
COPY backend/tests/__init__.py ./tests/__init__.py
COPY backend/tests/policy ./tests/policy
COPY backend/scripts ./scripts
CMD ["uvicorn", "app.policy.main:app", "--host", "0.0.0.0", "--port", "8000"]
