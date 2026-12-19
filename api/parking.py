from datetime import datetime, timezone

import psycopg2

from db import get_connection, ensure_schema
from timeutil import to_ist_str

PARKING_RATES = {"car": 30, "bike": 10, "truck": 60}

MAX_SLOT_RACE_RETRIES = 3


class VehicleAlreadyParkedError(Exception):
    """Raised when the vehicle_number already has an active session."""

    def __init__(self, vehicle_number):
        self.vehicle_number = vehicle_number
        super().__init__(f"{vehicle_number} is already parked")


class LotFullError(Exception):
    """Raised when there is no free slot for the requested vehicle."""


class UndoNotAvailableError(Exception):
    """Raised when the most recent checkout for a vehicle can no
    longer be safely undone (too old, or something has since taken
    its slot or vehicle_number)."""


UNDO_WINDOW_SECONDS = 60


def _calculate_fee(entry_time, exit_time, vehicle_type):
    delta = exit_time - entry_time
    total_seconds = delta.total_seconds()
    hours = max(1, int(total_seconds // 3600) + (1 if total_seconds % 3600 else 0))
    rate = PARKING_RATES.get(vehicle_type.lower(), 30)
    return hours, round(hours * rate, 2)


class ParkingLot:
    def __init__(self, total_slots=50):
        self.total_slots = total_slots

    def _find_free_slot(self, cur):
        cur.execute("SELECT slot FROM active_sessions")
        occupied = {row["slot"] for row in cur.fetchall()}
        for slot in range(1, self.total_slots + 1):
            if slot not in occupied:
                return slot
        return None

    def park_vehicle(self, vehicle_number, vehicle_type, operator=None):
        """Park a vehicle and return its assigned slot.

        Raises VehicleAlreadyParkedError or LotFullError instead of
        returning None, so callers can tell the two apart. A slot
        collision from a concurrent request (two requests both seeing
        the same "free" slot before either commits) is retried with a
        fresh free-slot scan rather than immediately failing - that
        collision doesn't mean the lot is actually full.

        operator is the name of the logged-in operator who performed
        this action (from the signed token - see auth.py), recorded
        for accountability. Optional so direct/internal callers (and
        existing tests) still work without it.
        """
        conn = get_connection()
        try:
            ensure_schema(conn)
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM active_sessions WHERE vehicle_number = %s",
                    (vehicle_number,),
                )
                if cur.fetchone():
                    raise VehicleAlreadyParkedError(vehicle_number)

            for _ in range(MAX_SLOT_RACE_RETRIES):
                with conn.cursor() as cur:
                    slot = self._find_free_slot(cur)
                    if slot is None:
                        raise LotFullError()

                    entry_time = datetime.now(timezone.utc)
                    try:
                        cur.execute(
                            """
                            INSERT INTO active_sessions
                                (slot, vehicle_number, vehicle_type, entry_time, operator)
                            VALUES (%s, %s, %s, %s, %s)
                            """,
                            (slot, vehicle_number, vehicle_type, entry_time, operator),
                        )
                    except psycopg2.IntegrityError as e:
                        conn.rollback()
                        constraint = getattr(e.diag, "constraint_name", "") or ""
                        if "vehicle_number" in constraint:
                            raise VehicleAlreadyParkedError(vehicle_number)
                        # Otherwise it's the slot uniqueness constraint -
                        # someone else grabbed this slot first. Loop and
                        # pick a different free slot instead of giving up.
                        continue
                conn.commit()
                return slot

            # Exhausted retries under heavy contention on the same slot.
            raise LotFullError()
        finally:
            conn.close()

    def remove_vehicle(self, vehicle_number, operator=None):
        conn = get_connection()
        try:
            ensure_schema(conn)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT slot, vehicle_type, entry_time
                    FROM active_sessions WHERE vehicle_number = %s
                    """,
                    (vehicle_number,),
                )
                found = cur.fetchone()
                if not found:
                    return None

                exit_time = datetime.now(timezone.utc)
                duration, fee = _calculate_fee(
                    found["entry_time"], exit_time, found["vehicle_type"]
                )

                cur.execute(
                    """
                    INSERT INTO parking_log
                        (vehicle_number, vehicle_type, slot, entry_time,
                         exit_time, duration_hours, fee, operator)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        vehicle_number,
                        found["vehicle_type"],
                        found["slot"],
                        found["entry_time"],
                        exit_time,
                        duration,
                        fee,
                        operator,
                    ),
                )
                cur.execute(
                    "DELETE FROM active_sessions WHERE vehicle_number = %s",
                    (vehicle_number,),
                )
            conn.commit()
            return int(found["slot"]), duration, fee
        finally:
            conn.close()

    def undo_checkout(self, vehicle_number, operator=None):
        """Reverse the most recent checkout for this vehicle, restoring
        it to active_sessions with its original entry_time and slot -
        covers the common "checked out the wrong row by mistake" case
        without a full audit/void system.

        Only allowed within UNDO_WINDOW_SECONDS of the checkout, and
        only if nothing has since taken the slot or re-parked the same
        vehicle_number; raises UndoNotAvailableError otherwise.
        operator is who's undoing it (not necessarily who checked it
        out originally), recorded on the restored session - the
        original parking operator isn't recoverable, since only the
        checkout operator is kept once a session becomes a log row.
        """
        conn = get_connection()
        try:
            ensure_schema(conn)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, slot, vehicle_type, entry_time, exit_time
                    FROM parking_log
                    WHERE vehicle_number = %s
                    ORDER BY exit_time DESC
                    LIMIT 1
                    """,
                    (vehicle_number,),
                )
                row = cur.fetchone()
                if not row:
                    raise UndoNotAvailableError(f"No checkout found for {vehicle_number}.")

                age = (datetime.now(timezone.utc) - row["exit_time"]).total_seconds()
                if age > UNDO_WINDOW_SECONDS:
                    raise UndoNotAvailableError(
                        f"Too late to undo - that checkout was {int(age)}s ago "
                        f"(undo only works within {UNDO_WINDOW_SECONDS}s)."
                    )

                cur.execute(
                    "SELECT 1 FROM active_sessions WHERE vehicle_number = %s",
                    (vehicle_number,),
                )
                if cur.fetchone():
                    raise UndoNotAvailableError(
                        f"{vehicle_number} has already been parked again - can't undo."
                    )

                cur.execute("SELECT 1 FROM active_sessions WHERE slot = %s", (row["slot"],))
                if cur.fetchone():
                    raise UndoNotAvailableError(
                        f"Slot {row['slot']} has already been reassigned - can't undo."
                    )

                try:
                    cur.execute(
                        """
                        INSERT INTO active_sessions
                            (slot, vehicle_number, vehicle_type, entry_time, operator)
                        VALUES (%s, %s, %s, %s, %s)
                        """,
                        (row["slot"], vehicle_number, row["vehicle_type"], row["entry_time"], operator),
                    )
                except psycopg2.IntegrityError:
                    conn.rollback()
                    raise UndoNotAvailableError(
                        f"{vehicle_number} or slot {row['slot']} changed just now - can't undo."
                    )
                cur.execute("DELETE FROM parking_log WHERE id = %s", (row["id"],))
            conn.commit()
            return int(row["slot"])
        finally:
            conn.close()

    def get_parked_vehicles(self):
        conn = get_connection()
        try:
            ensure_schema(conn)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT slot, vehicle_number, vehicle_type, entry_time, operator
                    FROM active_sessions ORDER BY slot
                    """
                )
                rows = cur.fetchall()
            return [
                {
                    "slot": row["slot"],
                    "vehicle_number": row["vehicle_number"],
                    "vehicle_type": row["vehicle_type"],
                    "entry_time": to_ist_str(row["entry_time"]),
                    "operator": row["operator"],
                }
                for row in rows
            ]
        finally:
            conn.close()

    def get_status(self):
        conn = get_connection()
        try:
            ensure_schema(conn)
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS n FROM active_sessions")
                occupied = cur.fetchone()["n"]
            available = self.total_slots - occupied
            pct = (occupied / self.total_slots * 100) if self.total_slots else 0
            return {
                "total": self.total_slots,
                "occupied": occupied,
                "available": available,
                "occupancy_pct": round(pct, 1),
            }
        finally:
            conn.close()
