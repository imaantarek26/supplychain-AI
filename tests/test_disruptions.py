from datetime import date, timedelta

from app import monitor, service
from app.db import Offer, POLine, Product, Session, Shipment

DECIDE = {"approve": True}


def delay(client, head, days=3, event_id="evt-1", po="PO-1001"):
    r = client.post("/api/events/shipment-delayed", headers=head,
                    json={"po_number": po, "delay_days": days, "event_id": event_id})
    assert r.status_code == 200, r.text
    return r.json()["case_id"]


def case(client, head, case_id):
    return next(c for c in client.get("/api/cases", headers=head).json() if c["id"] == case_id)


def test_three_day_delay(client, login):
    head = login("approver")
    c = case(client, head, delay(client, head))
    assert c["status"] == "pending_approval"
    assert [a["ref"] for a in c["report"]["affected"]] == ["SO-502", "SO-503"]
    best = c["report"]["recommended"]
    wait = next(p for p in c["report"]["plans"] if p["label"].startswith("Wait"))
    assert wait["total_impact"] == 1200
    assert best["total_impact"] < wait["total_impact"]
    assert best["buys"] and all(b["supplier_id"] != 3 for b in best["buys"])  # flagged supplier
    assert c["report"]["emails"]


def test_nothing_happens_before_approval_and_only_once(client, login):
    head = login("approver")
    case_id = delay(client, head)
    assert client.get("/api/outbox", headers=head).json()["messages"] == []
    url = f"/api/cases/{case_id}/decision"
    assert client.post(url, json=DECIDE).status_code == 401
    assert client.post(url, json=DECIDE, headers=login("viewer")).status_code == 403
    assert client.post(url, json=DECIDE, headers=head).status_code == 200
    assert client.post(url, json=DECIDE, headers=head).status_code == 409
    mails = client.get("/api/outbox", headers=head).json()["messages"]
    assert mails and all(m["status"] == "queued" for m in mails)
    pos = client.get("/api/orders", headers=head).json()["purchase_orders"]
    assert any(p["po_number"].startswith(f"RE-{case_id}-") for p in pos)


def test_approval_limit_leaves_case_open(client, login):
    admin = login("admin")
    client.post("/api/users", headers=admin, json={
        "username": "junior", "password": "long-password-1", "role": "approver", "approval_limit": 100})
    token = client.post("/api/login", json={"username": "junior",
                                            "password": "long-password-1"}).json()["token"]
    junior = {"Authorization": f"Bearer {token}"}
    case_id = delay(client, admin)
    r = client.post(f"/api/cases/{case_id}/decision", json=DECIDE, headers=junior)
    assert r.status_code == 403
    assert case(client, admin, case_id)["status"] == "pending_approval"


def test_changed_price_blocks_approval_until_replanned(client, login):
    head = login("approver")
    case_id = delay(client, head)
    with Session.begin() as s:
        for offer in s.query(Offer).filter(Offer.sku == "CTRL-100"):
            offer.unit_price += 1
    assert client.post(f"/api/cases/{case_id}/decision", json=DECIDE, headers=head).status_code == 409
    new = client.post(f"/api/cases/{case_id}/replan", headers=head).json()["case_id"]
    assert client.post(f"/api/cases/{new}/decision", json=DECIDE, headers=head).status_code == 200


def test_duplicate_event_and_newer_delay(client, login):
    head = login("approver")
    first = delay(client, head)
    assert delay(client, head) == first
    delay(client, head, days=2, event_id="evt-2")
    assert case(client, head, first)["status"] == "superseded"


def test_split_across_suppliers_when_one_is_not_enough(client, login):
    with Session.begin() as s:
        for offer in s.query(Offer).filter(Offer.sku == "CTRL-100", Offer.supplier_id != 1):
            offer.capacity = 120
        s.get(Product, "CTRL-100").sell_price = 200  # lateness now costs more than a second order
    head = login("approver")
    best = case(client, head, delay(client, head))["report"]["recommended"]
    assert len({b["supplier_id"] for b in best["buys"]}) == 2
    assert sum(b["qty"] for b in best["buys"]) == 210


def test_multi_line_order_affects_every_product(client, login):
    with Session.begin() as s:
        s.get(Product, "SENS-200").on_hand = 0
    head = login("approver")
    report = case(client, head, delay(client, head, days=4))["report"]
    assert {a["sku"] for a in report["affected"]} == {"CTRL-100", "SENS-200"}


def test_scan_opens_shortage_and_anomaly_cases_once(client, login):
    head = login("approver")
    created = client.post("/api/scan", headers=head).json()["cases"]
    cases = client.get("/api/cases", headers=head).json()
    assert {("shortage", "CABL-300"), ("anomaly", "Ravi Traders")} <= {(c["kind"], c["subject"]) for c in cases}
    assert created and client.post("/api/scan", headers=head).json()["cases"] == []
    anomaly = next(c for c in cases if c["kind"] == "anomaly")
    client.post(f"/api/cases/{anomaly['id']}/decision", json=DECIDE, headers=head)
    ravi = next(x for x in client.get("/api/suppliers", headers=head).json() if x["id"] == 3)
    assert ravi["active"] is False


def test_rejected_problem_is_not_reopened_today(client, login):
    head = login("approver")
    for c in client.post("/api/scan", headers=head).json()["cases"]:
        client.post(f"/api/cases/{c}/decision", json={"approve": False}, headers=head)
    assert client.post("/api/scan", headers=head).json()["cases"] == []
    assert client.get("/api/outbox", headers=head).json()["messages"] == []


def test_delay_replaces_waiting_shortage_case(client, login):
    head = login("approver")
    client.post("/api/scan", headers=head)
    delay(client, head)
    open_ctrl = [c for c in client.get("/api/cases", headers=head).json()
                 if c["status"] == "pending_approval" and "CTRL-100" in c["report"].get("skus", [])]
    assert [c["kind"] for c in open_ctrl] == ["delay"]


def test_overdue_shipment_is_detected_without_any_event(client):
    today = date.today()
    with Session.begin() as s:
        ship = s.query(Shipment).filter_by(po_number="PO-1001").one()
        ship.eta = ship.promised_date = today - timedelta(days=2)
    service.scan(today)
    assert any(d["po_number"] == "PO-1001" and d["eta"] >= today.isoformat()
               for d in monitor.delayed_shipments())


def test_receive_and_ship_update_stock(client, login):
    head = login("approver")
    assert client.post("/api/orders/SO-502/ship", headers=head).status_code == 409
    assert client.post("/api/shipments/PO-1001/receive", headers=head).status_code == 200
    assert client.post("/api/shipments/PO-1001/receive", headers=head).status_code == 409
    assert client.post("/api/orders/SO-502/ship", headers=head).status_code == 200
    with Session() as s:
        assert s.get(Product, "CTRL-100").on_hand == 120 + 500 - 150
        assert s.query(POLine).filter_by(po_number="PO-1001").count() == 2
