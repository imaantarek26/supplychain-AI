"""Demand forecasting. XGBoost competes with two simple baselines for every product,
and whichever was most accurate on a validation window is used."""
from datetime import date, timedelta
from functools import lru_cache

import numpy as np
import pandas as pd
from sqlalchemy import select
from xgboost import XGBRegressor

from .db import Demand, Session

HORIZON = 14
FEATURES = ["dow", "doy_sin", "doy_cos", "promo", "lag14", "lag21", "lag28", "mean28"]


def is_planned_promo(day: date) -> bool:
    """Stand-in for a marketing calendar in the sample data."""
    return (day.toordinal() // 7) % 7 == 0


def features(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["dow"] = df.day.dt.dayofweek
    angle = 2 * np.pi * df.day.dt.dayofyear / 365
    df["doy_sin"], df["doy_cos"] = np.sin(angle), np.cos(angle)
    # Every input is at least HORIZON days old, so the future never leaks in.
    for lag in (14, 21, 28):
        df[f"lag{lag}"] = df.qty.shift(lag)
    df["mean28"] = df.qty.shift(HORIZON).rolling(28).mean()
    df["weekday4"] = sum(df.qty.shift(lag) for lag in (14, 21, 28, 35)) / 4
    return df


def _xgb(train: pd.DataFrame, rows: pd.DataFrame) -> np.ndarray:
    model = XGBRegressor(n_estimators=250, max_depth=3, learning_rate=0.03, subsample=0.9,
                         objective="reg:absoluteerror", random_state=42, n_jobs=1)
    cap = train.qty.quantile(0.99)  # keep one-off bulk orders from dominating
    model.fit(train[FEATURES].astype(float), train.qty.clip(upper=cap))
    return np.clip(model.predict(rows[FEATURES].astype(float)), 0, None)


MODELS = {
    "xgboost": _xgb,
    "4-week mean": lambda train, rows: rows.mean28.to_numpy(),
    "same weekday mean": lambda train, rows: rows.weekday4.to_numpy(),
}


def evaluate(hist: pd.DataFrame) -> dict:
    """Choose on days -120..-60, report on the untouched last 60 days."""
    data = features(hist).dropna()
    splits = {"valid": (data.iloc[:-120], data.iloc[-120:-60]),
              "test": (data.iloc[:-60], data.iloc[-60:])}
    scores = {name: {split: float(np.mean(np.abs(fn(train, rows) - rows.qty)))
                     for split, (train, rows) in splits.items()}
              for name, fn in MODELS.items()}
    best = min(scores, key=lambda n: scores[n]["valid"])
    return {"model": best, "scores": scores}


def load_history(sku: str, today: date) -> pd.DataFrame:
    with Session() as s:
        rows = s.execute(select(Demand.day, Demand.qty, Demand.promo)
                         .where(Demand.sku == sku, Demand.day < today).order_by(Demand.day)).all()
    if len(rows) < 200:
        raise ValueError(f"Not enough demand history for {sku}")
    df = pd.DataFrame(rows, columns=["day", "qty", "promo"])
    df["day"] = pd.to_datetime(df.day)
    df = df.groupby("day").agg(qty=("qty", "sum"), promo=("promo", "max"))
    df = df.reindex(pd.date_range(df.index.min(), today - timedelta(days=1)))
    df["qty"] = df.qty.fillna(df.qty.shift(7)).fillna(df.qty.tail(28).mean())
    df["promo"] = df.promo.fillna(False).astype(bool)
    return df.rename_axis("day").reset_index()


@lru_cache(maxsize=128)
def forecast(sku: str, today: date) -> dict:
    hist = load_history(sku, today)
    result = evaluate(hist)
    days = [today + timedelta(days=i) for i in range(HORIZON)]
    promos = [is_planned_promo(d) for d in days] if hist.promo.any() else [False] * HORIZON
    future = pd.DataFrame({"day": pd.to_datetime(days), "qty": np.nan, "promo": promos})
    full = features(pd.concat([hist, future], ignore_index=True))
    daily = MODELS[result["model"]](features(hist).dropna(), full.iloc[-HORIZON:])
    scores = result["scores"]
    return {"daily": [round(float(x), 1) for x in daily], "model": result["model"],
            "mae": round(scores[result["model"]]["test"], 2),
            "baseline_mae": round(scores["4-week mean"]["test"], 2),
            "history": [int(x) for x in hist.qty.tail(42)]}
