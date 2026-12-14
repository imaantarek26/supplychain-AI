# SupplyChain AI: Autonomous Supply Chain Management System

Monitors inventory, shipments, suppliers and purchase orders, predicts shortages,
and prepares a recovery plan when something goes wrong. **A person approves before
anything is bought or any email leaves.**

![Overview](docs/overview.png)

## Quick start

```bash
pip install -r requirements.txt
uvicorn app.main:app            # http://127.0.0.1:8000
```

| Demo login | Password | Can do | Approval limit |
|---|---|---|---|
| admin | demo-admin | everything | $1,000,000 |
| approver | demo-approver | approve, receive, ship | $15,000 |
| viewer | demo-viewer | read only | - |

Reset the sample data: `python -m app.seed`. Tests: `pytest -q`.

Full stack (PostgreSQL, Kafka, Mailpit test inbox at http://localhost:8025):
`docker compose up --build`

## Try it

1. Sign in as `admin`. The monitor has already opened shortage and supplier cases.
2. **Simulate 3 day delay on PO-1001.** The delay case replaces the CTRL-100 shortage case.
3. Show the affected customer orders, the compared plans and the audit trail.
4. Approve. A new purchase order appears under Orders, the email under Outbox.
5. Suppliers tab: paste "New delivery date is <a future date, YYYY-MM-DD>" and confirm it.
6. Inventory tab: open a forecast chart.

## Real data

```bash
python -m scripts.retail_data evaluate      # accuracy on 30 best-selling products
python -m scripts.retail_data load --top 6  # add real products, then restart
```

Source: UCI *Online Retail II* (a UK online retailer, 2009 to 2011, donated by
Dr. Daqing Chen), via `github.com/allanvc/onlineretail2`, non-commercial use.
Dates are shifted by whole weeks to end today.

14 days ahead, last 60 days held out, 30 products:

| Model | Mean absolute error (units/day) | WAPE |
|---|---|---|
| **XGBoost** | **43.9** | 73% |
| 4 week mean | 51.0 | 85% |
| Same weekday mean | 51.9 | 86% |

XGBoost's error is about 14% lower than the 4 week mean, although absolute error
remains high because wholesale orders are spiky. In the app, each product uses
whichever model won on a separate validation window (25 XGBoost, 5 weekday mean;
combined MAE 44.9).

The dataset has selling data only: suppliers, purchase prices, lead times, stock
levels and shipments are invented.

## Architecture

```
carrier webhook / API / Kafka        background monitor (every 60 s)
          |                          overdue shipments, predicted shortages,
          v                          unusual suppliers
   LangGraph: risk -> procurement -> logistics -> communication -> save case
                                                                      |
                              person approves (role + money limit) <--+
                                      |
                     new purchase orders + email outbox -> SMTP
```

| Part | File |
|---|---|
| Forecasting | `app/forecast.py` |
| Delay and anomaly detection | `app/monitor.py` |
| Allocation, penalties, split orders | `app/planning.py` |
| Agent workflow | `app/agents/graph.py` |
| Approvals, events, receiving, replies | `app/service.py` |
| API, login, CSV import, webhook | `app/main.py` |
| Email / Kafka / optional LLM | `app/mailer.py`, `app/events.py`, `app/llm.py` |

## Design decisions

- **Code does the maths, not the LLM.** Agents are workflow steps with explicit rules.
  An optional LLM rewords emails, explains the choice and reads supplier replies.
  Text with changed numbers is discarded.
- **Stale plans cannot be approved.** If stock, orders, shipments, prices or capacity
  changed, approval is refused until the case is re-planned.
- **Repeat events are safe.** Each event id is processed once.
- **Supplier messages are untrusted.** A parsed date changes nothing until a person confirms.

## LLM (optional)

Ollama: `OLLAMA_URL=http://localhost:11434 LLM_MODEL=llama3.2`.
OpenAI-compatible: `LLM_BASE_URL=.../v1 LLM_API_KEY=... LLM_MODEL=...`.
All settings are in `.env.example`.

## Webhook

`POST /api/webhooks/carrier`, body `{"po_number","delay_days","event_id"}`,
headers `X-Timestamp` (unix seconds) and
`X-Signature` = hex HMAC-SHA256(`WEBHOOK_SECRET`, timestamp + "." + body).

## Power BI

1. `docker compose up -d`, then
   `docker compose exec -T db psql -U sc -d supplychain < sql/powerbi_views.sql`
2. Open `powerbi/SupplyChain.pbip` in Power BI Desktop, refresh, sign in as `sc` / `sc`.
3. Save as `.pbix` if you want a single file.

The four views can also be loaded through Get data > PostgreSQL. Older Desktop versions need "Power BI Project" enabled
under preview features.

## Testing

```bash
pytest -q
```

28 tests cover planning, approvals, event handling and integrations, on SQLite and
PostgreSQL. The GitHub Actions workflow runs them, then starts the Docker stack and
runs an end to end check (`scripts/smoke.py`) through Kafka.

Tested and verified by Imaan.

## Limitations

- Supplier, price, stock and shipment data are sample data.
- Production use would need ERP and carrier integration, HTTPS and secret
  management, database migrations, currency and tax handling, minimum order
  quantities and a security review. Demo logins must be off (`DEMO=0`).
- The API and the Kafka worker do not share a lock, and an email interrupted while
  sending stays in "sending".
- Late penalties (5% per day, capped at 30%) are assumptions. The recommended plan
  is the best of those compared, not a proven optimum.

## Author

Imaan, BS Artificial Intelligence, SZABIST Islamabad
