"""Delayed shipment and unusual supplier activity detection."""
from datetime import date
from statistics import mean, median

from sqlalchemy import select

from .db import Delivery, PurchaseOrder, Session, Shipment, Supplier


def delayed_shipments(today: date | None = None) -> list[dict]:
    today = today or date.today()
    with Session() as s:
        rows = s.scalars(select(Shipment)
                         .join(PurchaseOrder, Shipment.po_number == PurchaseOrder.po_number)
                         .where(PurchaseOrder.status == "open")).all()
        out = []
        for sh in rows:
            late = max((sh.eta - sh.promised_date).days, (today - sh.promised_date).days)
            if late > 0:
                out.append({"po_number": sh.po_number, "days_late": late, "eta": sh.eta.isoformat(),
                            "overdue_days": max(0, (today - sh.eta).days)})
        return out


def supplier_anomalies(recent: int = 4) -> list[dict]:
    """Compare each supplier's latest deliveries with its own earlier history
    using a robust z-score (median and MAD) with a floor against tiny noise."""
    out = []
    with Session() as s:
        for sup in s.scalars(select(Supplier)).all():
            rows = s.scalars(select(Delivery).where(Delivery.supplier_id == sup.id)
                             .order_by(Delivery.day, Delivery.id)).all()
            if len(rows) < recent + 8:
                continue
            for field, floor, label in [("days_late", 1.0, "days late"),
                                        ("price_change_pct", 2.0, "price change %")]:
                past = [getattr(r, field) for r in rows[:-recent]]
                latest = mean(getattr(r, field) for r in rows[-recent:])
                mid = median(past)
                spread = max(1.4826 * median(abs(x - mid) for x in past), floor)
                score = (latest - mid) / spread
                if score > 3:
                    out.append({"supplier_id": sup.id, "supplier": sup.name, "metric": label,
                                "usual": round(mid, 1), "recent": round(latest, 1),
                                "score": round(score, 1)})
    return out
