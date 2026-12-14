"""Business actions: events, monitoring scan, approvals, receiving, supplier replies."""
import threading
import uuid
from datetime import date, timedelta

from sqlalchemy import select, update

from .agents.graph import GRAPH, demand_lines, eligible_offers, open_supply, snapshot
from .db import (Audit, Case, Delivery, Offer, Outbox, POLine, ProcessedEvent, Product,
                 PurchaseOrder, SalesOrder, Session, Shipment, Supplier, SupplierReply, User)
from .llm import read_reply
from .monitor import supplier_anomalies
from .planning import allocate

LOCK = threading.RLock()  # one change to plans and stock at a time (single API process)


class Conflict(Exception):
    pass


class Forbidden(Exception):
    pass


def audit(s, actor, message, case_id=None):
    s.add(Audit(actor=actor, message=message[:1000], case_id=case_id))


def _run(kind, subject, today, delay_days=0):
    return GRAPH.invoke({"kind": kind, "subject": subject, "today": today,
                         "delay_days": delay_days})["case_id"]


def handle_delay(event: dict, today: date | None = None) -> int:
    """Process a shipment.delayed event once. Returns the case id."""
    today = today or date.today()
    event_id, po_number = str(event["event_id"])[:80], str(event["po_number"])
    delay = int(event["delay_days"])
    if not 1 <= delay <= 90:
        raise ValueError("delay_days must be between 1 and 90")
    with LOCK:
        with Session.begin() as s:
            seen = s.get(ProcessedEvent, event_id)
            if seen and seen.case_id:
                return seen.case_id
            po = s.get(PurchaseOrder, po_number)
            if not po or po.status != "open":
                raise ValueError(f"No open purchase order {po_number}")
            if not seen:
                ship = s.scalar(select(Shipment).where(Shipment.po_number == po_number))
                ship.eta = ship.eta + timedelta(days=delay)
                s.add(ProcessedEvent(event_id=event_id))
        case_id = _run("delay", po_number, today, delay)
        with Session.begin() as s:
            s.get(ProcessedEvent, event_id).case_id = case_id
        return case_id


def scan(today: date | None = None) -> list[int]:
    """The autonomous part: overdue shipments, predicted shortages, odd suppliers."""
    today = today or date.today()
    created = []
    with LOCK:
        with Session() as s:
            overdue = s.execute(select(Shipment.po_number, Shipment.eta)
                                .join(PurchaseOrder, PurchaseOrder.po_number == Shipment.po_number)
                                .where(PurchaseOrder.status == "open", Shipment.eta < today)).all()
        for po_number, eta in overdue:
            created.append(handle_delay({"event_id": f"overdue:{po_number}:{today}",
                                         "po_number": po_number,
                                         "delay_days": min(90, (today - eta).days + 1)}, today))

        with Session() as s:
            skus = s.scalars(select(Product.sku).order_by(Product.sku)).all()
        for sku in skus:
            with Session() as s:
                # Skip if a case is waiting on this product, or a person decided on it today.
                busy = any(sku in c.report.get("skus", []) and (
                    c.status == "pending_approval"
                    or c.report.get("decided_on") == today.isoformat())
                    for c in s.scalars(select(Case)))
                if busy:
                    continue
                p = s.get(Product, sku)
                try:
                    lines = demand_lines(s, sku, today, include_forecast=True)
                except ValueError:
                    continue  # new product without enough history
                late = allocate(p.on_hand, open_supply(s, sku), lines, today, p.sell_price)
                # Act only if a new order could still help.
                offers = eligible_offers(s, sku, None, {a["supplier_id"] for a in supplier_anomalies()})
            if late and offers:
                created.append(_run("shortage", sku, today))

        for anomaly in supplier_anomalies():
            with Session.begin() as s:
                if not s.get(Supplier, anomaly["supplier_id"]).active or s.scalar(
                        select(Case).where(Case.kind == "anomaly", Case.subject == anomaly["supplier"],
                                           Case.status.in_(["pending_approval", "rejected"]))):
                    continue
                items = [a for a in supplier_anomalies() if a["supplier_id"] == anomaly["supplier_id"]]
                case = Case(kind="anomaly", subject=anomaly["supplier"], status="pending_approval",
                            report={"supplier_id": anomaly["supplier_id"], "anomalies": items,
                                    "skus": [], "affected": [], "emails": []})
                s.add(case)
                s.flush()
                audit(s, "risk", f"unusual activity from {anomaly['supplier']}", case.id)
                created.append(case.id)
    return created


def decide(case_id: int, approve: bool, username: str, today: date | None = None) -> str:
    today = today or date.today()
    with LOCK, Session.begin() as s:
        user = s.get(User, username)
        if not user or user.role not in ("approver", "admin"):
            raise Forbidden("Your role cannot approve")
        status = "approved" if approve else "rejected"
        claimed = s.execute(update(Case).where(Case.id == case_id, Case.status == "pending_approval")
                            .values(status=status, decided_by=username)).rowcount
        if not claimed:
            raise Conflict("Case not found or no longer waiting for approval")
        case = s.get(Case, case_id)
        case.report = {**case.report, "decided_on": today.isoformat()}
        if approve:
            if case.kind == "anomaly":
                s.get(Supplier, case.report["supplier_id"]).active = False
                audit(s, username, f"suspended {case.subject}", case.id)
            else:
                _execute(s, case, user, today)
        audit(s, username, f"{status} the plan", case_id)
    return status


def _execute(s, case: Case, user: User, today: date):
    plan = case.report["recommended"]
    if plan["cash_outlay"] > user.approval_limit:
        raise Forbidden(f"USD {plan['cash_outlay']:,.0f} is above your limit of "
                        f"USD {user.approval_limit:,.0f}")
    if case.kind == "delay":
        po = s.get(PurchaseOrder, case.subject)
        if not po or po.status != "open":
            raise Conflict("The delayed order is no longer open. Re-plan.")
    if any(snapshot(s, sku) != seen for sku, seen in case.report["snapshot"].items()):
        raise Conflict("Stock, shipments or orders changed since this plan was made. Re-plan.")
    flagged = {a["supplier_id"] for a in supplier_anomalies()}
    orders: dict[tuple, list] = {}
    for buy in plan["buys"]:
        offer = next((o for o in eligible_offers(s, buy["sku"], None, flagged)
                      if o.supplier_id == buy["supplier_id"]), None)
        # Prices, capacity or dates may have changed since the plan was made.
        if (not offer or offer.capacity < buy["qty"] or offer.unit_price != buy["unit_price"]
                or today + timedelta(days=offer.lead_days) > date.fromisoformat(buy["eta"])):
            raise Conflict("Supplier terms or dates changed. Re-plan this case.")
        orders.setdefault((buy["supplier_id"], buy["eta"]), []).append(buy)
    for n, ((supplier_id, eta_text), buys) in enumerate(orders.items(), start=1):
        number = f"RE-{case.id}-{n}"
        s.add(PurchaseOrder(po_number=number, supplier_id=supplier_id))
        s.flush()
        for b in buys:
            s.add(POLine(po_number=number, sku=b["sku"], qty=b["qty"], unit_price=b["unit_price"]))
        eta = date.fromisoformat(eta_text)
        s.add(Shipment(po_number=number, promised_date=eta, eta=eta))
        s.flush()
    for mail in case.report["emails"]:
        s.add(Outbox(case_id=case.id, to=mail["to"], subject=mail["subject"], body=mail["body"]))


def replan(case_id: int, today: date | None = None) -> int:
    today = today or date.today()
    with LOCK:
        with Session.begin() as s:
            case = s.get(Case, case_id)
            if not case or case.kind == "anomaly" or case.status != "pending_approval":
                raise Conflict("Only a waiting delay or shortage case can be re-planned")
            kind, subject, delay = case.kind, case.subject, case.report["delay_days"]
        return _run(kind, subject, today, delay)


def receive_shipment(po_number: str, actor: str, today: date | None = None):
    today = today or date.today()
    with LOCK, Session.begin() as s:
        claimed = s.execute(update(PurchaseOrder).where(
            PurchaseOrder.po_number == po_number, PurchaseOrder.status == "open")
            .values(status="received")).rowcount
        if not claimed:
            raise Conflict("No open purchase order with that number")
        po = s.get(PurchaseOrder, po_number)
        for line in s.scalars(select(POLine).where(POLine.po_number == po_number)):
            s.get(Product, line.sku).on_hand += line.qty
        ship = s.scalar(select(Shipment).where(Shipment.po_number == po_number))
        # Real deliveries feed the supplier anomaly detector.
        s.add(Delivery(supplier_id=po.supplier_id, day=today, price_change_pct=0,
                       days_late=max(0, (today - ship.promised_date).days)))
        audit(s, actor, f"received {po_number}")


def ship_order(order_no: str, actor: str):
    with LOCK, Session.begin() as s:
        order = s.get(SalesOrder, order_no)
        if not order or order.status != "open":
            raise Conflict("No open sales order with that number")
        product = s.get(Product, order.sku)
        if product.on_hand < order.qty:
            raise Conflict("Not enough stock to ship this order")
        product.on_hand -= order.qty
        order.status = "shipped"
        audit(s, actor, f"shipped {order_no}")


def create_po(po_number: str, supplier_id: int, eta: date, lines: list[dict], actor: str):
    with LOCK, Session.begin() as s:
        if s.get(PurchaseOrder, po_number):
            raise Conflict("PO number already exists")
        if len({x["sku"] for x in lines}) != len(lines):
            raise ValueError("Each product may appear only once in a purchase order")
        supplier = s.get(Supplier, supplier_id)
        if not supplier or not supplier.active:
            raise ValueError("Unknown or suspended supplier")
        s.add(PurchaseOrder(po_number=po_number, supplier_id=supplier_id))
        s.flush()
        for line in lines:
            if not s.get(Product, line["sku"]):
                raise ValueError(f"Unknown SKU {line['sku']}")
            s.add(POLine(po_number=po_number, **line))
        s.add(Shipment(po_number=po_number, promised_date=eta, eta=eta))
        audit(s, actor, f"created {po_number}")


def add_reply(po_number: str, text: str, today: date | None = None) -> int:
    today = today or date.today()
    with Session() as s:
        if not s.get(PurchaseOrder, po_number):
            raise ValueError("Unknown purchase order")
    found, source = read_reply(text, today)
    with Session.begin() as s:
        reply = SupplierReply(po_number=po_number, text=text, parsed_date=found, parsed_by=source)
        s.add(reply)
        s.flush()
        return reply.id


def resolve_reply(reply_id: int, apply: bool, actor: str, new_date: date | None = None,
                  today: date | None = None) -> int | None:
    """A person confirms the date read from a supplier message before it changes anything."""
    today = today or date.today()
    with LOCK:
        with Session.begin() as s:
            reply = s.get(SupplierReply, reply_id)
            if not reply or reply.status != "pending":
                raise Conflict("Reply already handled")
            if not apply:
                reply.status = "dismissed"
                return None
            target = new_date or reply.parsed_date
            ship = s.scalar(select(Shipment).where(Shipment.po_number == reply.po_number))
            if s.get(PurchaseOrder, reply.po_number).status != "open":
                raise Conflict("This purchase order is already received")
            if not target:
                raise ValueError("No date found. Enter the new date.")
            if target < today:
                raise ValueError("The new date is in the past")
            delay, po_number = (target - ship.eta).days, reply.po_number
            if delay > 90:
                raise ValueError("Delay is over 90 days. Check the date.")
            if delay <= 0:
                ship.eta = target
            reply.status = "applied"
            audit(s, actor, f"confirmed {po_number} arrival {target}")
        if delay > 0:
            return handle_delay({"event_id": f"reply:{reply_id}", "po_number": po_number,
                                 "delay_days": delay}, today)
        return None
