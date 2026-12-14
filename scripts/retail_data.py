"""Real sales data: UK online retailer, Dec 2009 to Dec 2011 (UCI "Online Retail II",
Dr. Daqing Chen), packaged at github.com/allanvc/onlineretail2 for non-commercial use.

  python -m scripts.retail_data evaluate        # forecast accuracy on 30 products
  python -m scripts.retail_data load --top 6    # add real products to the database
"""
import argparse
import urllib.request
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

URL = "https://raw.githubusercontent.com/allanvc/onlineretail2/master/data/onlineretail2.rda"
CACHE = Path("data/onlineretail2.rda")


def daily_sales(top: int) -> dict:
    """{stock_code: (name, median_price, daily units Series)} for the best sellers."""
    import pyreadr
    if not CACHE.exists():
        CACHE.parent.mkdir(exist_ok=True)
        urllib.request.urlretrieve(URL, CACHE)
    df = next(iter(pyreadr.read_r(str(CACHE)).values()))
    df = df[~df.Invoice.str.startswith("C") & (df.Quantity > 0) & (df.Price > 0)
            & df.StockCode.str.match(r"^\d{5}")].copy()
    df["day"] = pd.to_datetime(df.InvoiceDate).dt.normalize()
    calendar = pd.date_range(df.day.min(), df.day.max())
    # Best sellers by number of days with a sale, then by units.
    stats = df.groupby("StockCode").agg(days=("day", "nunique"), units=("Quantity", "sum"))
    codes = stats.sort_values(["days", "units"], ascending=False).head(top).index
    out = {}
    for code in codes:
        part = df[df.StockCode == code]
        series = part.groupby("day").Quantity.sum().reindex(calendar, fill_value=0)
        out[code] = (str(part.Description.mode().iat[0]).title(), float(part.Price.median()), series)
    return out


def evaluate_products(top: int):
    from app.forecast import MODELS, evaluate
    results = []
    for code, (_, _, series) in daily_sales(top).items():
        hist = pd.DataFrame({"day": series.index, "qty": series.to_numpy(), "promo": False})
        r = evaluate(hist)
        mean_units = series.iloc[-60:].mean()
        results.append({"code": code, "chosen": r["model"], "mean": mean_units,
                        **{m: r["scores"][m]["test"] for m in MODELS},
                        "selected": r["scores"][r["model"]]["test"]})
    t = pd.DataFrame(results)
    print(f"{len(t)} products, error on the last 60 days (14 days ahead)")
    for col in [*MODELS, "selected"]:
        print(f"  {col:18s} MAE {t[col].mean():7.1f}   WAPE {t[col].sum() / t['mean'].sum():.0%}")
    print("Chosen per product:", t.chosen.value_counts().to_dict())


def load(top: int):
    from sqlalchemy import delete

    from app.db import Demand, Offer, Product, Session, Supplier
    from app.seed import seed
    seed()
    data = daily_sales(top)
    last = max(s.index.max() for _, _, s in data.values()).date()
    # Shift by whole weeks so weekdays stay the same and history ends just before today.
    shift = timedelta(days=(date.today() - timedelta(days=1) - last).days // 7 * 7)
    with Session.begin() as s:
        suppliers = s.query(Supplier).order_by(Supplier.id).limit(3).all()
        if not suppliers:
            raise SystemExit("Add suppliers first (run with DEMO=1).")
        for code, (name, price, series) in data.items():
            sku = f"R-{code}"
            recent = float(series.iloc[-28:].mean())
            s.execute(delete(Demand).where(Demand.sku == sku))
            s.merge(Product(sku=sku, name=name[:80], on_hand=int(recent * 8),
                            safety_stock=int(recent * 3), sell_price=round(price, 2)))
            s.flush()
            s.execute(delete(Offer).where(Offer.sku == sku))
            # Purchase terms are invented: the dataset only has selling data.
            for supplier, cost, lead, fee in zip(suppliers, (0.60, 0.66, 0.57), (7, 3, 6), (30, 40, 25)):
                s.add(Offer(supplier_id=supplier.id, sku=sku, unit_price=round(price * cost, 2),
                            lead_days=lead, capacity=max(100, int(recent * 40)), shipping_fee=fee))
            for day, qty in series.items():
                s.add(Demand(sku=sku, day=day.date() + shift, qty=int(qty), promo=False))
    print(f"Loaded {len(data)} real products. Restart the server.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["evaluate", "load"])
    parser.add_argument("--top", type=int)
    args = parser.parse_args()
    np.random.seed(42)
    if args.command == "evaluate":
        evaluate_products(args.top or 30)
    else:
        load(args.top or 6)
