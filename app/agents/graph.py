"""LangGraph workflow: risk -> procurement -> logistics -> communication -> save.

It handles both delayed shipments and predicted shortages. It ends by saving a
case that waits for a person. It cannot buy or send anything itself.
"""
from datetime import date, timedelta
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from sqlalchemy import select

from .. import llm
from ..db import (Audit, Case, Offer, POLine, Product, PurchaseOrder, SalesOrder, Session,
                  Shipment, Supplier)
from ..forecast import forecast
from ..monitor import supplier_anomalies
from ..planning import Line, Offer as PlanOffer, allocate, purchase_options


class State(TypedDict, total=False):
    kind: str            # delay | shortage
    subject: str         # PO number or SKU
    delay_days: int
    today: date
    items: list
    plan: dict
    emails: list
    explanation: str
    case_id: int | None
    log: list


def _log(state, agent, message):
    return state.get("log", []) + [(agent, message)]


def open_supply(s, sku: str, exclude_po: str = "") -> list[tuple[date, int]]:
    rows = s.execute(select(Shipment.eta, POLine.qty)
                     .join(PurchaseOrder, PurchaseOrder.po_number == Shipment.po_number)
                     .join(POLine, POLine.po_number == PurchaseOrder.po_number)
                     .where(POLine.sku == sku, PurchaseOrder.status == "open",
                            PurchaseOrder.po_number != exclude_po)).all()
    return [(d, q) for d, q in rows]


def eligible_offers(s, sku: str, exclude_supplier: int | None, flagged: set) -> list[PlanOffer]:
    """Active, unflagged suppliers, with capacity reduced by what is already on order."""
    out = []
    rows = s.execute(select(Offer, Supplier).join(Supplier, Offer.supplier_id == Supplier.id)
                     .where(Offer.sku == sku, Supplier.active.is_(True))
                     .order_by(Supplier.id)).all()
    for offer, sup in rows:
        if sup.id == exclude_supplier or sup.id in flagged:
            continue
        booked = sum(s.scalars(select(POLine.qty).join(
            PurchaseOrder, PurchaseOrder.po_number == POLine.po_number)
            .where(PurchaseOrder.supplier_id == sup.id, PurchaseOrder.status == "open",
                   POLine.sku == sku)).all())
        if offer.capacity > booked:
            out.append(PlanOffer(sup.id, sup.name, offer.unit_price, offer.lead_days,
                                 offer.capacity - booked, offer.shipping_fee))
    return out


def snapshot(s, sku: str) -> list:
    """Stock, incoming supply and open orders. If any of it changes, a plan is stale."""
    orders = s.execute(select(SalesOrder.order_no, SalesOrder.qty, SalesOrder.due_date)
                       .where(SalesOrder.sku == sku, SalesOrder.status == "open")).all()
    return [s.get(Product, sku).on_hand,
            sorted([d.isoformat(), q] for d, q in open_supply(s, sku)),
            sorted([n, q, d.isoformat()] for n, q, d in orders)]


def demand_lines(s, sku: str, today: date, include_forecast: bool) -> list[Line]:
    orders = s.scalars(select(SalesOrder).where(SalesOrder.sku == sku,
                                                SalesOrder.status == "open")).all()
    lines = [Line(o.order_no, o.customer, o.qty, o.due_date) for o in orders]
    if not include_forecast:
        return lines
    for i, qty in enumerate(forecast(sku, today)["daily"]):
        day = today + timedelta(days=i)
        booked = sum(line.qty for line in lines if line.due == day and line.ref.startswith("SO-"))
        if round(qty) > booked:  # confirmed orders are part of the forecast demand
            lines.append(Line(f"forecast {day}", "expected demand", round(qty) - booked, day))
    return lines


def risk_agent(state: State):
    today, items = state["today"], []
    with Session() as s:
        if state["kind"] == "delay":
            po = s.get(PurchaseOrder, state["subject"])
            ship = s.scalar(select(Shipment).where(Shipment.po_number == po.po_number))
            for line in s.scalars(select(POLine).where(POLine.po_number == po.po_number)
                                  .order_by(POLine.id)).all():
                p = s.get(Product, line.sku)
                lines = demand_lines(s, line.sku, today, include_forecast=False)
                others = open_supply(s, line.sku, po.po_number)
                eta = max(ship.eta, today)
                affected = allocate(p.on_hand, others + [(eta, line.qty)], lines, today, p.sell_price)
                items.append({"sku": line.sku, "on_hand": p.on_hand, "price": p.sell_price,
                              "lines": lines, "others": others, "po_qty": line.qty, "eta": eta,
                              "base_price": line.unit_price, "exclude": po.supplier_id,
                              "safety": 0, "affected": affected})
        else:
            p = s.get(Product, state["subject"])
            lines = demand_lines(s, p.sku, today, include_forecast=True)
            others = open_supply(s, p.sku)
            affected = allocate(p.on_hand, others, lines, today, p.sell_price)
            items.append({"sku": p.sku, "on_hand": p.on_hand, "price": p.sell_price,
                          "lines": lines, "others": others, "po_qty": 0, "eta": today,
                          "base_price": None, "exclude": None, "safety": p.safety_stock,
                          "affected": affected})
    count = sum(len(i["affected"]) for i in items)
    return {"items": items, "log": _log(state, "risk", f"{state['subject']}: {count} demand "
                                                       "line(s) would be late without action")}


def procurement_agent(state: State):
    today, flagged = state["today"], {a["supplier_id"] for a in supplier_anomalies()}
    expedite = None
    with Session() as s:
        if state["kind"] == "delay":
            ship = s.scalar(select(Shipment).where(Shipment.po_number == state["subject"]))
            if ship.expedite_days:
                expedite = {"days": ship.expedite_days, "fee": ship.expedite_fee}
        offers = {i["sku"]: eligible_offers(s, i["sku"], i["exclude"], flagged)
                  for i in state["items"]}

    def build(speed_up: bool):
        """Best option per product, with or without expediting the delayed shipment."""
        parts = []
        for i in state["items"]:
            eta = i["eta"]
            if speed_up:
                eta = max(today, eta - timedelta(days=expedite["days"]))
            arrivals = i["others"] + ([(eta, i["po_qty"])] if i["po_qty"] else [])
            base = i["base_price"]
            if base is None:
                base = min((o.unit_price for o in offers[i["sku"]]), default=0)
            parts.append(purchase_options(i["sku"], i["on_hand"], arrivals, i["lines"],
                                          offers[i["sku"]], today, i["price"], base, i["safety"]))
        best = [p[0] for p in parts]
        fee = expedite["fee"] if speed_up else 0
        total = lambda k: round(sum(b[k] for b in best), 2)
        labels = [f"{b['sku']}: {b['label']}" for b in best if b["buys"]]
        if speed_up:
            labels.insert(0, f"Expedite {state['subject']}")
        return {"label": "; ".join(labels) or ("Wait, no new order" if state["kind"] == "delay"
                                               else "No eligible supplier, follow up manually"),
                "expedite": speed_up, "buys": [x for b in best for x in b["buys"]],
                "extra_cost": round(total("extra_cost") + fee, 2), "penalty": total("penalty"),
                "total_impact": round(total("total_impact") + fee, 2),
                "cash_outlay": round(total("cash_outlay") + fee, 2),
                "late_lines": sum(b["late_lines"] for b in best)}, parts

    base_plan, parts = build(False)
    plans = [base_plan]
    if expedite:
        plans.append(build(True)[0])
    if state["kind"] == "delay":
        wait = [next(o for o in p if not o["buys"]) for p in parts]
        plans.append({"label": "Wait, no new order", "expedite": False, "buys": [], "extra_cost": 0,
                      "penalty": round(sum(w["penalty"] for w in wait), 2),
                      "total_impact": round(sum(w["total_impact"] for w in wait), 2),
                      "cash_outlay": 0, "late_lines": sum(w["late_lines"] for w in wait)})
    note = f"compared {sum(len(p) for p in parts)} purchase option(s)"
    if flagged:
        note += f"; excluded {len(flagged)} flagged supplier(s)"
    unique = {p["label"]: p for p in plans}
    return {"plan": {"plans": list(unique.values()),
                     "alternatives": {p[0]["sku"]: p for p in parts}},
            "log": _log(state, "procurement", note)}


def logistics_agent(state: State):
    ranked = sorted(state["plan"]["plans"],
                    key=lambda p: (p["total_impact"], p["late_lines"], p["cash_outlay"]))
    best = ranked[0]
    facts = (f"Recommended: {best['label']}. Total impact USD {best['total_impact']}. "
             f"Cash needed USD {best['cash_outlay']}.")
    if len(ranked) > 1:
        facts += f" Next best: {ranked[1]['label']} at USD {ranked[1]['total_impact']}."
    text, source = llm.explain(facts)
    return {"plan": {**state["plan"], "plans": ranked, "recommended": best}, "explanation": text,
            "log": _log(state, "logistics", f"recommends {best['label']} (explained by {source})")}


def communication_agent(state: State):
    best, emails = state["plan"]["recommended"], []

    def add(supplier_id, subject, lines):
        with Session() as s:
            sup = s.get(Supplier, supplier_id)
        draft = "\n".join([f"Dear {sup.name} team,", ""] + lines
                          + ["", "Regards,", "Procurement Team"])
        body, _ = llm.reword(draft)
        emails.append({"supplier_id": sup.id, "to": sup.email, "subject": subject, "body": body})

    by_supplier = {}
    for buy in best["buys"]:
        by_supplier.setdefault(buy["supplier_id"], []).append(buy)
    for supplier_id, buys in by_supplier.items():
        add(supplier_id, f"Purchase request: {', '.join(b['sku'] for b in buys)}",
            ["We would like to order:"]
            + [f"- {b['qty']} units of {b['sku']} at USD {b['unit_price']:.2f}, "
               f"needed by {b['eta']}" for b in buys]
            + ["", "Please confirm price, quantity and dispatch date."])
    if state["kind"] == "delay":
        po_number = state["subject"]
        with Session() as s:
            po = s.get(PurchaseOrder, po_number)
            eta = s.scalar(select(Shipment.eta).where(Shipment.po_number == po_number))
        ask_text = (f"Please expedite purchase order {po_number} and confirm the new date and fee."
                    if best["expedite"] else
                    f"Please confirm {eta} as the firm arrival date for purchase order {po_number}.")
        add(po.supplier_id, f"{'Expedite' if best['expedite'] else 'Confirm date'}: {po_number}",
            [ask_text])
    return {"emails": emails,
            "log": _log(state, "communication", f"drafted {len(emails)} supplier email(s)")}


def save_case(state: State):
    affected = [dict(a, sku=i["sku"]) for i in state["items"] for a in i["affected"]]
    status = "pending_approval" if affected else "monitoring"
    plan = state.get("plan", {})
    report = {"delay_days": state.get("delay_days", 0), "affected": affected,
              "plans": plan.get("plans", []), "recommended": plan.get("recommended"),
              "alternatives": plan.get("alternatives", {}), "emails": state.get("emails", []),
              "explanation": state.get("explanation", ""),
              "skus": [i["sku"] for i in state["items"]]}
    with Session.begin() as s:
        report["snapshot"] = {sku: snapshot(s, sku) for sku in report["skus"]}
        for old in s.scalars(select(Case).where(Case.subject == state["subject"],
                                                Case.kind == state["kind"],
                                                Case.status == "pending_approval")):
            old.status = "superseded"
        if state["kind"] == "delay" and affected:  # the delay plan now covers these products
            skus = {i["sku"] for i in state["items"]}
            for old in s.scalars(select(Case).where(Case.kind == "shortage", Case.subject.in_(skus),
                                                    Case.status == "pending_approval")):
                old.status = "superseded"
        case = Case(kind=state["kind"], subject=state["subject"], status=status, report=report)
        s.add(case)
        s.flush()
        for agent, message in state["log"]:
            s.add(Audit(case_id=case.id, actor=agent, message=message))
        return {"case_id": case.id}


def build_graph():
    g = StateGraph(State)
    for name, fn in [("risk", risk_agent), ("procurement", procurement_agent),
                     ("logistics", logistics_agent), ("communication", communication_agent),
                     ("save", save_case)]:
        g.add_node(name, fn)
    g.add_edge(START, "risk")
    g.add_conditional_edges(
        "risk", lambda st: "procurement" if any(i["affected"] for i in st["items"]) else "save")
    g.add_edge("procurement", "logistics")
    g.add_edge("logistics", "communication")
    g.add_edge("communication", "save")
    g.add_edge("save", END)
    return g.compile()


GRAPH = build_graph()
