"""History scan helpers: alerts dated when the order happened, and per-week cashier counts."""

from datetime import datetime, timedelta, timezone

import duckdb
import numpy as np
import pandas as pd

from app.schemas.database import init_schema
from app.services import anomaly_engine as ae


def _alert(order_id: str, occurred_at=None, location_id=np.int64(1)) -> ae.Alert:
    return ae.Alert(
        kind="sale", dedup_key=f"sale:{order_id}:x", order_id=order_id, amount=100.0, score=0.0,
        findings=[ae.Finding("x", "Medium", "reason")], segment="Store", cashier_id="1001",
        location_id=location_id, location_name="Antipolo Store Branch", occurred_at=occurred_at,
    )


def test_save_alerts_dates_history_alerts_by_when_they_happened():
    conn = duckdb.connect(":memory:")
    init_schema(conn)
    ae.ensure_alert_columns(conn)
    now = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
    happened = datetime(2026, 5, 8, 4, 37, tzinfo=timezone.utc)

    saved = ae.save_alerts(conn, [_alert("ORD-1", happened), _alert("ORD-2")], now)

    rows = dict(conn.execute("SELECT order_id, detected_at FROM anomaly_alerts").fetchall())
    assert rows["ORD-1"] == happened.replace(tzinfo=None)
    assert rows["ORD-2"] == now.replace(tzinfo=None)          # live alerts keep the scan time
    assert saved[0]["location_id"] == 1 and isinstance(saved[0]["location_id"], int)
    # Same dedup key again: nothing new is saved.
    assert ae.save_alerts(conn, [_alert("ORD-1", happened)], now) == []


def test_activity_window_counts_only_requests_inside_the_window():
    t0 = datetime(2026, 6, 1, 10, 0)
    orders = pd.DataFrame({
        "cashier_id": ["1001", "1001", "1001", "1005"],
        "location_id": [1, 1, 1, 1],
        "order_source": ["POS", "POS", "POS", "POS"],
        "created_local": [t0, t0 + timedelta(days=1), t0 + timedelta(days=40), t0],
    })
    voids = pd.DataFrame({
        "person_id": ["1001", "1001"], "location_id": [1, 1], "order_id": [7, 8],
        "amount": [199.0, 310.0], "order_number": ["ORD-A", "ORD-B"],
        "location_name": ["Antipolo Store Branch"] * 2,
        "created_local": [t0 + timedelta(days=2), t0 + timedelta(days=45)],
    })
    refunds = pd.DataFrame(columns=["person_id", "location_id", "order_id", "amount", "order_number",
                                    "location_name", "created_local"])

    activity = ae._activity_window(orders, voids, refunds, t0 - timedelta(hours=1), t0 + timedelta(days=30))

    sales = activity["sales"].set_index("person_id")["count"].to_dict()
    assert sales == {"1001": 2, "1005": 1}
    assert activity["voids"]["count"].tolist() == [1]
    assert activity["voids"]["amount"].tolist() == [199.0]
    assert activity["refunds"].empty


def test_request_history_scan_sets_the_flag():
    ae._history_scan_pending = False
    ae.request_history_scan()
    assert ae._history_scan_pending is True
