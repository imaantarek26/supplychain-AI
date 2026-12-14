"""Writes the Power BI project (PBIP) in powerbi/. Run again after editing."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "powerbi"
BASE = "https://developer.microsoft.com/json-schemas/fabric/"
TABLES = {
    "v_open_shipments": {"po_number": "string", "supplier": "string", "sku": "string", "qty": "int64",
                         "value_usd": "double", "promised_date": "dateTime", "eta": "dateTime",
                         "days_late": "int64"},
    "v_supplier_performance": {"supplier": "string", "day": "dateTime", "days_late": "int64",
                               "price_change_pct": "double", "on_time": "int64"},
    "v_cases": {"id": "int64", "kind": "string", "subject": "string", "status": "string",
                "decided_by": "string", "created_at": "dateTime", "affected_lines": "int64",
                "impact_usd": "double", "plan": "string"},
    "v_stock": {"sku": "string", "name": "string", "on_hand": "int64", "safety_stock": "int64",
                "on_order": "int64"},
}
MEASURES = {
    "v_open_shipments": {"Late shipments": "CALCULATE(COUNTROWS(v_open_shipments), v_open_shipments[days_late] > 0) + 0"},
    "v_supplier_performance": {"On-time rate": "AVERAGE(v_supplier_performance[on_time])"},
    "v_cases": {"Cases waiting": 'CALCULATE(COUNTROWS(v_cases), v_cases[status] = "pending_approval") + 0'},
}


def write(path: str, content):
    target = ROOT / path
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, dict):
        content = json.dumps(content, indent=2)
    target.write_text(content + "\n")


def tmdl_table(name, columns):
    out = [f"table {name}"]
    for measure, dax in MEASURES.get(name, {}).items():
        out += [f"\tmeasure '{measure}' = {dax}", ""]
    for column, kind in columns.items():
        out += [f"\tcolumn {column}", f"\t\tdataType: {kind}", f"\t\tsourceColumn: {column}",
                "\t\tsummarizeBy: none", ""]
    out += [f"\tpartition {name} = m", "\t\tmode: import", "\t\tsource =", "\t\t\t\tlet",
            "\t\t\t\t    Source = PostgreSQL.Database(Server, Database),",
            f'\t\t\t\t    Data = Source{{[Schema="public",Item="{name}"]}}[Data]',
            "\t\t\t\tin", "\t\t\t\t    Data"]
    return "\n".join(out)


def field(table, name, measure=False):
    kind = "Measure" if measure else "Column"
    return {"field": {kind: {"Expression": {"SourceRef": {"Entity": table}}, "Property": name}},
            "queryRef": f"{table}.{name}"}


def visual(name, kind, x, y, w, h, roles):
    return {"$schema": BASE + "item/report/definition/visualContainer/1.0.0/schema.json",
            "name": name, "position": {"x": x, "y": y, "z": 0, "width": w, "height": h},
            "visual": {"visualType": kind, "query": {"queryState": {
                role: {"projections": fields} for role, fields in roles.items()}}}}


def build():
    write("SupplyChain.pbip", {
        "$schema": BASE + "pbip/pbipProperties/1.0.0/schema.json", "version": "1.0",
        "artifacts": [{"report": {"path": "SupplyChain.Report"}}]})
    model = "SupplyChain.SemanticModel"
    write(f"{model}/definition.pbism", {
        "$schema": BASE + "item/semanticModel/definitionProperties/1.0.0/schema.json",
        "version": "4.0", "settings": {}})
    write(f"{model}/definition/database.tmdl", "database\n\tcompatibilityLevel: 1567")
    write(f"{model}/definition/model.tmdl", "\n".join(
        ["model Model", "\tculture: en-US", "\tdefaultPowerBIDataSourceVersion: powerBI_V3", ""]
        + [f"ref table {t}" for t in TABLES]))
    write(f"{model}/definition/expressions.tmdl", "\n\n".join(
        f'expression {k} = "{v}" meta [IsParameterQuery=true, Type="Text", IsParameterQueryRequired=true]'
        for k, v in [("Server", "localhost:5432"), ("Database", "supplychain")]))
    for table, columns in TABLES.items():
        write(f"{model}/definition/tables/{table}.tmdl", tmdl_table(table, columns))

    report = "SupplyChain.Report"
    write(f"{report}/definition.pbir", {
        "$schema": BASE + "item/report/definitionProperties/2.0.0/schema.json",
        "version": "4.0", "datasetReference": {"byPath": {"path": f"../{model}"}}})
    d = f"{report}/definition"
    write(f"{d}/version.json", {
        "$schema": BASE + "item/report/definition/versionMetadata/1.0.0/schema.json",
        "version": "2.0.0"})
    write(f"{d}/report.json", {
        "$schema": BASE + "item/report/definition/report/1.0.0/schema.json",
        "layoutOptimization": "None",
        "themeCollection": {"baseTheme": {"name": "CY24SU10", "reportVersionAtImport": "5.55",
                                          "type": "SharedResources"}}})
    write(f"{d}/pages/pages.json", {
        "$schema": BASE + "item/report/definition/pagesMetadata/1.0.0/schema.json",
        "pageOrder": ["overview"], "activePageName": "overview"})
    page = f"{d}/pages/overview"
    write(f"{page}/page.json", {
        "$schema": BASE + "item/report/definition/page/1.0.0/schema.json",
        "name": "overview", "displayName": "Operations overview",
        "displayOption": "FitToPage", "width": 1280, "height": 720})
    visuals = [
        visual("lateCard", "card", 20, 20, 300, 120,
               {"Values": [field("v_open_shipments", "Late shipments", True)]}),
        visual("waitingCard", "card", 340, 20, 300, 120,
               {"Values": [field("v_cases", "Cases waiting", True)]}),
        visual("onTime", "clusteredColumnChart", 660, 20, 600, 320,
               {"Category": [field("v_supplier_performance", "supplier")],
                "Y": [field("v_supplier_performance", "On-time rate", True)]}),
        visual("shipments", "tableEx", 20, 160, 620, 180,
               {"Values": [field("v_open_shipments", c) for c in
                           ("po_number", "supplier", "sku", "qty", "eta", "days_late")]}),
        visual("cases", "tableEx", 20, 360, 1240, 170,
               {"Values": [field("v_cases", c) for c in
                           ("id", "kind", "subject", "status", "impact_usd", "plan")]}),
        visual("stock", "tableEx", 20, 540, 1240, 170,
               {"Values": [field("v_stock", c) for c in TABLES["v_stock"]]}),
    ]
    for v in visuals:
        write(f"{page}/visuals/{v['name']}/visual.json", v)


if __name__ == "__main__":
    build()
    print("Wrote", ROOT)
