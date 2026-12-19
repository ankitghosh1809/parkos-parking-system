import os

import psycopg2
import psycopg2.extras


def get_connection():
    """Open a new connection to the Neon Postgres database.

    Expects DATABASE_URL to be set (use the Neon *pooled* connection string
    on Vercel, since each invocation opens its own connection).
    """
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError(
            "DATABASE_URL environment variable is not set. "
            "Add it in Vercel: Project Settings -> Environment Variables, "
            "using your Neon connection string."
        )
    conn = psycopg2.connect(dsn, cursor_factory=psycopg2.extras.RealDictCursor)
    # Pin the session to UTC regardless of what the server/role default
    # is, so TIMESTAMPTZ values round-trip predictably: Python always
    # writes tz-aware UTC datetimes and always reads tz-aware UTC ones
    # back, and IST conversion happens explicitly (AT TIME ZONE) in
    # the few places that need the local calendar day.
    with conn.cursor() as cur:
        cur.execute("SET TIME ZONE 'UTC'")
    return conn


_schema_ready = False


def _column_type(cur, table, column):
    cur.execute(
        """
        SELECT data_type FROM information_schema.columns
        WHERE table_name = %s AND column_name = %s
        """,
        (table, column),
    )
    row = cur.fetchone()
    return row["data_type"] if row else None


def _migrate_naive_timestamps_to_timestamptz(cur):
    """Upgrade pre-existing TIMESTAMP columns to TIMESTAMPTZ in place.

    Only runs against a column that's still the old naive type, so
    it's a no-op (and safe to call every cold start) once a database
    has been migrated. Existing values were written by datetime.now()
    on the server - UTC in production (Vercel) - so they're
    reinterpreted as UTC rather than shifted, which is what makes this
    a type change and not a time change for already-correct data.
    """
    for table, column in (
        ("active_sessions", "entry_time"),
        ("parking_log", "entry_time"),
        ("parking_log", "exit_time"),
    ):
        if _column_type(cur, table, column) == "timestamp without time zone":
            cur.execute(
                f"""
                ALTER TABLE {table}
                ALTER COLUMN {column} TYPE TIMESTAMPTZ
                USING {column} AT TIME ZONE 'UTC'
                """
            )


def ensure_schema(conn):
    """Create the tables if they don't exist yet, and migrate older
    deployments' columns forward (naive timestamps -> TIMESTAMPTZ,
    plus the operator/rate-limiting additions below).

    Safe to call every request, but skips the round trip once this
    process has already confirmed the schema exists (serverless
    containers stay warm between invocations, so this still means the
    DDL only runs once per cold start instead of on every call).
    """
    global _schema_ready
    if _schema_ready:
        return
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS active_sessions (
                id             SERIAL PRIMARY KEY,
                slot           INTEGER NOT NULL UNIQUE,
                vehicle_number VARCHAR(20) NOT NULL UNIQUE,
                vehicle_type   VARCHAR(10) NOT NULL,
                entry_time     TIMESTAMPTZ NOT NULL,
                operator       VARCHAR(50)
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS parking_log (
                id             SERIAL PRIMARY KEY,
                vehicle_number VARCHAR(20) NOT NULL,
                vehicle_type   VARCHAR(10) NOT NULL,
                slot           INTEGER NOT NULL,
                entry_time     TIMESTAMPTZ NOT NULL,
                exit_time      TIMESTAMPTZ NOT NULL,
                duration_hours INTEGER NOT NULL,
                fee            NUMERIC(8,2) NOT NULL,
                operator       VARCHAR(50)
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS login_attempts (
                id          SERIAL PRIMARY KEY,
                ip          VARCHAR(64) NOT NULL,
                attempted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                success     BOOLEAN NOT NULL
            );
            """
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_login_attempts_ip_time "
            "ON login_attempts (ip, attempted_at)"
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS token_revocations (
                id         SERIAL PRIMARY KEY,
                revoked_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """
        )

        # Additive migrations for databases created before this column
        # existed - IF NOT EXISTS makes this safe to run every cold
        # start against an already-migrated database too.
        cur.execute("ALTER TABLE active_sessions ADD COLUMN IF NOT EXISTS operator VARCHAR(50)")
        cur.execute("ALTER TABLE parking_log ADD COLUMN IF NOT EXISTS operator VARCHAR(50)")

        _migrate_naive_timestamps_to_timestamptz(cur)
    conn.commit()
    _schema_ready = True
