import os
import sys
from datetime import date

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import auth
import db
from parking import ParkingLot, VehicleAlreadyParkedError, LotFullError, UndoNotAvailableError
from reports import (
    count_log_entries,
    generate_daily_report,
    get_all_time_summary,
    get_daily_report,
    read_log,
)

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="DATABASE_URL not set - point it at a scratch Postgres/Neon branch to run these tests",
)


@pytest.fixture(autouse=True)
def clean_tables():
    conn = db.get_connection()
    db.ensure_schema(conn)
    with conn.cursor() as cur:
        cur.execute(
            "TRUNCATE active_sessions, parking_log, login_attempts, "
            "token_revocations RESTART IDENTITY"
        )
    conn.commit()
    conn.close()
    yield


class TestParking:
    def test_park_success(self):
        lot = ParkingLot(10)
        assert lot.park_vehicle("WB-01-AB-1234", "car") == 1

    def test_duplicate_blocked(self):
        lot = ParkingLot(10)
        lot.park_vehicle("WB-01-AB-1234", "car")
        with pytest.raises(VehicleAlreadyParkedError):
            lot.park_vehicle("WB-01-AB-1234", "car")

    def test_lot_full(self):
        lot = ParkingLot(2)
        lot.park_vehicle("WB-01-AB-0001", "car")
        lot.park_vehicle("WB-01-AB-0002", "car")
        with pytest.raises(LotFullError):
            lot.park_vehicle("WB-01-AB-0003", "car")

    def test_duplicate_and_full_are_distinguishable(self):
        """The two failure modes used to both just return None - make
        sure a caller can actually tell them apart now."""
        lot = ParkingLot(1)
        lot.park_vehicle("WB-01-AB-0001", "car")
        with pytest.raises(VehicleAlreadyParkedError):
            lot.park_vehicle("WB-01-AB-0001", "bike")
        with pytest.raises(LotFullError):
            lot.park_vehicle("WB-01-AB-9999", "bike")

    def test_sequential_slots(self):
        lot = ParkingLot(10)
        assert lot.park_vehicle("WB-01-AB-0001", "car") == 1
        assert lot.park_vehicle("WB-01-AB-0002", "bike") == 2

    def test_remove_unknown(self):
        assert ParkingLot().remove_vehicle("XX-00-ZZ-9999") is None

    def test_remove_frees_slot(self):
        lot = ParkingLot(1)
        lot.park_vehicle("WB-01-AB-1234", "car")
        lot.remove_vehicle("WB-01-AB-1234")
        assert lot.park_vehicle("WB-01-AB-9999", "bike") == 1

    def test_fee_positive(self):
        lot = ParkingLot(10)
        lot.park_vehicle("WB-01-AB-1234", "car")
        _, _, fee = lot.remove_vehicle("WB-01-AB-1234")
        assert fee >= 0

    def test_status(self):
        lot = ParkingLot(10)
        lot.park_vehicle("WB-01-AB-0001", "car")
        s = lot.get_status()
        assert s["occupied"] == 1 and s["available"] == 9


class TestReports:
    def test_report_created(self):
        assert os.path.exists(generate_daily_report())

    def test_summary_structure(self):
        s = get_all_time_summary()
        assert "total_sessions" in s and "total_revenue" in s


class TestPagination:
    def _log_n_sessions(self, n):
        lot = ParkingLot(n)
        for i in range(n):
            plate = f"WB-01-AB-{i:04d}"
            lot.park_vehicle(plate, "car")
            lot.remove_vehicle(plate)

    def test_count_matches_inserted_rows(self):
        self._log_n_sessions(5)
        assert count_log_entries() == 5

    def test_limit_caps_results(self):
        self._log_n_sessions(5)
        assert len(read_log(limit=2)) == 2

    def test_offset_skips_results(self):
        self._log_n_sessions(5)
        page_1 = read_log(limit=2, offset=0)
        page_2 = read_log(limit=2, offset=2)
        assert page_1 != page_2

    def test_no_limit_returns_everything(self):
        self._log_n_sessions(5)
        assert len(read_log()) == 5


class TestOperatorTracking:
    def test_operator_recorded_on_park_and_checkout(self):
        lot = ParkingLot(5)
        lot.park_vehicle("WB-01-AB-1234", "car", operator="Asha")
        assert lot.get_parked_vehicles()[0]["operator"] == "Asha"

        lot.remove_vehicle("WB-01-AB-1234", operator="Rahim")
        assert read_log()[0]["operator"] == "Rahim"

    def test_operator_optional(self):
        """Direct/internal callers that don't pass operator= still work."""
        lot = ParkingLot(5)
        lot.park_vehicle("WB-01-AB-9999", "car")
        lot.remove_vehicle("WB-01-AB-9999")
        assert read_log()[0]["operator"] is None


class TestIstDayBoundary:
    def test_near_midnight_ist_buckets_to_correct_day(self):
        """19:00 UTC on day N is 00:30 IST on day N+1 - the report for
        day N+1 (IST) must include it, and the report for day N (IST)
        must not. This is the exact bug the TIMESTAMPTZ + AT TIME ZONE
        'Asia/Kolkata' rewrite fixes: naive server-local timestamps
        used to misattribute transactions like this to the wrong day.
        """
        conn = db.get_connection()
        db.ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO parking_log
                    (vehicle_number, vehicle_type, slot, entry_time,
                     exit_time, duration_hours, fee, operator)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    "WB-01-AB-1234", "car", 1,
                    "2026-12-16 18:00:00+00", "2026-12-16 19:00:00+00",
                    1.0, 20.0, "Asha",
                ),
            )
        conn.commit()
        conn.close()

        assert get_daily_report(date(2026, 12, 17))["total_vehicles"] == 1
        assert get_daily_report(date(2026, 12, 16))["total_vehicles"] == 0


class TestUndoCheckout:
    def test_undo_restores_active_session(self):
        lot = ParkingLot(5)
        slot = lot.park_vehicle("WB-01-UNDO-01", "car", operator="Asha")
        lot.remove_vehicle("WB-01-UNDO-01", operator="Rahim")
        assert lot.get_parked_vehicles() == []

        restored_slot = lot.undo_checkout("WB-01-UNDO-01", operator="Rahim")
        assert restored_slot == slot
        parked = lot.get_parked_vehicles()
        assert len(parked) == 1
        assert parked[0]["vehicle_number"] == "WB-01-UNDO-01"
        assert read_log() == []  # the log row was removed, not just the session restored

    def test_undo_fails_if_nothing_to_undo(self):
        lot = ParkingLot(5)
        with pytest.raises(UndoNotAvailableError):
            lot.undo_checkout("WB-01-NEVER-01")

    def test_undo_fails_if_too_old(self):
        lot = ParkingLot(5)
        lot.park_vehicle("WB-01-OLD-01", "car")
        lot.remove_vehicle("WB-01-OLD-01")
        conn = db.get_connection()
        db.ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE parking_log SET exit_time = now() - interval '2 minutes' "
                "WHERE vehicle_number = %s",
                ("WB-01-OLD-01",),
            )
        conn.commit()
        conn.close()
        with pytest.raises(UndoNotAvailableError):
            lot.undo_checkout("WB-01-OLD-01")

    def test_undo_fails_if_vehicle_reparked(self):
        lot = ParkingLot(5)
        lot.park_vehicle("WB-01-RE-01", "car")
        lot.remove_vehicle("WB-01-RE-01")
        lot.park_vehicle("WB-01-RE-01", "car")  # parked again before anyone hit undo
        with pytest.raises(UndoNotAvailableError):
            lot.undo_checkout("WB-01-RE-01")

    def test_undo_fails_if_slot_reassigned(self):
        lot = ParkingLot(1)  # one slot, so the only free slot gets reused immediately
        lot.park_vehicle("WB-01-A-01", "car")
        lot.remove_vehicle("WB-01-A-01")
        lot.park_vehicle("WB-01-B-01", "car")  # takes the now-free (only) slot
        with pytest.raises(UndoNotAvailableError):
            lot.undo_checkout("WB-01-A-01")


class TestLogSearch:
    def _log_one(self, vehicle_number):
        lot = ParkingLot(5)
        lot.park_vehicle(vehicle_number, "car")
        lot.remove_vehicle(vehicle_number)

    def test_filters_by_partial_vehicle_number(self):
        self._log_one("WB-01-FIND-01")
        self._log_one("MH-02-OTHER-02")
        results = read_log(vehicle_number="FIND")
        assert len(results) == 1
        assert results[0]["vehicle_number"] == "WB-01-FIND-01"
        assert count_log_entries(vehicle_number="FIND") == 1

    def test_no_filter_returns_everything(self):
        self._log_one("WB-01-A-01")
        self._log_one("WB-01-B-01")
        assert len(read_log()) == 2
        assert count_log_entries() == 2


class TestTokenRevocation:
    def test_valid_token_verifies(self):
        token = auth.create_token()
        assert auth.verify_token(token) is True

    def test_revoke_all_invalidates_a_previously_issued_token(self):
        token = auth.create_token()
        assert auth.verify_token(token) is True
        auth.revoke_all_tokens()
        assert auth.verify_token(token) is False

    def test_token_issued_after_revocation_is_unaffected(self):
        auth.revoke_all_tokens()
        token = auth.create_token()
        assert auth.verify_token(token) is True

    def test_revocation_check_fails_open_if_db_unreachable(self, monkeypatch):
        """A DB hiccup must not take down every authenticated action -
        same tradeoff as the login rate limiter, and for the same
        reason (see auth._revoked_since)."""
        token = auth.create_token()
        auth.revoke_all_tokens()
        assert auth.verify_token(token) is False  # sanity check: really revoked

        def _boom():
            raise RuntimeError("db unreachable")

        monkeypatch.setattr(auth, "get_connection", _boom)
        assert auth.verify_token(token) is True  # fails open, not closed


class TestLoginRateLimiting:
    def test_not_limited_before_threshold(self):
        for _ in range(auth.MAX_FAILED_LOGIN_ATTEMPTS - 1):
            auth.record_login_attempt("1.2.3.4", success=False)
        assert auth.is_login_rate_limited("1.2.3.4") is False

    def test_limited_after_threshold(self):
        for _ in range(auth.MAX_FAILED_LOGIN_ATTEMPTS):
            auth.record_login_attempt("1.2.3.4", success=False)
        assert auth.is_login_rate_limited("1.2.3.4") is True

    def test_successful_attempts_dont_count_against_limit(self):
        for _ in range(auth.MAX_FAILED_LOGIN_ATTEMPTS):
            auth.record_login_attempt("1.2.3.4", success=True)
        assert auth.is_login_rate_limited("1.2.3.4") is False

    def test_limit_is_per_ip(self):
        for _ in range(auth.MAX_FAILED_LOGIN_ATTEMPTS):
            auth.record_login_attempt("1.2.3.4", success=False)
        assert auth.is_login_rate_limited("5.6.7.8") is False
