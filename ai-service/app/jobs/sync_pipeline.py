"""
US-PROBE-007: Batch data pipeline — PostgreSQL → DuckDB.
Reads new sales transactions from the legacy POS database and writes them
into the DuckDB OLAP database every 10 minutes.

Key behaviors:
- READ-ONLY connection to legacy PostgreSQL (pos_db)
- Pagination: fetches 5,000 rows per batch to prevent OOM
- Watermark-based incremental sync using last_sync_timestamp stored in Redis
- Upsert logic to handle duplicates gracefully
- Denormalizes Order + OrderItem + Product + Variation + Location into flat rows
"""

import uuid
import structlog
import psycopg2
import psycopg2.extras
import pandas as pd
from datetime import datetime, timezone
from time import perf_counter

from app.config.settings import get_settings
from app.services.database import get_duckdb, get_redis

logger = structlog.get_logger()

BATCH_SIZE = 5000
WATERMARK_KEY = "pos_probe:last_sync_timestamp"

# Bump when the synced row format changes; a new version re-syncs everything once.
# v2: Philippine-time dates, only real sales (paid, part-paid or completed).
# v3: real Senior/PWD discount amounts; refunds valued at the price actually paid.
# v4: one full re-sync to pick up sales history loaded with its original (older) dates.
SYNC_VERSION = "4"
SYNC_VERSION_KEY = "pos_probe:sync_version"

# A sale, as the POS counts one (same rule as the demand forecast and api-pos DashboardService).
from app.services.forecast_engine import SALE_FILTER  # noqa: E402


def _get_watermark() -> str:
    """Get the last sync timestamp from Redis. Returns epoch if no prior sync."""
    try:
        redis_client = get_redis()
        watermark = redis_client.get(WATERMARK_KEY)
        if watermark:
            return watermark
    except Exception as e:
        logger.warning("redis_watermark_read_failed", error=str(e))

    # Default: sync everything from the beginning of time
    return "2000-01-01T00:00:00+00:00"


def _set_watermark(timestamp: str) -> None:
    """Save the last sync timestamp to Redis after successful insertion."""
    try:
        redis_client = get_redis()
        redis_client.set(WATERMARK_KEY, timestamp)
    except Exception as e:
        logger.warning("redis_watermark_write_failed", error=str(e))


def _fetch_batch(cursor, watermark: str, offset: int) -> list[dict]:
    """
    Fetch a batch of denormalized sales data from the legacy PostgreSQL.
    Joins Orders + OrderItems + ProductVariations + Products + Locations.
    """
    query = """
        SELECT
            CONCAT(oi."ItemId", '-', o."OrderId")   AS transaction_id,
            o."OrderId"::TEXT                       AS order_id,
            o."OrderSource"                         AS order_source,
            o."LocationId"                          AS location_id,
            l."LocationName"                        AS location_name,
            p."ProductId"                           AS product_id,
            p."ProductName"                         AS product_name,
            pv."VariationId"                        AS variation_id,
            pv."VariationName"                      AS variation_name,
            oi."Quantity"                           AS quantity,
            oi."UnitPrice"                          AS unit_price,
            oi."Subtotal"                           AS total_amount,
            CASE
                WHEN o."SeniorPwdId" IS NOT NULL AND o."SeniorPwdId" != '' THEN 'Senior/PWD'
                ELSE NULL
            END                                     AS discount_type,
            CASE
                WHEN o."SeniorPwdId" IS NOT NULL AND o."SeniorPwdId" != ''
                -- The POS sells the line at price / 1.12 x 0.80 and stores that as Subtotal,
                -- so the discount given is the regular price minus Subtotal = 0.40 x Subtotal.
                THEN ROUND(oi."Subtotal" * 0.40, 2)
                ELSE 0
            END                                     AS discount_amount,
            FALSE                                   AS is_refund,
            NULL                                    AS refund_reason,
            o."SubmittedBy"::TEXT                   AS cashier_id,
            NULL                                    AS cashier_name,
            o."CustomerId"::TEXT                    AS customer_id,
            -- Philippine time, so daily totals and hours match the business day
            (o."CreatedAt" AT TIME ZONE 'Asia/Manila') AS transaction_date,
            NOW()                                   AS synced_at
        FROM "Orders" o
        INNER JOIN "OrderItems" oi ON oi."OrderId" = o."OrderId"
        INNER JOIN "ProductVariations" pv ON pv."VariationId" = oi."VariationId"
        INNER JOIN "Products" p ON p."ProductId" = pv."ProductId"
        LEFT JOIN "Locations" l ON l."LocationId" = o."LocationId"
        WHERE o."UpdatedAt" > %(watermark)s
          AND {SALE_FILTER}
        ORDER BY o."UpdatedAt" ASC
        LIMIT %(limit)s OFFSET %(offset)s
    """.replace("{SALE_FILTER}", SALE_FILTER)

    cursor.execute(query, {
        "watermark": watermark,
        "limit": BATCH_SIZE,
        "offset": offset,
    })

    columns = [desc[0] for desc in cursor.description]
    rows = cursor.fetchall()
    return [dict(zip(columns, row)) for row in rows]


def _reconcile(cursor) -> int:
    """
    Remove analytics rows that no longer match a POS sale line: orders later voided, cancelled
    or rejected, refunds no longer approved, and rows with no POS line at all (old synthetic
    "SYN-" rows, whose order numbers 1, 2, 3… overlap real ones, so lines are matched exactly).
    Skipped when the POS returns no sales, so a wrong or empty database can't wipe the analytics.
    """
    cursor.execute(f'''
        SELECT CONCAT(oi."ItemId", '-', o."OrderId")
        FROM "Orders" o JOIN "OrderItems" oi ON oi."OrderId" = o."OrderId"
        WHERE {SALE_FILTER}
    ''')
    sale_ids = [r[0] for r in cursor.fetchall()]
    if not sale_ids:
        return 0
    cursor.execute("""SELECT CONCAT('REF-', "RefundRequestId") FROM "RefundRequests" WHERE "Status" = 'Approved'""")
    refund_ids = [r[0] for r in cursor.fetchall()]

    conn = get_duckdb()
    before = conn.execute("SELECT COUNT(*) FROM sales_transactions").fetchone()[0]
    # Plain object columns: DuckDB here can't read pandas' newer 'str' dtype (same as the upsert).
    conn.register("_sale_ids", pd.DataFrame({"transaction_id": pd.Series(sale_ids, dtype="object")}))
    conn.register("_refund_ids", pd.DataFrame({"transaction_id": pd.Series(refund_ids or ["__none__"], dtype="object")}))
    try:
        conn.execute("""
            DELETE FROM sales_transactions
            WHERE (is_refund = FALSE AND transaction_id NOT IN (SELECT transaction_id FROM _sale_ids))
               OR (is_refund = TRUE AND transaction_id NOT IN (SELECT transaction_id FROM _refund_ids))
        """)
    finally:
        conn.unregister("_sale_ids")
        conn.unregister("_refund_ids")
    return before - conn.execute("SELECT COUNT(*) FROM sales_transactions").fetchone()[0]


def _fetch_refund_batch(cursor, watermark: str, offset: int) -> list[dict]:
    """
    Fetch approved refunds as negative transactions for the analytics DB.
    """
    query = """
        SELECT
            CONCAT('REF-', rr."RefundRequestId")    AS transaction_id,
            rr."OrderId"::TEXT                      AS order_id,
            'POS'                                   AS order_source,
            rr."LocationId"                         AS location_id,
            l."LocationName"                        AS location_name,
            p."ProductId"                           AS product_id,
            p."ProductName"                         AS product_name,
            pv."VariationId"                        AS variation_id,
            pv."VariationName"                      AS variation_name,
            rr."QuantityToReturn"                   AS quantity,
            oi."UnitPrice"                          AS unit_price,
            ROUND(rr."QuantityToReturn" * oi."UnitPrice", 2) AS total_amount,
            NULL                                    AS discount_type,
            0                                       AS discount_amount,
            TRUE                                    AS is_refund,
            rr."Reason"                             AS refund_reason,
            rr."RequestedBy"::TEXT                  AS cashier_id,
            NULL                                    AS cashier_name,
            NULL                                    AS customer_id,
            (rr."ApprovedAt" AT TIME ZONE 'Asia/Manila') AS transaction_date,
            NOW()                                   AS synced_at
        FROM "RefundRequests" rr
        INNER JOIN "ProductVariations" pv ON pv."VariationId" = rr."VariationId"
        INNER JOIN "Products" p ON p."ProductId" = pv."ProductId"
        LEFT JOIN "Locations" l ON l."LocationId" = rr."LocationId"
        -- The price the customer actually paid for this item on that order.
        INNER JOIN LATERAL (
            SELECT "UnitPrice" FROM "OrderItems"
            WHERE "OrderId" = rr."OrderId" AND "VariationId" = rr."VariationId"
            LIMIT 1
        ) oi ON TRUE
        WHERE rr."Status" = 'Approved'
          AND rr."ApprovedAt" > %(watermark)s
        ORDER BY rr."ApprovedAt" ASC
        LIMIT %(limit)s OFFSET %(offset)s
    """

    cursor.execute(query, {
        "watermark": watermark,
        "limit": BATCH_SIZE,
        "offset": offset,
    })

    columns = [desc[0] for desc in cursor.description]
    rows = cursor.fetchall()
    return [dict(zip(columns, row)) for row in rows]


def _upsert_to_duckdb(df: pd.DataFrame) -> int:
    """
    Upsert rows into DuckDB sales_transactions.
    Uses INSERT OR REPLACE to handle duplicate transaction_ids.
    """
    if df.empty:
        return 0

    # Ensure proper column types for DuckDB compatibility
    str_cols = [
        "transaction_id", "order_id", "order_source", "location_name",
        "product_name", "variation_name", "discount_type", "refund_reason",
        "cashier_id", "cashier_name", "customer_id",
    ]
    for col in str_cols:
        if col in df.columns:
            df[col] = df[col].astype("object").where(df[col].notna(), None)

    numeric_cols = ["unit_price", "total_amount", "discount_amount"]
    for col in numeric_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0)

    int_cols = ["location_id", "product_id", "variation_id", "quantity"]
    for col in int_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").astype("Int64")

    if "is_refund" in df.columns:
        df["is_refund"] = df["is_refund"].astype(bool)

    if "transaction_date" in df.columns:
        df["transaction_date"] = pd.to_datetime(df["transaction_date"], errors="coerce")

    if "synced_at" in df.columns:
        df["synced_at"] = pd.to_datetime(df["synced_at"], errors="coerce")

    conn = get_duckdb()

    # Register the DataFrame as a temporary view
    conn.register("_sync_batch", df)

    conn.execute("""
        INSERT OR REPLACE INTO sales_transactions
        SELECT * FROM _sync_batch
    """)

    conn.unregister("_sync_batch")
    return len(df)


async def run_sync_pipeline() -> dict:
    """
    Execute the full sync pipeline.
    Returns sync statistics for logging and the manual force-sync endpoint.
    """
    settings = get_settings()
    start_time = perf_counter()
    total_rows = 0
    batch_count = 0

    watermark = _get_watermark()
    new_watermark = datetime.now(timezone.utc).isoformat()

    # Re-sync everything (rows are upserted) when the row format changed since the last sync, or
    # when DuckDB is empty: it lives on Render's ephemeral disk, so every deploy or restart starts
    # it empty while the Redis watermark survives, and older sales would otherwise never return.
    resync = False
    try:
        if get_redis().get(SYNC_VERSION_KEY) != SYNC_VERSION:
            watermark, resync = "2000-01-01T00:00:00+00:00", True
    except Exception as e:
        logger.warning("sync_version_check_failed", error=str(e))
    try:
        if not resync and get_duckdb().execute("SELECT COUNT(*) FROM sales_transactions").fetchone()[0] == 0:
            watermark, resync = "2000-01-01T00:00:00+00:00", True
    except Exception as e:
        logger.warning("duckdb_empty_check_failed", error=str(e))

    logger.info("sync_pipeline_started", watermark=watermark)

    try:
        # Connect to legacy PostgreSQL (READ-ONLY)
        pg_conn = psycopg2.connect(settings.postgres_dsn)
        pg_conn.set_session(readonly=True)
        cursor = pg_conn.cursor()

        # ── Sync Orders + OrderItems ──
        offset = 0
        while True:
            batch = _fetch_batch(cursor, watermark, offset)
            if not batch:
                break

            df = pd.DataFrame(batch)
            rows_inserted = _upsert_to_duckdb(df)
            total_rows += rows_inserted
            batch_count += 1
            offset += BATCH_SIZE

            logger.debug("sync_batch_processed", batch=batch_count, rows=rows_inserted, type="orders")

        # ── Sync Approved Refunds ──
        offset = 0
        while True:
            batch = _fetch_refund_batch(cursor, watermark, offset)
            if not batch:
                break

            df = pd.DataFrame(batch)
            rows_inserted = _upsert_to_duckdb(df)
            total_rows += rows_inserted
            batch_count += 1
            offset += BATCH_SIZE

            logger.debug("sync_batch_processed", batch=batch_count, rows=rows_inserted, type="refunds")

        # ── Drop rows that are no longer sales (voided/cancelled later, or not in the POS) ──
        reconcile = {"rows_removed": 0, "error": None}
        try:
            reconcile["rows_removed"] = _reconcile(cursor)
            if reconcile["rows_removed"]:
                logger.info("sync_reconcile_removed_rows", rows=reconcile["rows_removed"])
        except Exception as e:
            reconcile["error"] = f"{type(e).__name__}: {e}"
            logger.warning("sync_reconcile_failed", error=reconcile["error"])

        cursor.close()

        # ── Anomaly check on orders and refunds saved since the last scan ──
        # Runs on the same read-only connection; a failure here never fails the sync.
        new_alerts: list[dict] = []
        try:
            from app.services.anomaly_engine import scan_for_anomalies
            new_alerts = scan_for_anomalies(pg_conn, get_duckdb(), get_redis())
        except Exception as e:
            logger.error("anomaly_scan_failed", error=str(e))

        pg_conn.close()

        if new_alerts:
            try:
                from app.routers.alerts import broadcast_alert
                for alert in new_alerts:
                    await broadcast_alert(alert)
            except Exception as e:
                logger.warning("anomaly_broadcast_failed", error=str(e))

        # Only update watermark AFTER successful insertion (exactly-once semantics)
        _set_watermark(new_watermark)
        if resync:
            try:
                get_redis().set(SYNC_VERSION_KEY, SYNC_VERSION)
            except Exception as e:
                logger.warning("sync_version_write_failed", error=str(e))

        duration = perf_counter() - start_time

        logger.info(
            "sync_pipeline_completed",
            total_rows=total_rows,
            batch_count=batch_count,
            duration_seconds=round(duration, 2),
        )

        return {
            "total_rows_synced": total_rows,
            "batch_count": batch_count,
            "sync_duration_seconds": round(duration, 2),
            "last_sync_timestamp": new_watermark,
            "anomaly_alerts_raised": len(new_alerts),
            "stale_rows_removed": reconcile["rows_removed"],
            "cleanup_error": reconcile["error"],
        }

    except psycopg2.OperationalError as e:
        duration = perf_counter() - start_time
        logger.error("sync_pipeline_pg_connection_failed", error=str(e), duration=round(duration, 2))
        return {
            "total_rows_synced": 0,
            "batch_count": 0,
            "sync_duration_seconds": round(duration, 2),
            "last_sync_timestamp": watermark,
            "error": f"PostgreSQL connection failed: {str(e)}",
        }
    except Exception as e:
        duration = perf_counter() - start_time
        logger.error("sync_pipeline_failed", error=str(e), duration=round(duration, 2))
        return {
            "total_rows_synced": total_rows,
            "batch_count": batch_count,
            "sync_duration_seconds": round(duration, 2),
            "last_sync_timestamp": watermark,
            "error": str(e),
        }
