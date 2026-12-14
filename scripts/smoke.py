"""End to end check against a running server: event -> case -> approval -> outbox."""
import json
import sys
import time
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def call(path, body=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None if body is None else json.dumps(body).encode()
    with urllib.request.urlopen(urllib.request.Request(BASE + path, data, headers), timeout=60) as r:
        return json.load(r)


token = call("/api/login", {"username": "admin", "password": "demo-admin"})["token"]
call("/api/events/shipment-delayed", {"po_number": "PO-1001", "delay_days": 3}, token)
for _ in range(60):
    found = [c for c in call("/api/cases", token=token)
             if c["kind"] == "delay" and c["status"] == "pending_approval"]
    if found:
        break
    time.sleep(2)
else:
    sys.exit("No delay case appeared")
call(f"/api/cases/{found[0]['id']}/decision", {"approve": True}, token)
mails = call("/api/outbox", token=token)["messages"]
assert any(m["case_id"] == found[0]["id"] for m in mails), "No email queued"
print("Smoke test passed:", found[0]["report"]["recommended"]["label"],
      "| email status:", sorted({m["status"] for m in mails}))
