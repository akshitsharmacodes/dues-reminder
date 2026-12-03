from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import app.main as main
from app import worker
from app.models import Base, Reminder
from app.scheduling import due_date_for, fire_at_utc, next_due_date

NOW = datetime(2026, 12, 3, 10, 0)  # 3 Dec 2026, 10:00 UTC (15:30 IST)


@pytest.fixture
def env(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    S = sessionmaker(bind=engine, expire_on_commit=False)

    def db():
        s = S()
        try:
            yield s
        finally:
            s.close()

    main.app.dependency_overrides[main.get_db] = db
    monkeypatch.setattr(main, "now_utc", lambda: NOW)
    c = TestClient(main.app)
    uid = c.post("/v1/users", json={"email": "akshit@example.com"}).json()["id"]
    c.headers["X-User-Id"] = str(uid)
    yield c, S
    main.app.dependency_overrides.clear()


def make(c, **kw):
    body = {"category": "cook", "payee_name": "Ramesh", "amount_paise": 800000, "due_day": 5} | kw
    return c.post("/v1/obligations", json=body)


# ---- pure scheduling ----
def test_due_day_31_clamps_in_february():
    assert due_date_for(2027, 2, 31) == date(2027, 2, 28)
    assert due_date_for(2028, 2, 30) == date(2028, 2, 29)  # leap year


def test_next_due_rolls_to_next_month_and_year():
    assert next_due_date(1, date(2026, 12, 3)) == date(2027, 1, 1)
    assert next_due_date(5, date(2026, 12, 3)) == date(2026, 12, 5)


def test_fire_time_respects_user_timezone():
    # 9 AM IST on 2 Dec == 03:30 UTC
    assert fire_at_utc(date(2026, 12, 5), 3, "Asia/Kolkata", 9) == datetime(2026, 12, 2, 3, 30)


# ---- CRUD + validation ----
def test_create_schedules_only_future_reminders(env):
    c, _ = env
    r = make(c)
    assert r.status_code == 201
    # due 5 Dec; the 3-days-before (2 Dec) slot is past, so the next is 1 day before, 9 AM IST
    assert r.json()["next_reminder_at"] == "2026-12-04T03:30:00Z"
    assert r.json()["kind"] == "salary"


@pytest.mark.parametrize("bad", [
    {"amount_paise": 0}, {"amount_paise": -5}, {"due_day": 32}, {"due_day": 0},
    {"category": "gardener"}, {"payee_name": "   "}, {"remind_offsets": [1, 1]},
    {"remind_offsets": [40]}, {"upi_id": "not-a-vpa"},
])
def test_validation_errors(env, bad):
    c, _ = env
    r = make(c, **bad)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "validation_failed"


def test_idempotent_create(env):
    c, _ = env
    a = c.post("/v1/obligations", headers={"Idempotency-Key": "k1"},
               json={"category": "rent", "payee_name": "Landlord", "amount_paise": 2500000, "due_day": 1})
    b = c.post("/v1/obligations", headers={"Idempotency-Key": "k1"},
               json={"category": "rent", "payee_name": "Landlord", "amount_paise": 2500000, "due_day": 1})
    assert a.json()["id"] == b.json()["id"]
    assert len(c.get("/v1/obligations").json()["items"]) == 1


def test_optimistic_locking(env):
    c, _ = env
    ob = make(c).json()
    ok = c.patch(f"/v1/obligations/{ob['id']}", headers={"If-Match": "1"}, json={"amount_paise": 900000})
    assert ok.status_code == 200 and ok.json()["version"] == 2
    stale = c.patch(f"/v1/obligations/{ob['id']}", headers={"If-Match": "1"}, json={"amount_paise": 1})
    assert stale.status_code == 409


def test_changing_due_day_reschedules(env):
    c, _ = env
    ob = make(c).json()
    r = c.patch(f"/v1/obligations/{ob['id']}", headers={"If-Match": "1"}, json={"due_day": 20})
    assert r.json()["next_due_date"] == "2026-12-20"


def test_other_users_data_is_404(env):
    c, _ = env
    ob = make(c).json()
    other = c.post("/v1/users", json={"email": "other@example.com"}).json()["id"]
    r = c.get(f"/v1/obligations/{ob['id']}", headers={"X-User-Id": str(other)})
    assert r.status_code == 404


def test_soft_delete_cancels_reminders(env):
    c, S = env
    ob = make(c).json()
    assert c.delete(f"/v1/obligations/{ob['id']}").status_code == 204
    assert c.get(f"/v1/obligations/{ob['id']}").status_code == 404
    with S() as db:
        assert db.query(Reminder).filter_by(status="pending").count() == 0


# ---- payments ----
def test_mark_paid_cancels_and_rolls_forward(env):
    c, _ = env
    ob = make(c).json()
    p = c.post(f"/v1/obligations/{ob['id']}/payments", json={})
    assert p.status_code == 201 and p.json()["cycle"] == "2026-12"
    assert p.json()["next_due_date"] == "2027-01-05"
    assert c.get(f"/v1/obligations/{ob['id']}").json()["next_due_date"] == "2027-01-05"
    dup = c.post(f"/v1/obligations/{ob['id']}/payments", json={"cycle": "2026-12"})
    assert dup.status_code == 409


# ---- scheduler ----
class FakeNotifier:
    def __init__(self, fail_times=0):
        self.sent, self.fail_times = [], fail_times

    def send(self, user, channel, text):
        if self.fail_times:
            self.fail_times -= 1
            raise RuntimeError("provider 503")
        self.sent.append(text)


def test_worker_sends_once_and_rolls_forward(env):
    c, S = env
    make(c, upi_id="ramesh@okaxis")
    n = FakeNotifier()
    with S() as db:
        assert worker.run_once(db, n, now=datetime(2026, 12, 4, 3, 31)) == {"sent": 1}
        assert worker.run_once(db, n, now=datetime(2026, 12, 4, 3, 32)) == {}   # no double-send
        assert worker.run_once(db, n, now=datetime(2026, 12, 5, 3, 31)) == {"sent": 1}
        # last reminder of Dec sent -> Jan cycle created automatically
        assert db.query(Reminder).filter_by(cycle="2027-01", status="pending").count() == 3
    assert "Rs 8,000" in n.sent[0] and "upi://pay?pa=ramesh@okaxis" in n.sent[0]


def test_worker_skips_if_paid_after_queueing(env):
    c, S = env
    ob = make(c).json()
    with S() as db:
        ids = worker.claim_due(db, datetime(2026, 12, 4, 3, 31))
    c.post(f"/v1/obligations/{ob['id']}/payments", json={})
    with S() as db:
        assert worker.process(db, ids[0], FakeNotifier(), datetime(2026, 12, 4, 3, 31)) == "cancelled"


def test_worker_retries_with_backoff_then_succeeds(env):
    c, S = env
    make(c)
    n = FakeNotifier(fail_times=1)
    t = datetime(2026, 12, 4, 3, 31)
    with S() as db:
        assert worker.run_once(db, n, now=t) == {"pending": 1}       # failed, re-queued at +2 min
        assert worker.run_once(db, n, now=t) == {}                   # not yet
        assert worker.run_once(db, n, now=datetime(2026, 12, 4, 3, 34)) == {"sent": 1}


def test_login_by_email(env):
    c, _ = env
    r = c.post("/v1/auth/login", json={"email": "Akshit@Example.com"})
    assert r.status_code == 200 and r.json()["id"] == int(c.headers["X-User-Id"])
    assert c.post("/v1/auth/login", json={"email": "nobody@example.com"}).status_code == 404
    assert c.post("/v1/auth/login", json={"email": "not-an-email"}).status_code == 422


def test_test_reminder_without_key_logs_only(env, monkeypatch):
    c, _ = env
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    r = c.post("/v1/reminders/test")
    assert r.status_code == 200 and r.json()["sent_to"] == "akshit@example.com"
    assert r.json()["provider"].startswith("log-only")


def test_fire_at_respects_minute():
    assert fire_at_utc(date(2026, 12, 5), 0, "Asia/Kolkata", 18, 45) == datetime(2026, 12, 5, 13, 15)


def test_remind_minute_validated(env):
    c, _ = env
    assert c.post("/v1/users", json={"email": "m@example.com", "remind_minute": 60}).status_code == 422
    assert c.post("/v1/users", json={"email": "m@example.com", "remind_hour": 18, "remind_minute": 30}).status_code == 201


def test_provider_priority(monkeypatch):
    for k in ("BREVO_API_KEY", "BREVO_SENDER", "SMTP_USER", "SMTP_PASSWORD", "RESEND_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    assert type(worker.default_notifier()).__name__ == "Notifier"
    monkeypatch.setenv("RESEND_API_KEY", "re_x")
    assert isinstance(worker.default_notifier(), worker.ResendNotifier)
    monkeypatch.setenv("SMTP_USER", "a@gmail.com"); monkeypatch.setenv("SMTP_PASSWORD", "p")
    n = worker.default_notifier()
    assert [type(p) for p in n.providers] == [worker.SmtpNotifier, worker.ResendNotifier]
    monkeypatch.setenv("BREVO_API_KEY", "k"); monkeypatch.setenv("BREVO_SENDER", "a@gmail.com")
    assert type(worker.default_notifier().providers[0]) is worker.BrevoNotifier


def test_fallback_uses_next_provider_when_first_fails():
    class Bad(worker.Notifier):
        def send(self, *a): raise RuntimeError("Key not found")
    class Good(worker.Notifier):
        def __init__(self): self.sent = 0
        def send(self, *a): self.sent += 1
    good = Good()
    chain = worker.FallbackNotifier([Bad(), good])
    chain.send(None, "email", "hi")
    assert good.sent == 1 and chain.used is good
    with pytest.raises(RuntimeError):
        worker.FallbackNotifier([Bad()]).send(None, "email", "hi")
