"""Deterministic maths: who gets served when, and what each plan costs.

The LLM never calculates money or quantities. This module does.
"""
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import combinations

PENALTY_PER_DAY = 0.05   # share of line value lost per day late
PENALTY_CAP = 0.30
NEVER = 30               # days late assumed if no known supply covers a line


@dataclass
class Line:
    ref: str
    customer: str
    qty: int
    due: date


@dataclass
class Offer:
    supplier_id: int
    supplier: str
    unit_price: float
    lead_days: int
    capacity: int
    shipping_fee: float


def allocate(on_hand: int, arrivals, lines: list[Line], today: date, price: float) -> list[dict]:
    """Serve demand in due date order. Returns only what would be late."""
    supply = [(today, on_hand)] + sorted((max(d, today), q) for d, q in arrivals)
    late, needed = [], 0
    for line in sorted(lines, key=lambda x: (x.due, x.ref)):
        needed += line.qty
        total, ready = 0, None
        for day, qty in supply:
            total += qty
            if total >= needed:
                ready = day
                break
        ready = ready or line.due + timedelta(days=NEVER)
        days = (ready - line.due).days
        if days > 0:
            value = line.qty * price
            late.append({"ref": line.ref, "customer": line.customer, "qty": line.qty,
                         "due": line.due.isoformat(), "ready": ready.isoformat(),
                         "days_late": days, "value": round(value, 2),
                         "penalty": round(value * min(PENALTY_CAP, PENALTY_PER_DAY * days), 2)})
    return late


def shortfall(on_hand: int, arrivals, lines: list[Line]) -> int:
    worst, needed = 0, 0
    for line in sorted(lines, key=lambda x: x.due):
        needed += line.qty
        have = on_hand + sum(q for d, q in arrivals if d <= line.due)
        worst = max(worst, needed - have)
    return worst


def _fill(qty: int, ranked: list[Offer]) -> list[tuple[Offer, int]]:
    picked = []
    for offer in ranked:
        take = min(qty, offer.capacity)
        if take > 0:
            picked.append((offer, take))
            qty -= take
    return picked


def purchase_options(sku: str, on_hand: int, arrivals, lines, offers: list[Offer], today: date,
                     price: float, base_price: float, extra_qty: int = 0) -> list[dict]:
    """'Do nothing' plus single and split (up to 3 suppliers) purchase plans.

    extra_cost = price premium over base_price + shipping.
    """
    def option(buys):
        incoming = [(today + timedelta(days=o.lead_days), q) for o, q in buys]
        late = allocate(on_hand, list(arrivals) + incoming, lines, today, price)
        extra = sum(max(0, o.unit_price - base_price) * q + o.shipping_fee for o, q in buys)
        penalty = sum(x["penalty"] for x in late)
        return {"sku": sku,
                "buys": [{"supplier_id": o.supplier_id, "supplier": o.supplier, "sku": sku,
                          "qty": q, "unit_price": o.unit_price,
                          "eta": (today + timedelta(days=o.lead_days)).isoformat()}
                         for o, q in buys],
                "label": " + ".join(f"{q} from {o.supplier}" for o, q in buys) or "No new order",
                "extra_cost": round(extra, 2), "penalty": round(penalty, 2),
                "total_impact": round(extra + penalty, 2), "late_lines": len(late),
                "cash_outlay": round(sum(o.unit_price * q + o.shipping_fee for o, q in buys), 2)}

    options = [option([])]
    gap = shortfall(on_hand, arrivals, lines)
    if gap > 0:
        seen = set()
        for size in (1, 2, 3):
            for group in combinations(offers, size):
                for key in (lambda o: (o.unit_price, o.lead_days), lambda o: (o.lead_days, o.unit_price)):
                    buys = _fill(gap + extra_qty, sorted(group, key=key))
                    signature = tuple(sorted((o.supplier_id, q) for o, q in buys))
                    if signature not in seen:
                        seen.add(signature)
                        options.append(option(buys))
    options.sort(key=lambda o: (o["total_impact"], o["late_lines"], o["cash_outlay"], len(o["buys"])))
    # Always keep "do nothing" visible next to the best few.
    keep = options[:5]
    if not any(not o["buys"] for o in keep):
        keep.append(next(o for o in options if not o["buys"]))
    return keep
