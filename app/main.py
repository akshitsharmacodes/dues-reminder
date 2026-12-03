"""REST API. Run: uvicorn app.main:app --reload  ->  docs at /docs"""
from datetime import date, datetime
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import logging
import os
import threading

from .models import IdempotencyKey, Obligation, Payment, Reminder, User, make_session_factory, utcnow
from .scheduling import cancel_pending, next_due_date, schedule_cycle, following_due_date

app = FastAPI(title="Dues Reminder API", version="1.0")
SessionLocal = make_session_factory(os.getenv("DATABASE_URL", "sqlite:///./dues.db"))

SALARY = {"cook", "cleaner", "driver", "dog_walker"}
BILL = {"rent", "electricity"}
MAX_OBLIGATIONS_PER_USER = 50
MAX_AMOUNT_PAISE = 10_00_000_00  # Rs 10 lakh sanity cap


# ---------- errors: one consistent envelope ----------
class ApiError(HTTPException):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(status_code=status, detail={"code": code, "message": message})


@app.exception_handler(HTTPException)
async def http_err(_: Request, exc: HTTPException):
    d = exc.detail if isinstance(exc.detail, dict) else {"code": "error", "message": str(exc.detail)}
    return JSONResponse(status_code=exc.status_code, content={"error": d})


@app.exception_handler(RequestValidationError)
async def validation_err(_: Request, exc: RequestValidationError):
    fields = [{"field": ".".join(str(p) for p in e["loc"][1:]), "issue": e["msg"]} for e in exc.errors()]
    return JSONResponse(status_code=422, content={"error": {"code": "validation_failed",
                                                            "message": "Invalid input", "fields": fields}})


# ---------- deps ----------
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def current_user(x_user_id: int = Header(...), db: Session = Depends(get_db)) -> User:
    """Demo auth. Production: OTP login (phone or email) -> short-lived JWT verified at the API gateway."""
    user = db.get(User, x_user_id)
    if not user:
        raise ApiError(401, "unauthenticated", "Unknown user")
    return user


def now_utc() -> datetime:
    return utcnow()


# ---------- schemas ----------
class UserIn(BaseModel):
    # Demo uses email as the identity (free to send via Resend/SES); production would add phone + OTP for WhatsApp/SMS.
    email: str = Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$", examples=["you@example.com"])
    timezone: str = "Asia/Kolkata"
    remind_hour: int = Field(9, ge=6, le=22)  # no 3 AM pings
    remind_minute: int = Field(0, ge=0, le=59)
    channels: list[Literal["push", "whatsapp", "sms", "email"]] = ["email"]

    @field_validator("email")
    @classmethod
    def email_lower(cls, v):
        return v.strip().lower()  # one account per address, whatever the casing

    @field_validator("timezone")
    @classmethod
    def tz_valid(cls, v):
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("unknown IANA timezone")
        return v


class ObligationIn(BaseModel):
    category: Literal["cook", "cleaner", "driver", "dog_walker", "rent", "electricity"]
    payee_name: str = Field(min_length=1, max_length=80)
    amount_paise: int = Field(gt=0, le=MAX_AMOUNT_PAISE)
    due_day: int = Field(ge=1, le=31)
    remind_offsets: list[int] = Field(default=[3, 1, 0], min_length=1, max_length=5)
    upi_id: str | None = Field(None, pattern=r"^[\w.\-]{2,64}@[a-zA-Z]{2,32}$")

    @field_validator("payee_name")
    @classmethod
    def strip(cls, v):
        v = v.strip()
        if not v:
            raise ValueError("must not be blank")
        return v

    @field_validator("remind_offsets")
    @classmethod
    def offsets_ok(cls, v):
        if any(o < 0 or o > 15 for o in v):
            raise ValueError("each offset must be 0..15 days before due date")
        if len(set(v)) != len(v):
            raise ValueError("offsets must be unique")
        return sorted(v, reverse=True)


class ObligationPatch(BaseModel):
    payee_name: str | None = Field(None, min_length=1, max_length=80)
    amount_paise: int | None = Field(None, gt=0, le=MAX_AMOUNT_PAISE)
    due_day: int | None = Field(None, ge=1, le=31)
    remind_offsets: list[int] | None = Field(None, min_length=1, max_length=5)
    upi_id: str | None = None
    active: bool | None = None

    @model_validator(mode="after")
    def not_empty(self):
        if not self.model_fields_set:
            raise ValueError("nothing to update")
        if self.remind_offsets is not None:
            ObligationIn.offsets_ok(self.remind_offsets)
            self.remind_offsets = sorted(set(self.remind_offsets), reverse=True)
        return self


class PaymentIn(BaseModel):
    cycle: str | None = Field(None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$")  # default: current open cycle
    amount_paise: int | None = Field(None, gt=0, le=MAX_AMOUNT_PAISE)


def next_reminders(db: Session, ob_ids: list[int]) -> dict[int, Reminder]:
    """Next pending reminder for MANY obligations in one query (avoids N+1 on the list endpoint)."""
    out: dict[int, Reminder] = {}
    if ob_ids:
        for r in (db.query(Reminder).filter(Reminder.obligation_id.in_(ob_ids), Reminder.status == "pending")
                  .order_by(Reminder.fire_at)):
            out.setdefault(r.obligation_id, r)  # at most ~3 pending per obligation, so this stays tiny
    return out


def ob_out(o: Obligation, db: Session, nxt_map: dict[int, Reminder] | None = None) -> dict:
    nxt = (nxt_map if nxt_map is not None else next_reminders(db, [o.id])).get(o.id)
    return {"id": o.id, "kind": o.kind, "category": o.category, "payee_name": o.payee_name,
            "amount_paise": o.amount_paise, "due_day": o.due_day, "remind_offsets": o.remind_offsets,
            "upi_id": o.upi_id, "active": o.active, "version": o.version,
            "next_reminder_at": nxt.fire_at.isoformat() + "Z" if nxt else None,
            "next_due_date": nxt.due_date.isoformat() if nxt else None}


def get_owned(db: Session, user: User, ob_id: int) -> Obligation:
    o = db.get(Obligation, ob_id)
    # same 404 for "missing" and "someone else's": don't leak existence of other users' data
    if not o or o.user_id != user.id or o.deleted_at:
        raise ApiError(404, "not_found", "Obligation not found")
    return o


def idem_lookup(db, user, key):
    if key:
        hit = db.get(IdempotencyKey, (key, user.id))
        if hit:
            return JSONResponse(status_code=hit.status_code, content=hit.response)


def idem_store(db, user, key, status, body):
    if key:
        db.add(IdempotencyKey(key=key, user_id=user.id, status_code=status, response=body))


# ---------- users ----------
@app.post("/v1/users", status_code=201)
def create_user(body: UserIn, db: Session = Depends(get_db)):
    u = User(**body.model_dump())
    db.add(u)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ApiError(409, "email_taken", "An account with this email already exists")
    return {"id": u.id, **body.model_dump()}


class LoginIn(BaseModel):
    email: str = Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")


@app.post("/v1/auth/login")
def login(body: LoginIn, db: Session = Depends(get_db)):
    """Demo login by email only. Production: email a one-time code / magic link here, verify it, then issue a short-lived JWT."""
    u = db.query(User).filter_by(email=body.email.strip().lower()).first()
    if not u:
        raise ApiError(404, "not_found", "No account with this email")
    return {"id": u.id, "email": u.email, "timezone": u.timezone, "remind_hour": u.remind_hour, "remind_minute": u.remind_minute, "channels": u.channels}


# ---------- obligations CRUD ----------
@app.post("/v1/obligations", status_code=201)
def create_obligation(body: ObligationIn, user: User = Depends(current_user), db: Session = Depends(get_db),
                      idempotency_key: str | None = Header(None, max_length=80)):
    if (cached := idem_lookup(db, user, idempotency_key)):
        return cached  # client retried after a timeout -> same result, no duplicate
    count = db.query(Obligation).filter(Obligation.user_id == user.id, Obligation.deleted_at.is_(None)).count()
    if count >= MAX_OBLIGATIONS_PER_USER:
        raise ApiError(422, "limit_reached", f"Max {MAX_OBLIGATIONS_PER_USER} obligations per user")
    ob = Obligation(user_id=user.id, kind="salary" if body.category in SALARY else "bill", **body.model_dump())
    db.add(ob)
    db.flush()
    now = now_utc()
    schedule_cycle(db, ob, user, next_due_date(ob.due_day, now.date()), now)
    out = ob_out(ob, db)
    idem_store(db, user, idempotency_key, 201, out)
    db.commit()
    return out


@app.get("/v1/obligations")
def list_obligations(user: User = Depends(current_user), db: Session = Depends(get_db),
                     kind: Literal["salary", "bill"] | None = None,
                     limit: int = Query(20, ge=1, le=100), cursor: int | None = Query(None, ge=0)):
    q = db.query(Obligation).filter(Obligation.user_id == user.id, Obligation.deleted_at.is_(None))
    if kind:
        q = q.filter(Obligation.kind == kind)
    if cursor:
        q = q.filter(Obligation.id > cursor)  # keyset pagination: stable & O(log n) at any depth
    rows = q.order_by(Obligation.id).limit(limit + 1).all()
    has_more = len(rows) > limit
    rows = rows[:limit]
    nxt = next_reminders(db, [o.id for o in rows])
    return {"items": [ob_out(o, db, nxt) for o in rows], "next_cursor": rows[-1].id if has_more else None}


@app.get("/v1/obligations/{ob_id}")
def get_obligation(ob_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return ob_out(get_owned(db, user, ob_id), db)


@app.patch("/v1/obligations/{ob_id}")
def update_obligation(ob_id: int, body: ObligationPatch, user: User = Depends(current_user),
                      db: Session = Depends(get_db), if_match: int = Header(..., description="current version")):
    ob = get_owned(db, user, ob_id)
    if ob.version != if_match:  # two devices editing at once -> last write must not silently win
        raise ApiError(409, "version_conflict", f"Obligation is at version {ob.version}; refetch and retry")
    changes = body.model_dump(exclude_unset=True)
    for k, v in changes.items():
        setattr(ob, k, v)
    ob.version += 1
    # anything that changes WHEN we remind -> drop pending reminders and reschedule
    if {"due_day", "remind_offsets", "active"} & changes.keys():
        cancel_pending(db, ob.id, purge=True)
        if ob.active:
            now = now_utc()
            due = next_due_date(ob.due_day, now.date())
            if db.query(Payment).filter_by(obligation_id=ob.id, cycle=due.strftime("%Y-%m")).first():
                due = following_due_date(due, ob.due_day)
            schedule_cycle(db, ob, user, due, now)
    db.commit()
    return ob_out(ob, db)


@app.delete("/v1/obligations/{ob_id}", status_code=204)
def delete_obligation(ob_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    ob = get_owned(db, user, ob_id)
    ob.deleted_at = utcnow()  # soft delete: keeps payment history, enables undo
    ob.active = False
    cancel_pending(db, ob.id)
    db.commit()


# ---------- payments ----------
@app.post("/v1/obligations/{ob_id}/payments", status_code=201)
def mark_paid(ob_id: int, body: PaymentIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    ob = get_owned(db, user, ob_id)
    if body.cycle:
        cycle = body.cycle
    else:  # the open cycle = the one that still has reminders queued, else the next due one
        r = (db.query(Reminder).filter(Reminder.obligation_id == ob.id, Reminder.status == "pending")
             .order_by(Reminder.fire_at).first())
        cycle = r.cycle if r else next_due_date(ob.due_day, now_utc().date()).strftime("%Y-%m")
    db.add(Payment(obligation_id=ob.id, cycle=cycle, amount_paise=body.amount_paise or ob.amount_paise))
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise ApiError(409, "already_paid", f"Cycle {cycle} is already marked paid")
    cancelled = cancel_pending(db, ob.id, cycle)
    # roll forward: make sure the next month is scheduled
    y, m = map(int, cycle.split("-"))
    from .scheduling import due_date_for
    nxt = following_due_date(due_date_for(y, m, ob.due_day), ob.due_day)
    exists = db.query(Reminder).filter_by(obligation_id=ob.id, cycle=nxt.strftime("%Y-%m")).first()
    if ob.active and not exists:
        schedule_cycle(db, ob, user, nxt, now_utc())
    db.commit()
    return {"obligation_id": ob.id, "cycle": cycle, "reminders_cancelled": cancelled,
            "next_due_date": nxt.isoformat()}


@app.get("/v1/obligations/{ob_id}/payments")
def payment_history(ob_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    ob = get_owned(db, user, ob_id)
    rows = db.query(Payment).filter_by(obligation_id=ob.id).order_by(Payment.cycle.desc()).limit(24).all()
    return {"items": [{"cycle": p.cycle, "amount_paise": p.amount_paise, "paid_at": p.paid_at.isoformat() + "Z"}
                      for p in rows]}


# ---------- dashboard ----------
@app.get("/v1/reminders/upcoming")
def upcoming(user: User = Depends(current_user), db: Session = Depends(get_db),
             days: int = Query(30, ge=1, le=62)):
    horizon_date = date.fromordinal(now_utc().date().toordinal() + days)
    rows = (db.query(Reminder, Obligation).join(Obligation, Obligation.id == Reminder.obligation_id)
            .filter(Reminder.user_id == user.id, Reminder.status == "pending",
                    Reminder.due_date <= horizon_date)          # filter in SQL, served by ix_reminders_user
            .order_by(Reminder.fire_at).limit(500).all())
    horizon = horizon_date.toordinal()
    items = [{"reminder_id": r.id, "obligation_id": o.id, "payee_name": o.payee_name, "category": o.category,
              "amount_paise": o.amount_paise, "due_date": r.due_date.isoformat(),
              "fire_at": r.fire_at.isoformat() + "Z"} for r, o in rows if r.due_date.toordinal() <= horizon]
    return {"items": items, "total_due_paise": sum({i["obligation_id"]: i["amount_paise"] for i in items}.values())}


@app.post("/v1/reminders/test")
def send_test_reminder(user: User = Depends(current_user)):
    """Send one reminder right now to the signed-in user's email, so the demo can show a real delivery."""
    from .worker import default_notifier
    n = default_notifier()
    try:
        n.send(user, "email", "Test from Dues: this is how your salary and bill reminders will look.")
    except Exception as e:
        logging.getLogger("api").warning("test reminder failed: %s", e)
        raise ApiError(502, "send_failed", "Email provider rejected the message")
    if getattr(n, "used", None):  # fallback chain: report the provider that actually delivered
        n = n.used
    cls = type(n).__name__
    provider = "log-only (no email provider configured)" if cls == "Notifier" else cls.removesuffix("Notifier").lower()
    return {"sent_to": user.email, "provider": provider}


@app.on_event("startup")
def maybe_start_worker():
    """Demo only: with RUN_WORKER=1 the scheduler loop runs inside the web process (Render free tier has
    no background workers). Production runs app/worker.py as its own autoscaled service."""
    if os.getenv("RUN_WORKER") == "1":
        from .worker import loop
        threading.Thread(target=loop, args=(SessionLocal,), daemon=True).start()


@app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
def ui():
    """Minimal web UI: one static page that calls the /v1 API above (same origin, so no CORS)."""
    # no-cache: browsers re-check the page on every load, so a deploy is picked up immediately
    return FileResponse(Path(__file__).parent / "static" / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/healthz")
def health():
    return {"ok": True}
