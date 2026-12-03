"""Scheduler + sender. In production these are two deployments:
  1. dispatcher (every few seconds): claims due reminders -> pushes message IDs to SQS
  2. sender workers (autoscaled on queue depth): render + send via FCM/WhatsApp/SMS
Here both run in-process so the whole flow is testable.

Run once:   python -m app.worker
"""
import logging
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
        log.info("[%s -> %s] %s", channel, user.phone, text)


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
    notifier = notifier or Notifier()
    now = now or utcnow()
    stats: dict[str, int] = {}
    for rid in claim_due(db, now):
        s = process(db, rid, notifier, now)
        stats[s] = stats.get(s, 0) + 1
    return stats


if __name__ == "__main__":
    import time
    from .main import SessionLocal
    logging.basicConfig(level=logging.INFO)
    while True:
        with SessionLocal() as db:
            print(run_once(db))
        time.sleep(30)
