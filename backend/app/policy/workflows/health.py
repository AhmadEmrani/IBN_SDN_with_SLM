"""Read-only service reachability; do not confuse an HTTP probe with deployment."""
import os
import httpx
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from app.infrastructure.database.session import SessionLocal
from app.infrastructure.ryu import ryu_adapter
from app.policy.safety.gate import mode


def snapshot():
    checks = {'policy-api': 'online'}
    try:
        with SessionLocal() as db:
            db.execute(text('SELECT 1'))
        checks['postgres'] = 'online'
    except SQLAlchemyError:
        checks['postgres'] = 'unavailable'
    try:
        switches = sorted(ryu_adapter.switches())
        checks['ryu-controller'] = 'online'
    except ryu_adapter.RyuError:
        switches = None
        checks['ryu-controller'] = 'unavailable'
    urls = {'intent-orchestrator': os.getenv('LLNET_INTENT_API_URL', 'http://intent-orchestrator:8094').rstrip('/') + '/health',
            'intent-retriever': 'http://intent-retriever:8092/health', 'phi-inference': 'http://phi-inference:8093/health',
            'airflow-api-server': 'http://airflow-api-server:8080/api/v2/monitor/health',
            'digital-twin':os.getenv('LLNET_TWIN_API','http://digital-twin:8070').rstrip('/')+'/health'}
    with httpx.Client(timeout=2, trust_env=False) as client:
        for name, url in urls.items():
            try:
                response = client.get(url)
                checks[name] = 'health_endpoint_ok' if response.status_code == 200 else 'http_' + str(response.status_code)
            except httpx.HTTPError:
                checks[name] = 'unavailable'
    ready=checks.get('digital-twin')=='health_endpoint_ok' and bool(os.getenv('TWIN_GATE_TOKEN'))
    return {'safety_mode': mode(), 'digital_twin': 'mandatory', 'switches': switches,
            'services': checks, 'full_automation_enabled': ready, 'human_approval_enabled': ready,
            'note':'Health is not execution authorization; each operation requires fresh validation.'}
