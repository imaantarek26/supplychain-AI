"""Sample data, including the three day delay scenario on PO-1001."""
import math
import os
import random
from datetime import date, timedelta

from sqlalchemy import select

from .db import (Base, Delivery, Demand, Offer, POLine, Product, PurchaseOrder, SalesOrder,
                 Session, Shipment, Supplier, User, engine)
from .security import hash_password

DEMO = os.getenv("DEMO", "1") == "1"


def seed_users(s):
    if s.scalar(select(User).limit(1)):
        return
    if DEMO:
        for name, role, limit in [("admin", "admin", 1_000_000), ("approver", "approver", 15_000),
                                  ("viewer", "viewer", 0)]:
            s.add(User(username=name, role=role, approval_limit=limit,
                       password_hash=hash_password(f"demo-{name}")))
    else:
        password = os.getenv("ADMIN_PASSWORD", "")
        if len(password) < 10:
            raise RuntimeError("Set ADMIN_PASSWORD (10+ characters) when DEMO=0")
        s.add(User(username="admin", role="admin", approval_limit=1_000_000,
                   password_hash=hash_password(password)))


def seed(today: date | None = None, reset: bool = False):
    today = today or date.today()
    if reset:
        Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    rng = random.Random(42)
    d = lambda n: today + timedelta(days=n)
    with Session.begin() as s:
        seed_users(s)
        if not DEMO or s.scalar(select(Product).limit(1)):
            return
        s.add_all([
            Supplier(id=1, name="Indus Components", email="sales@indus.example", reliability=0.86),
            Supplier(id=2, name="Margalla Supply Co", email="orders@margalla.example", reliability=0.94),
            Supplier(id=3, name="Ravi Traders", email="desk@ravi.example", reliability=0.78),
            Supplier(id=4, name="Chenab Industrial", email="hello@chenab.example", reliability=0.90),
        ])
        s.add_all([
            Product(sku="CTRL-100", name="Motor controller", on_hand=120, safety_stock=60, sell_price=60),
            Product(sku="SENS-200", name="Proximity sensor", on_hand=900, safety_stock=150, sell_price=18),
            Product(sku="CABL-300", name="Cable harness", on_hand=210, safety_stock=100, sell_price=9),
        ])
        s.flush()
        for sup, sku, price, lead, cap, fee in [
                (1, "CTRL-100", 40, 7, 1000, 80), (2, "CTRL-100", 44, 2, 400, 100),
                (3, "CTRL-100", 38, 6, 800, 60), (4, "CTRL-100", 47, 1, 120, 60),
                (1, "SENS-200", 11, 8, 2000, 50), (4, "SENS-200", 12.5, 3, 500, 40),
                (3, "CABL-300", 4, 5, 3000, 40), (4, "CABL-300", 4.6, 3, 250, 30),
                (2, "CABL-300", 4.9, 4, 2000, 45)]:
            s.add(Offer(supplier_id=sup, sku=sku, unit_price=price, lead_days=lead,
                        capacity=cap, shipping_fee=fee))
        # PO-1001 is a multi-line order.
        s.add_all([PurchaseOrder(po_number="PO-1001", supplier_id=1),
                   PurchaseOrder(po_number="PO-1002", supplier_id=1)])
        s.flush()
        s.add_all([
            POLine(po_number="PO-1001", sku="CTRL-100", qty=500, unit_price=40),
            POLine(po_number="PO-1001", sku="SENS-200", qty=300, unit_price=11),
            POLine(po_number="PO-1002", sku="SENS-200", qty=600, unit_price=11),
            Shipment(po_number="PO-1001", promised_date=d(2), eta=d(2), expedite_fee=1500, expedite_days=2),
            Shipment(po_number="PO-1002", promised_date=d(6), eta=d(6), expedite_fee=400, expedite_days=1),
            SalesOrder(order_no="SO-501", customer="Karachi Robotics", sku="CTRL-100", qty=80, due_date=d(1)),
            SalesOrder(order_no="SO-502", customer="Lahore Automation", sku="CTRL-100", qty=150, due_date=d(3)),
            SalesOrder(order_no="SO-503", customer="Peshawar Motors", sku="CTRL-100", qty=100, due_date=d(4)),
            SalesOrder(order_no="SO-601", customer="Multan Textiles", sku="SENS-200", qty=200, due_date=d(5)),
        ])
        for sku, base in [("CTRL-100", 30), ("SENS-200", 45), ("CABL-300", 40)]:
            for i in range(730, 0, -1):
                day = d(-i)
                promo = (day.toordinal() // 7) % 7 == 0
                season = 1 + 0.2 * math.sin(2 * math.pi * day.timetuple().tm_yday / 365)
                week = 0.6 if day.weekday() >= 5 else 1.1
                qty = base * season * week * (1.5 if promo else 1) + rng.gauss(0, base * 0.12)
                s.add(Demand(sku=sku, day=day, qty=max(0, round(qty)), promo=promo))
        for sup in (1, 2, 3, 4):
            for i in range(30, 0, -1):
                bad = sup == 3 and i <= 4
                s.add(Delivery(supplier_id=sup, day=d(-i * 6),
                               days_late=rng.choice([5, 6, 7]) if bad else rng.choice([0, 0, 0, 1]),
                               price_change_pct=rng.uniform(12, 18) if bad else rng.uniform(-1, 1)))


if __name__ == "__main__":
    seed(reset=True)
    print("Database reset and seeded.")
