import hashlib
import hmac
import json
import time
from datetime import date, timedelta

from app.db import Product, PurchaseOrder, Session, Shipment


def scan_case(client, head, subject="CABL-300"):
    client.post("/api/scan", headers=head)
    return next(c for c in client.get("/api/cases", headers=head).json() if c["subject"] == subject)


def test_approval_refused_when_stock_changed_after_planning(client, login):
    head = login("approver")
    c = scan_case(client, head)
    with Session.begin() as s:
        s.get(Product, "CABL-300").on_hand = 5000  # goods turned up meanwhile
    r = client.post(f"/api/cases/{c['id']}/decision", json={"approve": True}, headers=head)
    assert r.status_code == 409


def test_two_delays_on_one_product_cannot_both_buy(client, login):
    head, admin = login("approver"), login("admin")
    client.post("/api/purchase-orders", headers=admin, json={
        "po_number": "PO-2000", "supplier_id": 1, "eta": str(date.today() + timedelta(days=2)),
        "lines": [{"sku": "CTRL-100", "qty": 50, "unit_price": 40}]})
    ids = [client.post("/api/events/shipment-delayed", headers=head,
                       json={"po_number": po, "delay_days": 4}).json()["case_id"]
           for po in ("PO-1001", "PO-2000")]
    codes = [client.post(f"/api/cases/{i}/decision", json={"approve": True}, headers=head).status_code
             for i in ids]
    assert codes.count(200) <= 1


def test_harmless_delay_does_not_close_a_shortage_case(client, login):
    head = login("approver")
    c = scan_case(client, head, "CTRL-100")
    r = client.post("/api/events/shipment-delayed", headers=head,
                    json={"po_number": "PO-1001", "delay_days": 1})
    cases = {x["id"]: x["status"] for x in client.get("/api/cases", headers=head).json()}
    assert cases[r.json()["case_id"]] == "monitoring" and cases[c["id"]] == "pending_approval"


def test_duplicate_sku_in_a_purchase_order_is_rejected(client, login):
    line = {"sku": "CTRL-100", "qty": 5, "unit_price": 40}
    r = client.post("/api/purchase-orders", headers=login("admin"), json={
        "po_number": "PO-3000", "supplier_id": 1, "eta": str(date.today()), "lines": [line, line]})
    assert r.status_code == 400


def test_webhook_replay_needs_an_event_id(client, monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", "s3cret")
    body = json.dumps({"po_number": "PO-1001", "delay_days": 3}).encode()
    stamp = str(time.time())
    sig = hmac.new(b"s3cret", stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    r = client.post("/api/webhooks/carrier", content=body,
                    headers={"X-Timestamp": stamp, "X-Signature": sig})
    assert r.status_code == 400


def test_reply_on_a_received_order_is_not_marked_applied(client, login):
    head = login("approver")
    rid = client.post("/api/replies", headers=head, json={
        "po_number": "PO-1001", "text": f"New date {date.today() + timedelta(days=9)}"}).json()["id"]
    client.post("/api/shipments/PO-1001/receive", headers=head)
    r = client.post(f"/api/replies/{rid}", headers=head, json={"apply": True})
    assert r.status_code == 409
    assert client.get("/api/replies", headers=head).json()[0]["status"] == "pending"
