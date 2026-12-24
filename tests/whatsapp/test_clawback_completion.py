"""Clawback completion: no reminders after the completion date (except the
day-0 completion rule), cancelling open checks on state changes and in the
daily sweep, no overdue entries for ended cases, the case timeline and the
records date filter."""
from datetime import date, datetime, timedelta, timezone

import pytest

from app.whatsapp_layer import clawback_engine as E
from app.whatsapp_layer import clawback_records as R
from app.whatsapp_layer import clawback_timeline as TL
from app.whatsapp_layer import today as TODAY_MOD
from app.whatsapp_layer.models import ClawbackHealthCheck as H, WhatsAppMessageLog as L

ORG = 12
TODAY = date(2026, 10, 26)                                      # Monday
NOW = datetime(2026, 10, 26, 5, 0, tzinfo=timezone.utc)         # 10:30 IST


def _spec(i, anchor, start, end, ft="every_n_days", fv=None):
    return E.RuleSpec(id=i, name=f"r{i}", anchor=anchor, start_day=start, end_day=end,
                      frequency_type=ft, frequency_value=fv or {"n": 1})


def _item(cj=1, joined_days_ago=10, cooling=90, **extra):
    joined = TODAY - timedelta(days=joined_days_ago)
    return {"candidate_job_id": cj, "status": "in_cooling", "organization_id": ORG,
            "candidate_id": f"C{cj}", "candidate_name": f"Cand {cj}", "job_id": 9,
            "job_title": "Sales", "company_name": "Acme", "joined_at": joined.isoformat(),
            "cooling_period_days": cooling,
            "clawback_completion_date": (joined + timedelta(days=cooling)).isoformat(),
            "cooling_period_closed": None, "assigned_to": 7, "created_by": 3, **extra}


# --- Reminders stop at the completion date --------------------------------------
RULES = [_spec(1, "doj", 1, None),                       # every day, open-ended
         _spec(2, "cooling_end", 0, 0, "once", {}),      # the day-0 completion rule
         _spec(3, "cooling_end", 1, 30)]                 # a follow-up after the end


def test_only_the_day0_rule_fires_on_the_completion_date():
    item = _item(joined_days_ago=90)                     # completion date = today
    assert E.anchor_and_day(item, TODAY) == ("cooling_end", 0)
    assert E.rule_due(RULES, item, TODAY, None).id == 2


@pytest.mark.parametrize("days_after", [1, 2, 10, 30])
def test_no_rule_fires_after_the_completion_date(days_after):
    item = _item(joined_days_ago=90 + days_after)
    assert E.rule_due(RULES, item, TODAY, None) is None


def test_day0_rule_does_not_move_to_the_next_working_day():
    # Completion on Sunday 25 Oct (not a working day): nothing on Monday.
    assert E.rule_due(RULES, _item(joined_days_ago=91), TODAY, ["MON", "TUE", "WED", "THU", "FRI", "SAT"]) is None


def test_doj_rule_still_fires_the_day_before_completion():
    assert E.rule_due(RULES, _item(joined_days_ago=89), TODAY, None).id == 1


def test_verified_or_closed_cases_get_nothing():
    assert E.anchor_and_day(_item(joined_days_ago=90, completion_status="verified"), TODAY) == (None, None)
    assert E.anchor_and_day(_item(joined_days_ago=90, cooling_period_closed="2026-10-26"), TODAY) == (None, None)
    # Awaiting verification still gets the day-0 rule.
    awaiting = _item(joined_days_ago=90, completion_status="awaiting_verification")
    assert E.rule_due(RULES, awaiting, TODAY, None).id == 2


def test_projection_has_one_event_at_and_after_completion():
    item = _item(joined_days_ago=85)
    events = E.project_schedule(RULES, item, TODAY, 60)
    after = [e for e in events if e["date"] >= TODAY + timedelta(days=5)]
    assert [(e["anchor"], e["day_number"], e["rule"].id) for e in after] == [("cooling_end", 0, 2)]


@pytest.fixture
def org(wa_db, monkeypatch):
    """Settings + the seeded default rules on SQLite, as in test_engine_db."""
    from app.whatsapp_layer import crypto, seeds
    from app.whatsapp_layer.models import WhatsAppProviderAccount as A, WhatsAppTemplate as T
    db = wa_db
    monkeypatch.setattr("app.whatsapp_layer.people.get_users", lambda _db, ids: {
        int(i): {"id": int(i), "name": f"User {i}", "organization_id": ORG,
                 "phone_e164": "+919876543210", "enabled": True} for i in ids if i})
    monkeypatch.setattr("app.whatsapp_layer.alerts.notify_org_admins", lambda *a, **k: None)
    st = E.get_settings(db, ORG)
    st.enabled = 1
    st.app_base_url = "https://hrmis.example.test"
    db.add(A(organization_id=ORG, provider="omnichannel", display_name="HTI",
             base_url="https://api.broadnet.test", access_token_enc=crypto.encrypt("tok"),
             token_last4="tok", webhook_token="wh1", status="active"))
    db.flush()
    seeds.seed_defaults(db, ORG, user_id=1)
    for tpl in db.query(T).all():
        tpl.approval_status = "draft" if tpl.name.endswith(("_prompt", "_names")) else "approved"
    db.commit()
    return db


def test_engine_sends_nothing_after_completion_but_once_on_the_day(org):
    db = org
    # Day 0 (completion today): the final validation goes out once.
    assert E.evaluate_org_reminders(db, ORG, [_item(1, joined_days_ago=90)], NOW)["checks"] == 1
    assert E.evaluate_org_reminders(db, ORG, [_item(1, joined_days_ago=90)],
                                    NOW + timedelta(minutes=15))["queued"] == 0
    # Days after completion (a later run on a different case): nothing at all.
    for extra in (1, 2, 5):
        stats = E.evaluate_org_reminders(db, ORG, [_item(2, joined_days_ago=90 + extra)], NOW)
        assert stats == {"checks": 0, "queued": 0, "skipped": 0}
    assert db.query(H).filter(H.candidate_job_id == 2).count() == 0
    assert db.query(L).filter(L.candidate_job_id == 2).count() == 0


# --- State changes and the daily sweep -------------------------------------------
def _check(db, cj, due, status="pending", anchor="doj", day=5, rec=7, **kw):
    row = H(organization_id=ORG, candidate_job_id=cj, candidate_id=f"C{cj}", job_id=9,
            candidate_name=f"Cand {cj}", job_title="Sales", company_name="Acme",
            recruiter_user_id=rec, stage_label="Weekly call", anchor=anchor, day_number=day,
            due_date=due, status=status, **kw)
    db.add(row)
    db.commit()
    return row


@pytest.mark.parametrize("change", ["completed", "dropped", "rejected"])
def test_state_change_cancels_pending_and_missed(wa_db, change):
    db = wa_db
    missed = _check(db, 1, TODAY - timedelta(days=3), "missed")
    pending = _check(db, 1, TODAY, "pending")
    done = _check(db, 1, TODAY - timedelta(days=10), "done", outcome="engaged")
    other = _check(db, 2, TODAY - timedelta(days=3), "missed")
    res = E.handle_clawback_state_changed(db, {"candidate_job_id": 1, "organization_id": ORG,
                                               "change": change})
    assert res["cancelled"] == 2
    assert (missed.status, missed.cancelled_reason) == ("cancelled", change)
    assert (pending.status, pending.cancelled_reason) == ("cancelled", change)
    assert done.status == "done" and other.status == "missed"


def test_sweep_cancels_ended_and_after_completion_checks(wa_db):
    db = wa_db
    live = _item(1, joined_days_ago=90)                 # completion date = today
    comp = TODAY
    before = _check(db, 1, comp - timedelta(days=2), "missed")
    day0 = _check(db, 1, comp, "pending", anchor="cooling_end", day=0)
    after = _check(db, 1, comp + timedelta(days=1), "pending", anchor="cooling_end", day=1)
    gone = _check(db, 2, TODAY - timedelta(days=4), "missed")             # not in the feed
    verified = _check(db, 3, TODAY - timedelta(days=4), "pending")
    done = _check(db, 2, TODAY - timedelta(days=9), "done", outcome="engaged")
    items = [live, _item(3, joined_days_ago=20, completion_status="verified")]
    stats = E.sweep_ended_checks(db, items)
    assert stats == {"cancelled": 3, "case_closed": 2, "period_ended": 1}
    assert before.status == "missed" and day0.status == "pending" and done.status == "done"
    assert (after.status, after.cancelled_reason) == ("cancelled", "period_ended")
    assert (gone.status, gone.cancelled_reason) == ("cancelled", "case_closed")
    assert (verified.status, verified.cancelled_reason) == ("cancelled", "case_closed")
    assert E.sweep_ended_checks(db, items)["cancelled"] == 0          # idempotent


def test_sweep_is_a_registered_daily_job():
    from app.notification_layer.celery_app import celery_app
    from app.whatsapp_layer import tasks
    assert tasks.JOB_INTERVALS["sweep_ended_health_checks"] == 86400
    assert "sweep_ended_health_checks" in tasks._JOBS
    beat = celery_app.conf.beat_schedule["wa-sweep-ended-health-checks"]
    assert beat["task"] == "app.whatsapp_layer.tasks.sweep_ended_health_checks"


# --- Overdue skips ended cases ----------------------------------------------------
def test_overdue_skips_cancelled_and_ended_cases(wa_db):
    db = wa_db
    running = _item(1, joined_days_ago=20)
    ended = _item(2, joined_days_ago=95)                     # past its completion date
    verified = _item(3, joined_days_ago=30, completion_status="verified")
    _check(db, 1, TODAY - timedelta(days=2), "missed")
    _check(db, 1, TODAY - timedelta(days=3), "cancelled")
    _check(db, 2, TODAY - timedelta(days=8), "missed")
    _check(db, 3, TODAY - timedelta(days=2), "pending")
    _check(db, 4, TODAY - timedelta(days=2), "pending")      # dropped: not in the feed
    by_cj = {i["candidate_job_id"]: i for i in (running, ended, verified)}
    rows = TODAY_MOD._overdue(db, ORG, TODAY, None, None, by_cj)
    assert [(r["candidate_job_id"], r["status"]) for r in rows] == [(1, "missed")]
    assert TODAY_MOD._overdue(db, ORG, TODAY, None, None, {}) == []


def test_checks_between_hides_open_checks_of_ended_cases_but_keeps_day0_today(wa_db):
    db = wa_db
    day0 = _item(1, joined_days_ago=90)                      # completion date = today
    _check(db, 1, TODAY, "pending", anchor="cooling_end", day=0)
    _check(db, 1, TODAY - timedelta(days=1), "missed")
    _check(db, 1, TODAY - timedelta(days=5), "done", outcome="engaged")
    rows = TODAY_MOD._checks_between(db, ORG, TODAY - timedelta(days=7), TODAY, TODAY, None, None,
                                     {1: day0})
    assert sorted((r["due_date"], r["status"]) for r in rows) == [
        ((TODAY - timedelta(days=5)).isoformat(), "done"), (TODAY.isoformat(), "pending")]


def test_dashboard_case_after_completion_is_not_overdue():
    from app.whatsapp_layer import clawback_dashboard as CD
    row = {"id": 1, "job_id": 9, "candidate_id": "C1", "candidate_name": "Ravi", "assigned_to": 7,
           "created_by": 3, "title": "Sales", "company_id": 2, "company_name": "Acme",
           "cooling_period": 30,
           "joined_at": datetime.combine(TODAY - timedelta(days=40), datetime.min.time()),
           "cooling_period_closed": None, "ended_type": None, "completion_status": None}
    check = {"id": 5, "status": "missed", "due_date": TODAY - timedelta(days=12)}
    case = CD.build_case(row, check, TODAY, {7: "Asha"})
    assert case["case_status"] == "cooling_ended" and case["overdue"] is False
    assert "overdue" not in CD.alerts_for(case, TODAY)
    awaiting = CD.build_case({**row, "completion_status": "awaiting_verification"}, None, TODAY, {})
    assert awaiting["case_status"] == "awaiting_verification"
    assert awaiting["completion_status"] == "awaiting_verification"
    legacy = CD.build_case({**row, "cooling_period_closed": datetime(2026, 10, 1)}, None, TODAY, {})
    assert (legacy["case_status"], legacy["completion_status"]) == ("completed", "verified")
    dropped = CD.build_case({**row, "ended_type": "dropped", "completion_status": "verified",
                             "cooling_period_closed": datetime(2026, 10, 1)}, None, TODAY, {})
    assert dropped["case_status"] == "dropped"


# --- Timeline -------------------------------------------------------------------
def test_timeline_merges_and_sorts_oldest_first(wa_db, monkeypatch):
    db = wa_db
    monkeypatch.setattr("app.whatsapp_layer.people.user_names",
                        lambda _db, ids: {int(i): f"User {i}" for i in ids if i})
    _check(db, 1, date(2026, 9, 1), "done", outcome="engaged", notes="Happy",
           recorded_by=7, recorded_at=datetime(2026, 9, 1, 12, 0))
    _check(db, 1, date(2026, 9, 8), "cancelled", cancelled_reason="dropped")
    db.add(L(organization_id=ORG, kind="reminder", idempotency_key="k1", candidate_job_id=1,
             candidate_id="C1", job_id=9, recipient_user_id=7, recipient_name="User 7",
             status="sent", sent_at=datetime(2026, 9, 1, 4, 30), rendered_body="Call Cand 1"))
    db.add(L(organization_id=ORG, kind="reminder", idempotency_key="k2", candidate_job_id=2,
             candidate_id="C2", job_id=9, status="sent", sent_at=datetime(2026, 9, 1, 4, 30)))
    db.commit()
    job_events = [
        {"at": "2026-09-09T10:00:00Z", "kind": "state", "title": "Dropped", "detail": "No show",
         "actor": {"id": 2, "name": "Admin"}, "status": "dropped"},
        {"at": "2026-08-20T06:00:00+00:00", "kind": "state", "title": "Joined", "detail": None,
         "actor": None, "status": "joined"},
    ]
    data = TL.build_timeline(db, ORG, "C1", 9, fetch_job_events=lambda c, j, o: job_events)
    got = [(i["kind"], i["title"], i["status"]) for i in data["items"]]
    assert got == [
        ("state", "Joined", "joined"),
        ("checkin", "Weekly call due (day 5)", "done"),
        ("message", "Check-in reminder sent to User 7", "sent"),
        ("outcome", "Weekly call: Engaged", "engaged"),
        ("checkin", "Weekly call due (day 5)", "cancelled"),
        ("state", "Dropped", "dropped"),
    ]
    outcome = data["items"][3]
    assert outcome["detail"] == "Happy" and outcome["actor"] == {"id": 7, "name": "User 7"}
    assert data["items"][4]["detail"] == "Cancelled: candidate dropped"
    assert data["job_events_available"] is True


def test_timeline_without_the_job_service_still_returns_local_items(wa_db, monkeypatch):
    db = wa_db
    monkeypatch.setattr("app.whatsapp_layer.people.user_names", lambda _db, ids: {})
    _check(db, 1, date(2026, 9, 1), "missed")

    def boom(*_a):
        raise RuntimeError("down")
    data = TL.build_timeline(db, ORG, "C1", 9, fetch_job_events=boom,
                             fetch_case_item=lambda o, cj: None)
    assert [i["kind"] for i in data["items"]] == ["checkin"]
    assert data["items"][0]["day_number"] is not None and data["items"][0]["due_date"] == "2026-09-01"
    assert data["job_events_available"] is False


def test_timeline_marks_milestones_and_the_upcoming_period_end(wa_db, monkeypatch):
    db = wa_db
    monkeypatch.setattr("app.whatsapp_layer.people.user_names", lambda _db, ids: {})
    _check(db, 1, date(2026, 9, 1), "missed")
    _check(db, 1, date(2026, 9, 8), "cancelled", cancelled_reason="superseded")
    joined = [{"at": "2026-08-20T06:00:00Z", "kind": "state", "title": "Joined", "status": "joined"}]
    item = {"candidate_job_id": 1, "joined_at": "2026-08-20", "clawback_completion_date": "2026-11-18"}
    data = TL.build_timeline(db, ORG, "C1", 9, fetch_job_events=lambda c, j, o: joined,
                             fetch_case_item=lambda o, cj: item, today=date(2026, 10, 1))
    got = [(i["title"], i.get("milestone"), i["status"]) for i in data["items"]]
    assert got[0] == ("Joined", True, "joined")
    assert got[-1] == ("Clawback period ends", True, "upcoming")
    assert data["items"][-1]["detail"] == "48 days to go"
    assert data["items"][1].get("milestone") is None
    covered = data["items"][2]
    assert (covered["status"], covered["check_status"]) == ("missed", "cancelled")
    assert covered["detail"] == "Not recorded on time. Covered by a later call"


# --- Records date filter ---------------------------------------------------------
def _case(cj, status, joined, completion, finished=None, company="Acme"):
    return {"candidate_job_id": cj, "candidate_id": f"C{cj}", "candidate_name": f"Cand {cj}",
            "job_id": 9, "job_title": "Sales", "company_name": company, "recruiter_user_id": 7,
            "recruiter_name": "Asha", "teams": [], "case_status": status,
            "joined_at": joined, "completion_date": completion, "finished_at": finished,
            "days_pending": 0, "alerts": []}


CASES = [
    _case(1, "completed", "2026-07-01", "2026-09-29", "2026-09-30"),
    _case(2, "completed", "2026-08-01", "2026-10-30", "2026-11-02", company="Beta"),
    _case(3, "awaiting_verification", "2026-08-05", "2026-11-03"),
    _case(4, "in_cooling", "2026-10-01", "2026-12-30"),
]


def _records(**kw):
    return R.records(CASES, [1, 2, 3, 4], filters={}, statuses=[], search=None,
                     group_by=kw.pop("group_by", "candidate"), sort=kw.pop("sort", "name"),
                     page=1, page_size=50, **kw)


def test_records_date_filter_on_each_field():
    ids = lambda res: [c["candidate_job_id"] for c in res["items"]]
    assert ids(_records(date_field="completed_on", date_from=date(2026, 9, 1),
                        date_to=date(2026, 9, 30))) == [1]
    assert ids(_records(date_field="completion_date", date_from=date(2026, 10, 30),
                        date_to=date(2026, 11, 3))) == [2, 3]
    assert ids(_records(date_field="joined_at", date_from=date(2026, 8, 1))) == [2, 3, 4]
    assert ids(_records()) == [1, 2, 3, 4]
    res = _records(date_field="completed_on", date_from=date(2026, 9, 1), date_to=date(2026, 11, 30))
    assert res["selection"] == 2 and res["status_counts"]["completed"] == 2


def test_records_group_by_company_and_awaiting_status_order():
    res = _records(group_by="company", sort="name")
    assert [(r["label"], r["count"]) for r in res["items"]] == [("Acme", 3), ("Beta", 1)]
    assert R.STATUSES.index("awaiting_verification") < R.STATUSES.index("completed")
    assert res["status_counts"]["awaiting_verification"] == 1


# --- Built-in admin events -------------------------------------------------------
def test_builtin_clawback_events_target_admins():
    from app.notification_layer.event_handler import BUILTIN_EVENTS, _render_template
    for name in ("clawback_awaiting_verification", "clawback_verified",
                 "clawback_verification_rejected"):
        ev = BUILTIN_EVENTS[name]
        assert (ev["target_type"], ev["target_roles"], ev["delivery_mode"]) == \
            ("role", "admin,super_admin", "push")
        msg = _render_template(ev["default_message_template"], {
            "candidate_name": "Ravi", "job_title": "Sales", "company_name": "Acme",
            "completion_date": "2026-10-26", "note": "Wrong date"})
        assert msg.startswith("Ravi – Sales (Acme): ")


def test_builtin_awaiting_summary_event():
    from app.notification_layer.event_handler import BUILTIN_EVENTS, _render_template
    ev = BUILTIN_EVENTS["clawback_awaiting_verification_summary"]
    assert (ev["target_type"], ev["target_roles"], ev["delivery_mode"]) == \
        ("role", "admin,super_admin", "push")
    assert _render_template(ev["default_title_template"], {"count": 38}) == \
        "38 clawback cases awaiting verification"


# --- Endpoints -------------------------------------------------------------------
def _ctx(admin=False, uid=7):
    from app.dependencies.tenant_auth import AuthCtx
    from app.whatsapp_layer.api import health_checks_api as api
    return AuthCtx(user_id=uid, organization_id=ORG, role_id=2, role_name="Recruiter",
                   role_type="user", permissions={api.VIEW}, is_super_admin=False,
                   is_admin=admin, token="t")


def test_records_endpoint_date_filter_and_validation(monkeypatch):
    from fastapi import HTTPException
    from app.whatsapp_layer.api import health_checks_api as api
    from app.whatsapp_layer.schemas import DashboardRecords
    monkeypatch.setattr(api.dashboard_data, "build_dashboard",
                        lambda db, org, scope, refresh_checks=True: {"cases": CASES, "offers": []})
    out = api.clawback_dashboard_records(
        DashboardRecords(ids=[1, 2, 3, 4], date_field="completed_on", date_from="2026-11-01",
                         date_to="2026-11-30"), None, _ctx(admin=True), None)
    assert [c["candidate_job_id"] for c in out["items"]] == [2]
    for bad in ({"date_field": "created"}, {"date_from": "2026-11-01"},
                {"date_field": "joined_at", "date_from": "2026-11-02", "date_to": "2026-11-01"}):
        with pytest.raises(HTTPException) as err:
            api.clawback_dashboard_records(DashboardRecords(ids=[1], **bad), None,
                                           _ctx(admin=True), None)
        assert err.value.status_code == 422


def test_timeline_endpoint_scopes_org_and_team(wa_db, monkeypatch):
    from fastapi import HTTPException
    from app.whatsapp_layer.api import health_checks_api as api
    monkeypatch.setattr("app.whatsapp_layer.people.user_names", lambda _db, ids: {})
    monkeypatch.setattr(api.clients, "fetch_clawback_events", lambda c, j, o: [
        {"at": "2026-08-20T06:00:00Z", "kind": "state", "title": "Joined", "status": "joined"}])
    monkeypatch.setattr(api, "_subordinates", lambda org, uid: set())
    _check(wa_db, 1, date(2026, 9, 1), "missed", rec=7)

    monkeypatch.setattr(api, "_case_owner", lambda db, c, j: (ORG, 7))
    out = api.clawback_timeline("C1", 9, None, _ctx(), wa_db)
    assert [i["kind"] for i in out["items"]] == ["state", "checkin"]
    with pytest.raises(HTTPException) as err:              # someone else's case
        monkeypatch.setattr(api, "_case_owner", lambda db, c, j: (ORG, 99))
        api.clawback_timeline("C2", 9, None, _ctx(), wa_db)
    assert err.value.status_code == 403
    with pytest.raises(HTTPException) as err:              # another org's job
        monkeypatch.setattr(api, "_case_owner", lambda db, c, j: (ORG + 1, 7))
        api.clawback_timeline("C1", 9, None, _ctx(admin=True), wa_db)
    assert err.value.status_code == 404



def test_timeline_says_when_a_check_was_recorded_late_and_what_covered_the_missed_ones(wa_db, monkeypatch):
    """RUTIK KAMBLE (prod, 23 Dec): day 7 and day 8 recorded weeks late, the
    later ones closed by that call. The history must say so."""
    db = wa_db
    monkeypatch.setattr("app.whatsapp_layer.people.user_names", lambda _db, ids: {7: "Khushi"})
    _check(db, 1, date(2026, 11, 7), "done", day=7, outcome="engaged", recorded_by=7,
           recorded_at=datetime(2026, 12, 23, 12, 58))          # 18:28 IST
    _check(db, 1, date(2026, 11, 8), "done", day=8, outcome="not_reachable", recorded_by=7,
           recorded_at=datetime(2026, 12, 23, 12, 58, 30))
    _check(db, 1, date(2026, 11, 15), "cancelled", day=15, cancelled_reason="superseded")
    _check(db, 1, date(2026, 12, 30), "done", day=60, outcome="engaged", recorded_by=7,
           recorded_at=datetime(2026, 12, 30, 5, 0))            # on its day
    data = TL.build_timeline(db, ORG, "C1", 9, fetch_job_events=lambda c, j, o: [],
                             fetch_case_item=lambda o, cj: None)
    checks = {i["day_number"]: i for i in data["items"] if i["kind"] == "checkin"}
    assert checks[7]["late_days"] == 46 and checks[7]["recorded_on"] == "2026-12-23"
    assert checks[7]["detail"] == "Recorded 46 days late, on 23 Dec 2026"
    assert checks[7]["recorded_by_name"] == "Khushi"
    assert checks[15]["status"] == "missed" and checks[15]["covered_by"]["recorded_on"] == "2026-12-23"
    assert checks[15]["covered_by"]["late_days"] == 38
    assert checks[15]["detail"] == "Not recorded on its day. Covered by the call on 23 Dec 2026"
    assert checks[60]["late_days"] == 0 and checks[60]["detail"] is None
    outcome7 = next(i for i in data["items"] if i["kind"] == "outcome" and i["day_number"] == 7)
    assert outcome7["late_days"] == 46
    assert data["rules"]["missed_cutoff"] == "23:00"
