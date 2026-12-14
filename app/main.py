"""HTTP API and the background monitor."""
import asyncio
import csv
import io
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from . import events, forecast, mailer, monitor, security, service
from .db import (Audit, Case, Demand, Offer, Outbox, POLine, Product, PurchaseOrder, SalesOrder,
                 Session, Shipment, Supplier, SupplierReply, User)
from .seed import seed

log = logging.getLogger("supplychain")


def monitor_tick():
    service.scan()
    mailer.send_queued()


async def monitor_loop(seconds: int):
    while True:
        try:
            await asyncio.to_thread(monitor_tick)
        except Exception:  # keep monitoring even if one pass fails
            log.exception("Monitor pass failed")
        await asyncio.sleep(seconds)


@asynccontextmanager
async def lifespan(_):
    seed()
    seconds = int(os.getenv("MONITOR_INTERVAL", "60"))
    task = asyncio.create_task(monitor_loop(seconds)) if seconds > 0 else None
    yield
    if task:
        task.cancel()


app = FastAPI(title="SupplyChain AI", lifespan=lifespan)


@app.exception_handler(service.Conflict)
async def conflict(_, exc):
    return JSONResponse({"detail": str(exc)}, 409)


@app.exception_handler(service.Forbidden)
async def forbidden(_, exc):
    return JSONResponse({"detail": str(exc)}, 403)


@app.exception_handler(ValueError)
async def bad_value(_, exc):
    return JSONResponse({"detail": str(exc)}, 400)


def require(role: str):
    def check(authorization: str = Header(default="")) -> User:
        name = security.read_token(authorization.removeprefix("Bearer "))
        with Session() as s:
            user = s.get(User, name) if name else None
        if not user:
            raise HTTPException(401, "Please sign in")
        if security.ROLES[user.role] < security.ROLES[role]:
            raise HTTPException(403, f"This needs the {role} role")
        return user
    return check


viewer, approver, admin = require("viewer"), require("approver"), require("admin")


def rows(model, *order):
    with Session() as s:
        return [{c.name: getattr(r, c.name) for c in model.__table__.columns}
                for r in s.scalars(select(model).order_by(*order))]


# ---------- sign in ----------
FAILED: dict[str, list[float]] = {}


class Login(BaseModel):
    username: str = Field(max_length=40)
    password: str = Field(max_length=200)


@app.post("/api/login")
def login(body: Login):
    recent = [t for t in FAILED.get(body.username, []) if t > time.time() - 300]
    if len(recent) >= 5:
        raise HTTPException(429, "Too many attempts. Wait five minutes.")
    with Session() as s:
        user = s.get(User, body.username)
    if not user or not security.check_password(body.password, user.password_hash):
        FAILED[body.username] = recent + [time.time()]
        raise HTTPException(401, "Wrong username or password")
    FAILED.pop(body.username, None)
    return {"token": security.make_token(user.username), "username": user.username,
            "role": user.role, "approval_limit": user.approval_limit}


class NewUser(BaseModel):
    username: str = Field(pattern=r"^[A-Za-z0-9_.-]{3,40}$")
    password: str = Field(min_length=10, max_length=200)
    role: str = Field(pattern="^(viewer|approver|admin)$")
    approval_limit: float = Field(default=0, ge=0)


@app.get("/api/users", dependencies=[Depends(admin)])
def users():
    return [{k: v for k, v in u.items() if k != "password_hash"} for u in rows(User, User.username)]


@app.post("/api/users", dependencies=[Depends(admin)])
def add_user(body: NewUser):
    with Session.begin() as s:
        if s.get(User, body.username):
            raise service.Conflict("Username taken")
        s.add(User(username=body.username, role=body.role, approval_limit=body.approval_limit,
                   password_hash=security.hash_password(body.password)))
    return {"ok": True}


@app.delete("/api/users/{username}")
def delete_user(username: str, me: User = Depends(admin)):
    if username == me.username:
        raise service.Conflict("You cannot delete yourself")
    with Session.begin() as s:
        if user := s.get(User, username):
            s.delete(user)
    return {"ok": True}


# ---------- views ----------
@app.get("/")
def dashboard():
    return FileResponse(Path(__file__).parent.parent / "static" / "index.html")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/api/inventory-risk", dependencies=[Depends(viewer)])
def inventory_risk():
    today, out = date.today(), []
    with Session() as s:
        for p in s.scalars(select(Product).order_by(Product.sku)):
            row = {"sku": p.sku, "name": p.name, "on_hand": p.on_hand,
                   "safety_stock": p.safety_stock}
            try:
                f = forecast.forecast(p.sku, today)
            except ValueError:
                out.append(row | {"risk": "no data"})
                continue
            incoming = service.open_supply(s, p.sku)
            stock, below, empty = float(p.on_hand), None, None
            for i, demand in enumerate(f["daily"]):
                day = date.fromordinal(today.toordinal() + i)
                stock += sum(q for eta, q in incoming if max(eta, today) == day) - demand
                below = below or (day.isoformat() if stock < p.safety_stock else None)
                empty = empty or (day.isoformat() if stock < 0 else None)
            out.append(row | {"risk": "high" if empty else "medium" if below else "low",
                              "stockout_date": empty, "forecast_14d": round(sum(f["daily"])),
                              "model": f["model"], "model_mae": f["mae"],
                              "baseline_mae": f["baseline_mae"]})
    return out


@app.get("/api/forecast/{sku}", dependencies=[Depends(viewer)])
def forecast_one(sku: str):
    return forecast.forecast(sku, date.today())


@app.get("/api/alerts", dependencies=[Depends(viewer)])
def alerts():
    return {"delayed_shipments": monitor.delayed_shipments(),
            "supplier_anomalies": monitor.supplier_anomalies()}


@app.get("/api/cases", dependencies=[Depends(viewer)])
def cases():
    with Session() as s:
        trail = {}
        for a in s.scalars(select(Audit).order_by(Audit.id)):
            trail.setdefault(a.case_id, []).append(f"{a.actor}: {a.message}")
    return [c | {"trail": trail.get(c["id"], [])} for c in rows(Case, Case.id.desc())]


@app.get("/api/orders", dependencies=[Depends(viewer)])
def orders():
    shipments = {s["po_number"]: s for s in rows(Shipment, Shipment.id)}
    lines = rows(POLine, POLine.id)
    return {"purchase_orders": [
                po | {"eta": shipments[po["po_number"]]["eta"],
                      "lines": [x for x in lines if x["po_number"] == po["po_number"]]}
                for po in rows(PurchaseOrder, PurchaseOrder.po_number)],
            "sales_orders": rows(SalesOrder, SalesOrder.due_date)}


@app.get("/api/suppliers", dependencies=[Depends(viewer)])
def suppliers():
    offers = rows(Offer, Offer.id)
    return [s | {"offers": [o for o in offers if o["supplier_id"] == s["id"]]}
            for s in rows(Supplier, Supplier.id)]


# ---------- actions ----------
class DelayEvent(BaseModel):
    po_number: str = Field(max_length=40)
    delay_days: int = Field(ge=1, le=90)
    event_id: str = Field(default_factory=lambda: str(uuid.uuid4()), max_length=80)


def dispatch(event: DelayEvent):
    if events.BOOTSTRAP:
        events.publish(event.model_dump())
        return {"queued": event.event_id}
    return {"case_id": service.handle_delay(event.model_dump())}


@app.post("/api/events/shipment-delayed", dependencies=[Depends(approver)])
def shipment_delayed(event: DelayEvent):
    return dispatch(event)


@app.post("/api/webhooks/carrier")
async def carrier_webhook(request: Request, x_timestamp: str = Header(default=""),
                          x_signature: str = Header(default="")):
    """For carriers or an ERP. Disabled unless WEBHOOK_SECRET is set."""
    secret = os.getenv("WEBHOOK_SECRET")
    body = await request.body()
    if not secret or len(body) > 10_000 or not security.valid_webhook(secret, body, x_timestamp,
                                                                      x_signature):
        raise HTTPException(401, "Invalid signature")
    event = DelayEvent.model_validate_json(body)
    if "event_id" not in event.model_fields_set:  # otherwise a replay would delay twice
        raise ValueError("event_id is required")
    return await asyncio.to_thread(dispatch, event)


@app.post("/api/scan", dependencies=[Depends(approver)])
def scan_now():
    return {"cases": service.scan()}


class Decision(BaseModel):
    approve: bool


@app.post("/api/cases/{case_id}/decision")
def decision(case_id: int, body: Decision, user: User = Depends(approver)):
    status = service.decide(case_id, body.approve, user.username)
    mailer.send_queued()
    return {"status": status}


@app.post("/api/cases/{case_id}/replan", dependencies=[Depends(approver)])
def replan(case_id: int):
    return {"case_id": service.replan(case_id)}


@app.post("/api/shipments/{po_number}/receive")
def receive(po_number: str, user: User = Depends(approver)):
    service.receive_shipment(po_number, user.username)
    return {"ok": True}


@app.post("/api/orders/{order_no}/ship")
def ship(order_no: str, user: User = Depends(approver)):
    service.ship_order(order_no, user.username)
    return {"ok": True}


class Line(BaseModel):
    sku: str
    qty: int = Field(gt=0, le=1_000_000)
    unit_price: float = Field(gt=0)


class NewPO(BaseModel):
    po_number: str = Field(pattern=r"^[A-Za-z0-9-]{3,30}$")
    supplier_id: int
    eta: date
    lines: list[Line] = Field(min_length=1, max_length=100)


@app.post("/api/purchase-orders")
def new_po(body: NewPO, user: User = Depends(admin)):
    service.create_po(body.po_number, body.supplier_id, body.eta,
                      [x.model_dump() for x in body.lines], user.username)
    return {"ok": True}


class Active(BaseModel):
    active: bool


@app.post("/api/suppliers/{supplier_id}/active")
def set_active(supplier_id: int, body: Active, user: User = Depends(admin)):
    with Session.begin() as s:
        supplier = s.get(Supplier, supplier_id)
        if not supplier:
            raise HTTPException(404, "No such supplier")
        supplier.active = body.active
        service.audit(s, user.username, f"set {supplier.name} active={body.active}")
    return {"ok": True}


class Reply(BaseModel):
    po_number: str = Field(max_length=40)
    text: str = Field(min_length=1, max_length=5000)


class Resolve(BaseModel):
    apply: bool
    new_date: date | None = None


@app.get("/api/replies", dependencies=[Depends(viewer)])
def replies():
    return rows(SupplierReply, SupplierReply.id.desc())


@app.post("/api/replies", dependencies=[Depends(approver)])
def add_reply(body: Reply):
    return {"id": service.add_reply(body.po_number, body.text)}


@app.post("/api/replies/{reply_id}")
def resolve(reply_id: int, body: Resolve, user: User = Depends(approver)):
    return {"case_id": service.resolve_reply(reply_id, body.apply, user.username, body.new_date)}


@app.get("/api/outbox", dependencies=[Depends(approver)])
def outbox():
    return {"smtp_configured": bool(os.getenv("SMTP_HOST")), "messages": rows(Outbox, Outbox.id.desc())}


@app.post("/api/outbox/{mail_id}/retry", dependencies=[Depends(approver)])
def retry(mail_id: int):
    with Session.begin() as s:
        mail = s.get(Outbox, mail_id)
        if not mail or mail.status != "failed":
            raise service.Conflict("Only failed messages can be retried")
        mail.status, mail.error = "queued", ""
    return {"sent": mailer.send_queued()}


# ---------- CSV import (bring your own data) ----------
IMPORTS = {
    "products": (Product, {"sku": str, "name": str, "on_hand": int, "safety_stock": int,
                           "sell_price": float}),
    "demand": (Demand, {"sku": str, "day": date.fromisoformat, "qty": int}),
    "sales_orders": (SalesOrder, {"order_no": str, "customer": str, "sku": str, "qty": int,
                                  "due_date": date.fromisoformat}),
}


@app.post("/api/import/{kind}")
async def import_csv(kind: str, request: Request, user: User = Depends(admin)):
    if kind not in IMPORTS:
        raise HTTPException(404, f"Import one of: {', '.join(IMPORTS)}")
    body = await request.body()
    if len(body) > 5_000_000:
        raise HTTPException(413, "File is over 5 MB")
    model, fields = IMPORTS[kind]
    reader = csv.DictReader(io.StringIO(body.decode("utf-8-sig")))
    if not set(fields) <= set(reader.fieldnames or []):
        raise ValueError(f"Columns needed: {', '.join(fields)}")
    count = 0
    with Session.begin() as s:  # all rows or none
        for n, row in enumerate(reader, start=2):
            try:
                values = {k: cast(row[k].strip()) for k, cast in fields.items()}
                if any(isinstance(v, (int, float)) and not 0 <= v < 1e9 for v in values.values()):
                    raise ValueError("number out of range")
            except (ValueError, AttributeError) as exc:
                raise ValueError(f"Row {n}: {exc}") from None
            if "sku" in values and kind != "products" and not s.get(Product, values["sku"]):
                raise ValueError(f"Row {n}: unknown SKU {values['sku']}")
            if kind == "demand":
                old = s.scalar(select(Demand).where(Demand.sku == values["sku"],
                                                    Demand.day == values["day"]))
                if old:
                    old.qty = values["qty"]
                else:
                    s.add(Demand(**values))
            else:
                s.merge(model(**values))
            count += 1
        service.audit(s, user.username, f"imported {count} {kind} rows")
    forecast.forecast.cache_clear()
    return {"rows": count}
