"""Scheduler + sender. In production these are two deployments:
  1. dispatcher (every few seconds): claims due reminders -> pushes message IDs to SQS
  2. sender workers (autoscaled on queue depth): render + send via FCM/WhatsApp/SMS
Here both run in-process so the whole flow is testable.

Run once:   python -m app.worker
"""
import logging
import os
from datetime import datetime, timedelta

from sqlalchemy import update
from sqlalchemy.orm import Session

from .models import Obligation, Payment, Reminder, User, utcnow
from .scheduling import following_due_date, schedule_cycle

log = logging.getLogger("worker")
MAX_ATTEMPTS = 5
LEASE = timedelta(minutes=5)


class Notifier:
    """Swap for FCM / Meta WhatsApp Cloud API / MSG91 / SES adapters."""
    def send(self, user: User, channel: str, text: str) -> None:
        log.info("[%s -> %s] %s", channel, user.email, text)


class ResendNotifier(Notifier):
    """Email via Resend's HTTP API (free tier: 3,000/month, 100/day). Other channels just log in this demo.
    Raising on failure is deliberate: process() catches it and retries with backoff, then marks failed."""
    def __init__(self, api_key: str, sender: str):
        self.api_key, self.sender = api_key, sender

    def send(self, user: User, channel: str, text: str) -> None:
        if channel != "email":
            return super().send(user, channel, text)
        import httpx
        r = httpx.post("https://api.resend.com/emails", timeout=10,
                       headers={"Authorization": f"Bearer {self.api_key}"},
                       json={"from": self.sender, "to": [user.email], "subject": "Payment reminder", "text": text})
        if r.status_code >= 400:  # keep the provider's reason so ops can see WHY (bad key, unverified sender...)
            raise RuntimeError(f"resend {r.status_code}: {r.text[:300]}")


class SmtpNotifier(Notifier):
    """Email via any SMTP server, e.g. Gmail with an App Password (free, ~500/day, reaches ANY address).
    Note: many free hosts (incl. Render free tier) block outbound SMTP ports; then use BrevoNotifier (HTTPS)."""
    def __init__(self, host: str, port: int, user: str, password: str, sender: str):
        self.host, self.port, self.user, self.password, self.sender = host, port, user, password, sender

    def send(self, user: User, channel: str, text: str) -> None:
        if channel != "email":
            return super().send(user, channel, text)
        import smtplib
        from email.message import EmailMessage
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self.sender, user.email, "Payment reminder"
        msg.set_content(text)
        with smtplib.SMTP(self.host, self.port, timeout=15) as s:
            s.starttls()
            s.login(self.user, self.password)
            s.send_message(msg)


class BrevoNotifier(Notifier):
    """Email via Brevo's HTTPS API (free 300/day). Only needs a verified SENDER address (no domain), so it
    reaches any recipient, and it uses HTTPS, so it works where SMTP ports are blocked."""
    def __init__(self, api_key: str, sender_email: str, sender_name: str = "Dues"):
        self.api_key, self.sender_email, self.sender_name = api_key, sender_email, sender_name

    def send(self, user: User, channel: str, text: str) -> None:
        if channel != "email":
            return super().send(user, channel, text)
        import httpx
        r = httpx.post("https://api.brevo.com/v3/smtp/email", timeout=10,
                       headers={"api-key": self.api_key, "accept": "application/json"},
                       json={"sender": {"name": self.sender_name, "email": self.sender_email},
                             "to": [{"email": user.email}], "subject": "Payment reminder", "textContent": text})
        if r.status_code >= 400:
            raise RuntimeError(f"brevo {r.status_code}: {r.text[:300]}")


class FallbackNotifier(Notifier):
    """Try each configured provider in order; the first that succeeds wins. One provider being down or
    misconfigured (bad key, blocked port) doesn't stop the reminder. `used` records which one delivered."""
    def __init__(self, providers: list[Notifier]):
        self.providers, self.used = providers, None

    def send(self, user: User, channel: str, text: str) -> None:
        errors = []
        for p in self.providers:
            try:
                p.send(user, channel, text)
                self.used = p
                return
            except Exception as e:  # log and try the next provider
                log.warning("%s failed: %s", type(p).__name__, e)
                errors.append(f"{type(p).__name__}: {e}")
        raise RuntimeError(" | ".join(errors))


def default_notifier() -> Notifier:
    """Build the email provider chain from environment variables (Render dashboard / local .env, never
    committed). Order: Brevo (HTTPS, any recipient) > SMTP e.g. Gmail (any recipient) > Resend > log-only."""
    chain: list[Notifier] = []
    if os.getenv("BREVO_API_KEY") and os.getenv("BREVO_SENDER"):
        chain.append(BrevoNotifier(os.environ["BREVO_API_KEY"].strip(), os.environ["BREVO_SENDER"].strip()))
    if os.getenv("SMTP_USER") and os.getenv("SMTP_PASSWORD"):
        u = os.environ["SMTP_USER"].strip()
        chain.append(SmtpNotifier(os.getenv("SMTP_HOST", "smtp.gmail.com"), int(os.getenv("SMTP_PORT", "587")),
                                  u, os.environ["SMTP_PASSWORD"].replace(" ", ""),  # Google shows it with spaces
                                  os.getenv("SMTP_FROM", f"Dues <{u}>")))
    if os.getenv("RESEND_API_KEY"):
        chain.append(ResendNotifier(os.environ["RESEND_API_KEY"].strip(),
                                    os.getenv("EMAIL_FROM", "Dues <onboarding@resend.dev>")))
    if not chain:
        return Notifier()
    return chain[0] if len(chain) == 1 else FallbackNotifier(chain)


def render(ob: Obligation, r: Reminder) -> str:
    rupees = f"Rs {ob.amount_paise / 100:,.0f}"
    when = "today" if r.offset_days == 0 else f"in {r.offset_days} day{'s' * (r.offset_days > 1)}"
    what = f"{ob.payee_name}'s salary ({ob.category.replace('_', ' ')})" if ob.kind == "salary" else \
           f"{ob.category} bill ({ob.payee_name})"
    pay = f" Pay: upi://pay?pa={ob.upi_id}&am={ob.amount_paise / 100:.2f}" if ob.upi_id else ""
    return f"Reminder: {what} of {rupees} is due {when} ({r.due_date:%d %b}).{pay}"


def claim_due(db: Session, now: datetime, batch: int = 500) -> list[int]:
    """Atomically claim due reminders so N dispatchers never double-send.
    Postgres:  SELECT id ... WHERE status='pending' AND fire_at<=now()
               ORDER BY fire_at LIMIT 500 FOR UPDATE SKIP LOCKED
    SQLite (demo): compare-and-set UPDATE per row; rowcount==1 means we won it."""
    claimable = ((Reminder.status == "pending") |
                 ((Reminder.status == "processing") & (Reminder.locked_until < now)))  # crashed worker's lease expired
    if db.bind.dialect.name == "postgresql":
        # one round trip: lock up to `batch` due rows, skipping rows another dispatcher already holds
        ids = [i for (i,) in db.query(Reminder.id).filter(claimable, Reminder.fire_at <= now)
               .order_by(Reminder.fire_at).limit(batch).with_for_update(skip_locked=True).all()]
        if ids:
            db.execute(update(Reminder).where(Reminder.id.in_(ids))
                       .values(status="processing", locked_until=now + LEASE))
        db.commit()
        return ids
    ids = [i for (i,) in db.query(Reminder.id)
           .filter(((Reminder.status == "pending") |
                    ((Reminder.status == "processing") & (Reminder.locked_until < now))),  # crashed worker
                   Reminder.fire_at <= now)
           .order_by(Reminder.fire_at).limit(batch).all()]
    won = []
    for rid in ids:
        res = db.execute(update(Reminder)
                         .where(Reminder.id == rid,
                                (Reminder.status == "pending") |
                                ((Reminder.status == "processing") & (Reminder.locked_until < now)))
                         .values(status="processing", locked_until=now + LEASE))
        if res.rowcount == 1:
            won.append(rid)
    db.commit()
    return won


def process(db: Session, rid: int, notifier: Notifier, now: datetime) -> str:
    r = db.get(Reminder, rid)
    ob = db.get(Obligation, r.obligation_id)
    user = db.get(User, r.user_id)
    # re-check at send time: user may have paid / paused / deleted after we queued it
    paid = db.query(Payment).filter_by(obligation_id=ob.id, cycle=r.cycle).first()
    if paid or not ob.active or ob.deleted_at:
        r.status = "cancelled"
        db.commit()
        return "cancelled"
    try:
        text = render(ob, r)
        for ch in user.channels:
            notifier.send(user, ch, text)
        r.status = "sent"
        r.attempts += 1
    except Exception as e:  # provider down / rate limited
        r.attempts += 1
        r.last_error = str(e)[:255]
        if r.attempts >= MAX_ATTEMPTS:
            r.status = "failed"  # -> dead-letter: alert + fallback channel (SMS)
        else:
            r.status = "pending"
            r.fire_at = now + timedelta(minutes=2 ** r.attempts)  # exponential backoff: 2,4,8,16 min
        r.locked_until = None
        db.commit()
        return r.status
    # last reminder of the cycle went out -> roll the schedule forward one month
    last_of_cycle = not db.query(Reminder).filter(
        Reminder.obligation_id == ob.id, Reminder.cycle == r.cycle,
        Reminder.status.in_(["pending", "processing"]), Reminder.id != r.id).count()
    if last_of_cycle:
        nxt = following_due_date(r.due_date, ob.due_day)
        if not db.query(Reminder).filter_by(obligation_id=ob.id, cycle=nxt.strftime("%Y-%m")).first():
            schedule_cycle(db, ob, user, nxt, now)
    db.commit()
    return "sent"


def run_once(db: Session, notifier: Notifier | None = None, now: datetime | None = None) -> dict:
    notifier = notifier or default_notifier()
    now = now or utcnow()
    stats: dict[str, int] = {}
    for rid in claim_due(db, now):
        s = process(db, rid, notifier, now)
        stats[s] = stats.get(s, 0) + 1
    return stats


def loop(session_factory, every: int = 30) -> None:
    import time
    while True:
        try:
            with session_factory() as db:
                log.info("worker tick %s", run_once(db))
        except Exception:
            log.exception("worker tick failed")  # never let one bad tick kill the loop
        time.sleep(every)


if __name__ == "__main__":
    from .main import SessionLocal
    logging.basicConfig(level=logging.INFO)
    loop(SessionLocal)
