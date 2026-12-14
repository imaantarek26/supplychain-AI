CREATE OR REPLACE VIEW v_open_shipments AS
SELECT p.po_number, s.name AS supplier, l.sku, l.qty, l.qty * l.unit_price AS value_usd,
       h.promised_date, h.eta, GREATEST(h.eta - h.promised_date, 0) AS days_late
FROM purchase_orders p
JOIN po_lines l ON l.po_number = p.po_number
JOIN shipments h ON h.po_number = p.po_number
JOIN suppliers s ON s.id = p.supplier_id
WHERE p.status = 'open';

CREATE OR REPLACE VIEW v_supplier_performance AS
SELECT s.name AS supplier, d.day, d.days_late, d.price_change_pct,
       CASE WHEN d.days_late = 0 THEN 1 ELSE 0 END AS on_time
FROM delivery_history d JOIN suppliers s ON s.id = d.supplier_id;

CREATE OR REPLACE VIEW v_cases AS
SELECT id, kind, subject, status, decided_by, created_at,
       json_array_length(report->'affected') AS affected_lines,
       (report->'recommended'->>'total_impact')::float AS impact_usd,
       report->'recommended'->>'label' AS plan
FROM cases;

CREATE OR REPLACE VIEW v_stock AS
SELECT p.sku, p.name, p.on_hand, p.safety_stock,
       COALESCE(SUM(l.qty) FILTER (WHERE o.status = 'open'), 0)::bigint AS on_order
FROM products p
LEFT JOIN po_lines l ON l.sku = p.sku
LEFT JOIN purchase_orders o ON o.po_number = l.po_number
GROUP BY p.sku, p.name, p.on_hand, p.safety_stock;
