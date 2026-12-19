import csv
import io
import os
from datetime import datetime

from db import get_connection, ensure_schema
from timeutil import to_ist_str, today_ist

REPORTS_DIR = os.path.join(os.path.dirname(__file__), "data", "reports")

LOG_FIELDS = [
    "vehicle_number", "vehicle_type", "slot",
    "entry_time", "exit_time", "duration_hours", "fee", "operator",
]


def _log_row_to_dict(row):
    return {
        "vehicle_number": row["vehicle_number"],
        "vehicle_type": row["vehicle_type"],
        "slot": row["slot"],
        "entry_time": to_ist_str(row["entry_time"]),
        "exit_time": to_ist_str(row["exit_time"]),
        "duration_hours": row["duration_hours"],
        "fee": float(row["fee"]),
        "operator": row["operator"],
    }


def read_log(limit=None, offset=0, vehicle_number=None):
    """Return parking_log rows, newest first.

    With limit=None (the default), returns every row - appropriate for
    a full export, but NOT for the report/summary aggregations (those
    use get_daily_report/get_all_time_summary below, which aggregate
    in SQL instead of pulling every row into Python). Pass an explicit
    limit to page through the log instead (used by the /api/log
    endpoint). vehicle_number, if given, filters to a partial,
    case-insensitive match (e.g. looking up one plate's past visits).
    """
    conn = get_connection()
    try:
        ensure_schema(conn)
        with conn.cursor() as cur:
            query = """
                SELECT vehicle_number, vehicle_type, slot, entry_time,
                       exit_time, duration_hours, fee, operator
                FROM parking_log
            """
            params = []
            if vehicle_number:
                query += " WHERE vehicle_number ILIKE %s"
                params.append(f"%{vehicle_number}%")
            query += " ORDER BY exit_time DESC"
            if limit is not None:
                query += " LIMIT %s OFFSET %s"
                params += [limit, offset]
            cur.execute(query, params)
            rows = cur.fetchall()
        return [_log_row_to_dict(row) for row in rows]
    finally:
        conn.close()


def count_log_entries(vehicle_number=None):
    conn = get_connection()
    try:
        ensure_schema(conn)
        with conn.cursor() as cur:
            if vehicle_number:
                cur.execute(
                    "SELECT COUNT(*) AS n FROM parking_log WHERE vehicle_number ILIKE %s",
                    (f"%{vehicle_number}%",),
                )
            else:
                cur.execute("SELECT COUNT(*) AS n FROM parking_log")
            return cur.fetchone()["n"]
    finally:
        conn.close()


def get_daily_report(target_date=None):
    """Revenue report for one IST calendar day, aggregated in SQL.

    Filters on (exit_time AT TIME ZONE 'Asia/Kolkata')::date rather
    than pulling every parking_log row into Python and comparing
    parsed timestamps there - that old approach both rescanned the
    whole table on every call and bucketed by server-local (UTC on
    Vercel) days, so entries near midnight IST landed on the wrong
    date.
    """
    if target_date is None:
        target_date = today_ist()
    conn = get_connection()
    try:
        ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT vehicle_type, COUNT(*) AS cnt, COALESCE(SUM(fee), 0) AS revenue
                FROM parking_log
                WHERE (exit_time AT TIME ZONE 'Asia/Kolkata')::date = %s
                GROUP BY vehicle_type
                """,
                (target_date,),
            )
            breakdown = {
                row["vehicle_type"]: {
                    "count": row["cnt"],
                    "revenue": round(float(row["revenue"]), 2),
                }
                for row in cur.fetchall()
            }

            cur.execute(
                """
                SELECT vehicle_number, vehicle_type, slot, entry_time,
                       exit_time, duration_hours, fee, operator
                FROM parking_log
                WHERE (exit_time AT TIME ZONE 'Asia/Kolkata')::date = %s
                ORDER BY exit_time DESC
                """,
                (target_date,),
            )
            transactions = [_log_row_to_dict(row) for row in cur.fetchall()]
    finally:
        conn.close()

    return {
        "date": str(target_date),
        "total_vehicles": sum(v["count"] for v in breakdown.values()),
        "total_revenue": round(sum(v["revenue"] for v in breakdown.values()), 2),
        "breakdown": breakdown,
        "transactions": transactions,
    }


def generate_daily_report(target_date=None):
    """Write a plain-text daily report to local disk.

    For local/manual use (e.g. a cron job on a host with a real
    persistent filesystem) - deliberately NOT called from the live
    API anymore. Vercel's filesystem is read-only/ephemeral per
    invocation, so a file written there during a request can never be
    read back by anyone; the /api/report endpoint now returns the
    same data as JSON, or as a downloadable CSV via ?format=csv,
    instead of writing a file nothing can reach.
    """
    os.makedirs(REPORTS_DIR, exist_ok=True)
    if target_date is None:
        target_date = today_ist()
    report = get_daily_report(target_date)

    report_path = os.path.join(REPORTS_DIR, f"report_{target_date}.txt")
    with open(report_path, "w") as f:
        f.write("=" * 50 + "\n")
        f.write("  DAILY PARKING REVENUE REPORT\n")
        f.write(f"  Date      : {target_date}\n")
        f.write(f"  Generated : {to_ist_str(datetime.now().astimezone())} IST\n")
        f.write("=" * 50 + "\n\n")
        f.write(f"Total Vehicles Served : {report['total_vehicles']}\n")
        f.write(f"Total Revenue         : Rs. {report['total_revenue']:.2f}\n\n")
        f.write("Breakdown by Vehicle Type:\n")
        f.write("-" * 35 + "\n")
        if report["breakdown"]:
            for vtype, info in sorted(report["breakdown"].items()):
                f.write(
                    f"  {vtype.capitalize():<10} : {info['count']} vehicle(s), "
                    f"Rs. {info['revenue']:.2f}\n"
                )
        else:
            f.write("  No vehicles served today.\n")
        f.write("\nTransaction Details:\n")
        f.write("-" * 35 + "\n")
        if report["transactions"]:
            f.write(f"{'#':<4}{'Vehicle No.':<18}{'Type':<8}{'Slot':<6}{'Hrs':<6}{'Fee'}\n")
            for i, r in enumerate(report["transactions"], 1):
                f.write(
                    f"{i:<4}{r['vehicle_number']:<18}{r['vehicle_type']:<8}"
                    f"{r['slot']:<6}{r['duration_hours']:<6}Rs. {r['fee']:.2f}\n"
                )
        else:
            f.write("  No transactions found for this date.\n")
        f.write("\n" + "=" * 50 + "\n")

    return report_path


def get_all_time_summary():
    """All-time totals, aggregated in SQL (GROUP BY) instead of
    pulling every parking_log row into Python to sum there."""
    conn = get_connection()
    try:
        ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT vehicle_type, COUNT(*) AS cnt, COALESCE(SUM(fee), 0) AS revenue
                FROM parking_log
                GROUP BY vehicle_type
                """
            )
            rows = cur.fetchall()
    finally:
        conn.close()

    by_type = {
        row["vehicle_type"]: {
            "count": row["cnt"],
            "revenue": round(float(row["revenue"]), 2),
        }
        for row in rows
    }
    return {
        "total_sessions": sum(v["count"] for v in by_type.values()),
        "total_revenue": round(sum(v["revenue"] for v in by_type.values()), 2),
        "by_type": by_type,
    }


def rows_to_csv(rows, fields=LOG_FIELDS):
    """Render a list of parking_log-shaped dicts as CSV text."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue()
