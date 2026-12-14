import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/test.db")
os.environ["MONITOR_INTERVAL"] = "0"
for name in ("KAFKA_BOOTSTRAP", "OLLAMA_URL", "LLM_BASE_URL", "SMTP_HOST", "WEBHOOK_SECRET", "DEMO"):
    os.environ.pop(name, None)


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from app import forecast, main
    from app.seed import seed

    seed(reset=True)
    forecast.forecast.cache_clear()
    main.FAILED.clear()
    with TestClient(main.app) as c:
        yield c


@pytest.fixture
def login(client):
    def sign_in(name):
        r = client.post("/api/login", json={"username": name, "password": f"demo-{name}"})
        return {"Authorization": f"Bearer {r.json()['token']}"}
    return sign_in
