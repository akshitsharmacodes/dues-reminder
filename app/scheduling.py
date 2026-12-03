"""Pure scheduling logic: no DB, no I/O, so it's easy to test."""
import calendar
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from .models import Obligation, Reminder, User


def due_date_for(year: int, month: int, due_day: int) -> date:
    """due_day=31 in February -> 28/29. Never skip a month."""
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(due_day, last))


def next_due_date(due_day: int, today: date) -> date:
    """The first due date that is today or later."""
    d = due_date_for(today.year, today.month, due_day)
    if d >= today:
        return d
    y, m = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    return due_date_for(y, m, due_day)


def following_due_date(current_due: date, due_day: int) -> date:
    y, m = (current_due.year + 1, 1) if current_due.month == 12 else (current_due.year, current_due.month + 1)
    return due_date_for(y, m, due_day)


def fire_at_utc(due: date, offset_days: int, tz: str, hour: int, minute: int = 0) -> datetime:
    """'3 days before, at 9 AM in the user's timezone', converted to naive UTC."""
    local = datetime.combine(due - timedelta(days=offset_days), time(hour, minute), tzinfo=ZoneInfo(tz))
    return local.astimezone(timezone.utc).replace(tzinfo=None)


def schedule_cycle(db: Session, ob: Obligation, user: User, due: date, now_utc: datetime) -> list[Reminder]:
    """Create reminder rows for one cycle. Reminders already in the past are skipped,
    except the due-day one, which fires now so a late-created obligation still gets nudged."""
    cycle = due.strftime("%Y-%m")
    out = []
    already = {o for (o,) in db.query(Reminder.offset_days).filter_by(obligation_id=ob.id, cycle=cycle)}
    for off in sorted(set(ob.remind_offsets), reverse=True):
        if off in already:  # this nudge already went out this month: never send it twice
            continue
        at = fire_at_utc(due, off, user.timezone, user.remind_hour, user.remind_minute or 0)
        if at < now_utc:
            if off != 0 or due < now_utc.date():
                continue
            at = now_utc
        r = Reminder(obligation_id=ob.id, user_id=user.id, cycle=cycle, due_date=due,
                     offset_days=off, fire_at=at)
        db.add(r)
        out.append(r)
    return out


def cancel_pending(db: Session, obligation_id: int, cycle: str | None = None, purge: bool = False) -> int:
    """purge=True deletes unsent rows (used when rescheduling, so the new rows don't clash
    with the unique (obligation, cycle, offset) key); otherwise mark cancelled for audit."""
    q = db.query(Reminder).filter(Reminder.obligation_id == obligation_id,
                                  Reminder.status.in_(["pending", "processing"]))
    if cycle:
        q = q.filter(Reminder.cycle == cycle)
    if purge:
        return q.delete(synchronize_session=False)
    return q.update({Reminder.status: "cancelled"}, synchronize_session=False)
