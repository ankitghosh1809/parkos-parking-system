import io
import os
import re
import sys
from typing import Optional
from urllib.parse import urlencode

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import qrcode
import qrcode.image.svg
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator
from datetime import date

from db import get_connection
from auth import (
    check_password,
    create_token,
    is_login_rate_limited,
    record_login_attempt,
    require_auth,
    revoke_all_tokens,
)
from parking import ParkingLot, VehicleAlreadyParkedError, LotFullError, UndoNotAvailableError
from reports import (
    count_log_entries,
    get_all_time_summary,
    get_daily_report,
    read_log,
    rows_to_csv,
)

app = FastAPI(
    title="Parking Management API",
    description="REST API for the Vehicle Parking Management System",
    version="1.0.0",
)

# Same-origin in production (frontend and API are served from the same
# Vercel deployment - see vercel.json), so this only matters for local
# dev against a separately-served frontend. Configure ALLOWED_ORIGINS
# as a comma-separated list if you need to call the API from elsewhere.
_allowed_origins = os.environ.get(
    "ALLOWED_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000"
).split(",")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in _allowed_origins if o.strip()],
    allow_credentials=False,  # auth uses a Bearer token, not cookies
    allow_methods=["*"],
    allow_headers=["*"],
)

lot = ParkingLot(total_slots=50)

VEHICLE_NUMBER_PATTERN = re.compile(r"^[A-Z0-9\- ]{1,20}$")


def _client_ip(request: Request) -> str:
    """Best-effort caller IP for login rate limiting. Vercel (and most
    proxies/CDNs) put the real client IP first in X-Forwarded-For;
    request.client.host is the fallback for local/direct runs."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _upi_payment(amount: float, vehicle_number: str):
    """UPI deep link + QR code (as inline SVG) for collecting the fee,
    or (None, None) if no UPI_VPA is configured. Not a real payment
    gateway integration - just the same link/QR a shop would hand you,
    generated server-side so the frontend stays dumb. SVG (not the
    default PNG factory) so no Pillow dependency is needed and the
    markup can be inlined straight into the page.
    """
    vpa = os.environ.get("UPI_VPA")
    if not vpa:
        return None, None
    params = {
        "pa": vpa,
        "pn": os.environ.get("UPI_PAYEE_NAME", "ParkOS"),
        "am": f"{amount:.2f}",
        "cu": "INR",
        "tn": f"Parking fee {vehicle_number}",
    }
    upi_link = "upi://pay?" + urlencode(params)
    img = qrcode.make(upi_link, image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    return upi_link, buf.getvalue().decode()


# ── request/response models ────────────────────────────────

class ParkRequest(BaseModel):
    vehicle_number: str
    vehicle_type: str

    @field_validator("vehicle_type")
    @classmethod
    def validate_type(cls, v):
        allowed = {"car", "bike", "truck"}
        if v.lower() not in allowed:
            raise ValueError(f"vehicle_type must be one of: {', '.join(allowed)}")
        return v.lower()

    @field_validator("vehicle_number")
    @classmethod
    def validate_number(cls, v):
        v = v.strip().upper()
        if not v:
            raise ValueError("vehicle_number cannot be empty")
        if not VEHICLE_NUMBER_PATTERN.match(v):
            raise ValueError(
                "vehicle_number may only contain letters, numbers, "
                "hyphens, and spaces (max 20 characters)"
            )
        return v


class LoginRequest(BaseModel):
    password: str
    operator: Optional[str] = None


# ── auth ───────────────────────────────────────────────────

@app.post("/api/login", summary="Operator login")
def login(body: LoginRequest, request: Request):
    """Exchanges the shared operator password for a bearer token.

    Rate-limited per IP to slow down brute-forcing the single shared
    password: too many recent failures from the same IP get a 429
    instead of a password check. Fails open (skips the rate-limit
    check/log instead of erroring) if the attempt log can't be
    reached - a DB hiccup shouldn't be able to lock every operator
    out of logging in.
    """
    ip = _client_ip(request)
    try:
        limited = is_login_rate_limited(ip)
    except Exception:
        limited = False
    if limited:
        raise HTTPException(
            status_code=429,
            detail="Too many failed login attempts. Please wait and try again.",
        )
    ok = check_password(body.password)
    try:
        record_login_attempt(ip, success=ok)
    except Exception:
        pass
    if not ok:
        raise HTTPException(status_code=401, detail="Incorrect password.")
    return {"token": create_token(body.operator)}


@app.post("/api/logout-all", summary="Revoke all active sessions")
def logout_all(operator: str = Depends(require_auth)):
    """Immediately invalidates every outstanding operator token - for a
    lost/stolen device, since there's no way to revoke just one
    session (see auth.revoke_all_tokens). Logs out everyone, including
    whoever calls this; requires a currently-valid login so it can't
    be used to lock out operators by an anonymous caller.
    """
    revoke_all_tokens()
    return {"message": "All sessions revoked. Everyone (including you) will need to log in again."}


# ── routes ─────────────────────────────────────────────────

@app.get("/api/health", summary="Health check")
def health():
    """Confirms the API can actually reach the database - for uptime
    monitoring, not for the frontend. Returns 503 instead of raising,
    since a failed health check is an expected, well-formed response,
    not a server error."""
    try:
        conn = get_connection()
        conn.close()
        return {"status": "ok"}
    except Exception as e:
        return JSONResponse(status_code=503, content={"status": "error", "detail": str(e)})


@app.get("/api/status", summary="Get lot status")
def get_status():
    """Returns total, occupied, and available slot counts."""
    return lot.get_status()


@app.get("/api/vehicles", summary="List parked vehicles")
def list_vehicles():
    """Returns all currently parked vehicles."""
    return {"vehicles": lot.get_parked_vehicles()}


@app.post("/api/park", summary="Park a vehicle")
def park_vehicle(body: ParkRequest, operator: str = Depends(require_auth)):
    """Parks a vehicle and returns the assigned slot. Requires operator login."""
    try:
        slot = lot.park_vehicle(body.vehicle_number, body.vehicle_type, operator=operator)
    except VehicleAlreadyParkedError:
        raise HTTPException(
            status_code=409,
            detail=f"{body.vehicle_number} is already parked in the lot.",
        )
    except LotFullError:
        raise HTTPException(
            status_code=409,
            detail="The lot is full. No free slots are available right now.",
        )
    return {
        "message": "Vehicle parked successfully",
        "vehicle_number": body.vehicle_number,
        "vehicle_type": body.vehicle_type,
        "slot": slot,
        "operator": operator,
    }


@app.post("/api/checkout/{vehicle_number}", summary="Checkout a vehicle")
def checkout_vehicle(vehicle_number: str, operator: str = Depends(require_auth)):
    """Removes a vehicle, logs the session, and returns the fee. Requires operator login."""
    vehicle_number = vehicle_number.strip().upper()
    if not VEHICLE_NUMBER_PATTERN.match(vehicle_number):
        raise HTTPException(
            status_code=400,
            detail="vehicle_number may only contain letters, numbers, "
                   "hyphens, and spaces (max 20 characters)",
        )
    result = lot.remove_vehicle(vehicle_number, operator=operator)
    if result is None:
        raise HTTPException(
            status_code=404,
            detail=f"Vehicle '{vehicle_number}' not found in the parking lot.",
        )
    slot, duration, fee = result
    upi_link, qr_svg = _upi_payment(fee, vehicle_number)
    return {
        "message": "Vehicle checked out successfully",
        "vehicle_number": vehicle_number,
        "slot": slot,
        "duration_hours": duration,
        "fee": fee,
        "operator": operator,
        "upi_link": upi_link,
        "qr_svg": qr_svg,
    }


@app.post("/api/checkout/undo/{vehicle_number}", summary="Undo a recent checkout")
def undo_checkout(vehicle_number: str, operator: str = Depends(require_auth)):
    """Reverses the most recent checkout for a vehicle, if it happened
    within the last 60 seconds and nothing has since taken its slot or
    re-parked the same vehicle. Requires operator login."""
    vehicle_number = vehicle_number.strip().upper()
    if not VEHICLE_NUMBER_PATTERN.match(vehicle_number):
        raise HTTPException(
            status_code=400,
            detail="vehicle_number may only contain letters, numbers, "
                   "hyphens, and spaces (max 20 characters)",
        )
    try:
        slot = lot.undo_checkout(vehicle_number, operator=operator)
    except UndoNotAvailableError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"message": "Checkout undone", "vehicle_number": vehicle_number, "slot": slot}


@app.get("/api/log", summary="Transaction history")
def transaction_log(limit: int = 50, offset: int = 0, q: str = None):
    """Returns completed parking sessions, most recent first, paginated.
    Pass q to filter by vehicle number (partial, case-insensitive match)
    - e.g. looking up one plate's past visits for a dispute."""
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    q = q.strip().upper()[:20] if q else None
    return {
        "records": read_log(limit=limit, offset=offset, vehicle_number=q),
        "total": count_log_entries(vehicle_number=q),
        "limit": limit,
        "offset": offset,
    }


@app.get("/api/log/export", summary="Export full transaction history as CSV")
def export_log():
    """Full CSV dump of the parking log. Unlike /api/log (paginated,
    for the UI table) this reads every row - acceptable here since an
    export is a deliberate one-off action, not a routine hot path."""
    csv_text = rows_to_csv(read_log())
    return Response(
        content=csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="parking_log.csv"'},
    )


@app.get("/api/report", summary="Generate daily report")
def daily_report(report_date: str = None, format: str = "json"):
    """Daily revenue report, aggregated in SQL and bucketed by IST
    calendar day (see reports.get_daily_report). Defaults to today in
    IST. Pass format=csv to download the day's transactions as CSV
    instead of JSON.
    """
    target = None
    if report_date:
        try:
            target = date.fromisoformat(report_date)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD.")

    report = get_daily_report(target)

    if format == "csv":
        csv_text = rows_to_csv(report["transactions"])
        return Response(
            content=csv_text,
            media_type="text/csv",
            headers={
                "Content-Disposition": f'attachment; filename="report_{report["date"]}.csv"'
            },
        )
    return report


@app.get("/api/summary", summary="All-time stats")
def all_time_summary():
    return get_all_time_summary()


@app.get("/", include_in_schema=False)
def root():
    return {"status": "ok", "message": "Parking Management API is running. Visit /docs for the API reference."}
