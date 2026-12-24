"""Clawback health checks, clawback summary and team health —
/status/clawback-notifications/health-checks, /clawback-summary, /team-health
(contract §2.9).

Visibility: admin tier sees the whole org; everyone else sees their own
checks plus their hierarchy subordinates' (Org Service §3.2). If the Org
Service is down, non-admins fall back to their own checks only.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Set

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.database_Layer.db_config import get_db
from app.dependencies.tenant_auth import AuthCtx, get_auth_ctx
from app.whatsapp_layer import clients, people
from app.whatsapp_layer import clawback_engine as E
from app.whatsapp_layer import digest_engine as D
from app.whatsapp_layer.api.common import get_scoped, paginate, read_org, unprocessable
from app.whatsapp_layer.models import ClawbackHealthCheck as H, WhatsAppMessageLog as L
from app.whatsapp_layer import clawback_dashboard as dashboard_data, sender, today as today_list
from app.whatsapp_layer import clawback_records as R
from app.whatsapp_layer import clawback_timeline as clawback_timeline_data
from app.whatsapp_layer.schemas import DashboardRecords, HealthCheckRecord, TodayMessage, TodayNotify

logger = logging.getLogger("app_logger")
router = APIRouter()

VIEW = "clawback_health_checks.view"
RECORD = "clawback_health_checks.record"
OUTCOMES = ("engaged", "at_risk", "not_reachable", "dropped")
PERIOD_DAYS = {"today": 1, "7d": 7, "30d": 30}


def _subordinates(org: int, user_id: int) -> Set[int]:
    try:
        rec = clients.subordinates_of(org, user_id)
        return {int(x) for x in (rec or {}).get("subordinate_user_ids") or []}
    except Exception as exc:
        logger.warning("Org service subordinates lookup failed for user %s: %s", user_id, exc)
        return set()


_OWNER_SQL = text("""
    SELECT c.assigned_to, c.created_by FROM candidate_jobs cj
      JOIN candidates c ON c.candidate_id = cj.candidate_id
     WHERE cj.id = :cj LIMIT 1
""")


def _current_owner(db: Session, candidate_job_id: int) -> Optional[int]:
    """The case's recruiter now, as the dashboard shows it (assigned_to, else created_by)."""
    try:
        row = db.execute(_OWNER_SQL, {"cj": candidate_job_id}).first()
    except Exception as exc:
        logger.warning("Owner lookup failed for candidate_job %s: %s", candidate_job_id, exc)
        return None
    rid = row and (row[0] or row[1])
    return int(rid) if rid else None


def visible_recruiters(ctx: AuthCtx, org: int) -> Optional[Set[int]]:
    """None = whole org (admin tier); else self + subordinates."""
    if ctx.is_admin_tier:
        return None
    return {int(ctx.user_id)} | _subordinates(org, ctx.user_id)


def _iso(dt) -> Optional[str]:
    return dt.replace(microsecond=0).isoformat() + "Z" if isinstance(dt, datetime) else None


def serialize_checks(db: Session, rows: List[H]) -> List[Dict[str, Any]]:
    names = people.user_names(db, [r.recruiter_user_id for r in rows] + [r.recorded_by for r in rows])
    return [{
        "id": r.id, "candidate_job_id": r.candidate_job_id,
        "candidate_job_status_id": r.candidate_job_status_id, "candidate_id": r.candidate_id,
        "candidate_name": r.candidate_name, "job_id": r.job_id, "job_title": r.job_title,
        "company_name": r.company_name, "recruiter_user_id": r.recruiter_user_id,
        "recruiter_name": names.get(r.recruiter_user_id), "rule_id": r.rule_id,
        "stage_label": r.stage_label, "day_number": r.day_number,
        "due_date": r.due_date.isoformat() if r.due_date else None, "status": r.status,
        "outcome": r.outcome, "notes": r.notes, "recorded_by": r.recorded_by,
        "recorded_by_name": names.get(r.recorded_by), "recorded_at": _iso(r.recorded_at),
    } for r in rows]


def _today(db: Session, org: int) -> date:
    st = E.get_settings(db, org)
    return E.local_now(st.timezone).date()


@router.get("/health-checks")
def list_health_checks(status: Optional[str] = Query(None),
                       due_from: Optional[date] = Query(None), due_to: Optional[date] = Query(None),
                       job_id: Optional[int] = Query(None),
                       candidate_job_id: Optional[int] = Query(None),
                       recruiter_user_id: Optional[int] = Query(None),
                       mine: bool = Query(False),
                       page: int = Query(1, ge=1), limit: int = Query(25, ge=1, le=100),
                       organization_id: Optional[int] = Query(None),
                       ctx: AuthCtx = Depends(get_auth_ctx), db: Session = Depends(get_db)):
    ctx.require(VIEW)
    org = read_org(organization_id, ctx)
    q = db.query(H).filter(H.organization_id == org)
    if mine:
        q = q.filter(H.recruiter_user_id == ctx.user_id)
    else:
        visible = visible_recruiters(ctx, org)
        if visible is not None:
            q = q.filter(H.recruiter_user_id.in_(list(visible)))
    if status:
        q = q.filter(H.status == status)
    if due_from:
        q = q.filter(H.due_date >= due_from)
    if due_to:
        q = q.filter(H.due_date <= due_to)
    if job_id:
        q = q.filter(H.job_id == job_id)
    if candidate_job_id:
        q = q.filter(H.candidate_job_id == candidate_job_id)
    if recruiter_user_id:
        q = q.filter(H.recruiter_user_id == recruiter_user_id)
    rows, pagination = paginate(q.order_by(H.due_date.desc(), H.id.desc()), page, limit)
    return {"data": serialize_checks(db, rows), "pagination": pagination}


@router.get("/health-checks/{check_id}")
def get_health_check(check_id: int, ctx: AuthCtx = Depends(get_auth_ctx), db: Session = Depends(get_db)):
    """One check, for a link that opens it in check-ins."""
    ctx.require(VIEW)
    chk = get_scoped(db, H, check_id, ctx, soft_delete=False)
    visible = visible_recruiters(ctx, chk.organization_id)
    if visible is not None and chk.recruiter_user_id not in visible:
        raise HTTPException(403, "This check belongs to someone outside your team")
    return serialize_checks(db, [chk])[0]


@router.put("/health-checks/{check_id}")
def record_health_check(check_id: int, body: HealthCheckRecord,
                        ctx: AuthCtx = Depends(get_auth_ctx), db: Session = Depends(get_db)):
    ctx.require(RECORD)
    chk = get_scoped(db, H, check_id, ctx, soft_delete=False)
    if body.outcome not in OUTCOMES:
        unprocessable([{"field": "outcome", "message": f"Must be one of {', '.join(OUTCOMES)}"}])
    # The candidate may have moved to another recruiter after this check was made;
    # the case's current recruiter (and their managers) may then record it too.
    owner = _current_owner(db, chk.candidate_job_id)
    if not ctx.is_admin_tier and ctx.user_id not in (chk.recruiter_user_id, owner):
        allowed = {r for r in (chk.recruiter_user_id, owner) if r}
        if not allowed & _subordinates(chk.organization_id, ctx.user_id):
            raise HTTPException(403, "Only the recruiter, their managers or an admin can record this check")
    if chk.status == "cancelled":
        raise HTTPException(409, "This health check was cancelled")
    if owner and owner != chk.recruiter_user_id:
        chk.recruiter_user_id = owner
    chk.status = "done"
    chk.outcome = body.outcome
    chk.notes = body.notes
    chk.recorded_by = ctx.user_id
    chk.recorded_at = datetime.utcnow()
    supersede_earlier_checks(db, chk, _today(db, chk.organization_id))
    db.commit()
    db.refresh(chk)
    return serialize_checks(db, [chk])[0]


def supersede_earlier_checks(db: Session, chk, today: date) -> int:
    """A call made today covers every check of the case that is still open
    and due by today, so those stop showing as overdue. Later checks stay."""
    n = 0
    for other in (db.query(H).filter(H.candidate_job_id == chk.candidate_job_id,
                                     H.organization_id == chk.organization_id,
                                     H.id != chk.id, H.status.in_(("pending", "missed")),
                                     H.due_date <= today).all()):
        other.status, other.cancelled_reason = "cancelled", "superseded"
        n += 1
    return n


def _require_manager_of(ctx: AuthCtx, org: int, recruiter_user_id: int) -> None:
    visible = visible_recruiters(ctx, org)
    if visible is not None and (recruiter_user_id == ctx.user_id or recruiter_user_id not in visible):
        raise HTTPException(403, "Only this recruiter's managers or an admin can do this")


@router.get("/today")
def today_checkins(date_from: Optional[date] = Query(None), date_to: Optional[date] = Query(None),
                   organization_id: Optional[int] = Query(None),
                   ctx: AuthCtx = Depends(get_auth_ctx), db: Session = Depends(get_db)):
    """Today's check-ins and earlier open ones, grouped by recruiter (contract §6.7)."""
    ctx.require(VIEW)
    org = read_org(organization_id, ctx)
    visible = visible_recruiters(ctx, org)
    try:
        data = today_list.build_today(db, org, visible, date_from, date_to)
    except clients.ServiceClientError as exc:
        raise HTTPException(502, str(exc))
    for g in data["groups"]:
        rid = g["recruiter_user_id"]
        g["can_message"] = bool(rid) and (visible is None or (rid != ctx.user_id and rid in visible))
    return data


@router.get("/dashboard")
def clawback_dashboard(organization_id: Optional[int] = Query(None),
                       ctx: AuthCtx = Depends(get_auth_ctx), db: Session = Depends(get_db)):
    """Every clawback case the viewer may see, with alerts (contract §6.8)."""
    ctx.require(VIEW)
    org = read_org(organization_id, ctx)
    try:
        return dashboard_data.build_dashboard(db, org, visible_recruiters(ctx, org))
    except clients.ServiceClientError as exc:
        raise HTTPException(502, str(exc))


@router.post("/dashboard/records")
def clawback_dashboard_records(body: DashboardRecords, organization_id: Optional[int] = Query(None),
                               ctx: AuthCtx = Depends(get_auth_ctx), db: Session = Depends(get_db)):
    """The candidates behind a dashboard number, filtered, searched, sorted,
    grouped and paged (contract §6.11)."""
    ctx.require(VIEW)
    org = read_org(body.organization_id or organization_id, ctx)
    errs = []
    if body.group_by not in R.GROUP_BYS:
        errs.append({"field": "group_by", "message": f"One of {', '.join(R.GROUP_BYS)}"})
    sorts = R.SORTS if body.group_by == "candidate" else R.GROUP_SORTS
    if body.sort and body.sort not in sorts:
        errs.append({"field": "sort", "message": f"One of {', '.join(sorts)}"})
    bad = [s for s in body.statuses if s not in R.STATUSES]
    if bad:
        errs.append({"field": "statuses", "message": f"Unknown: {', '.join(bad)}"})
    if body.date_field and body.date_field not in R.DATE_FIELDS:
        errs.append({"field": "date_field", "message": f"One of {', '.join(R.DATE_FIELDS)}"})
    if (body.date_from or body.date_to) and not body.date_field:
        errs.append({"field": "date_field", "message": "Required with date_from / date_to"})
    if body.date_from and body.date_to and body.date_to < body.date_from:
        errs.append({"field": "date_to", "message": "Must be on or after date_from"})
    if errs:
        unprocessable(errs)
    try:
        data = dashboard_data.build_dashboard(db, org, visible_recruiters(ctx, org),
                                              refresh_checks=False)
    except clients.ServiceClientError as exc:
        raise HTTPException(502, str(exc))
    return R.records(data["cases"] + data["offers"], body.ids,
                     filters={d: getattr(body, d) for d in R.DIMENSIONS},
                     statuses=body.statuses, search=body.search, group_by=body.group_by,
                     sort=body.sort or sorts[0], page=body.page, page_size=body.page_size,
                     date_field=body.date_field, date_from=body.date_from, date_to=body.date_to)


_CASE_SQL = text("""
    SELECT j.organization_id, c.assigned_to, c.created_by
      FROM job_openings j
      LEFT JOIN candidate_jobs cj ON cj.job_id = j.id AND cj.candidate_id = :cand
      LEFT JOIN candidates c ON c.candidate_id = cj.candidate_id
     WHERE j.id = :job LIMIT 1
""")


def _case_owner(db: Session, candidate_id: str, job_id: int):
    """(organization_id, recruiter) of a case from the shared database, or None
    when it can't be read."""
    try:
        row = db.execute(_CASE_SQL, {"cand": candidate_id, "job": job_id}).first()
    except Exception as exc:
        db.rollback()
        logger.warning("Timeline: case lookup failed for %s/%s: %s", candidate_id, job_id, exc)
        return None
    if row is None:
        return (None, None)
    rid = row[1] or row[2]
    return (int(row[0]) if row[0] is not None else None, int(rid) if rid else None)


@router.get("/timeline")
def clawback_timeline(candidate_id: str = Query(..., min_length=1, max_length=64),
                      job_id: int = Query(..., ge=1),
                      organization_id: Optional[int] = Query(None),
                      ctx: AuthCtx = Depends(get_auth_ctx), db: Session = Depends(get_db)):
    """One case's history, oldest first: check-ins and outcomes, WhatsApp
    messages, and the job service's remarks and state changes."""
    ctx.require(VIEW)
    org = read_org(organization_id, ctx)
    owner = _case_owner(db, candidate_id, job_id)
    if owner is not None and owner[0] is not None and owner[0] != org:
        raise HTTPException(404, "Case not found")
    visible = visible_recruiters(ctx, org)
    if visible is not None:
        recs = {owner[1]} if owner and owner[1] else set()
        recs |= {r for (r,) in db.query(H.recruiter_user_id).filter(
            H.organization_id == org, H.candidate_id == candidate_id, H.job_id == job_id).distinct()}
        if not (recs & visible):
            raise HTTPException(403, "This case belongs to someone outside your team")
    data = clawback_timeline_data.build_timeline(db, org, candidate_id, job_id)
    if owner is None or owner[0] is None:
        # Ownership unknown: only show the job service's part next to our own records.
        if not any(i["kind"] in ("checkin", "outcome", "message") for i in data["items"]):
            data["items"] = []
    return data


@router.post("/today/notify")
def today_notify(body: TodayNotify, organization_id: Optional[int] = Query(None),
                 ctx: AuthCtx = Depends(get_auth_ctx), db: Session = Depends(get_db)):
    ctx.require(RECORD)
    org = read_org(organization_id, ctx)
    _require_manager_of(ctx, org, body.recruiter_user_id)
    try:
        log = today_list.send_prompt(db, org, body.recruiter_user_id, ctx.user_id)
    except clients.ServiceClientError as exc:
        raise HTTPException(502, str(exc))
    if log is None:
        raise HTTPException(409, "This recruiter has nothing open today")
    return sender.serialize_log(log)


@router.post("/today/message")
def today_message(body: TodayMessage, organization_id: Optional[int] = Query(None),
                  ctx: AuthCtx = Depends(get_auth_ctx), db: Session = Depends(get_db)):
    ctx.require(RECORD)
    org = read_org(organization_id, ctx)
    _require_manager_of(ctx, org, body.recruiter_user_id)
    return sender.serialize_log(
        today_list.send_note(db, org, body.recruiter_user_id, ctx.user_id, body.message))


@router.get("/clawback-summary")
def clawback_summary(candidate_job_ids: str = Query(...),
                     organization_id: Optional[int] = Query(None),
                     ctx: AuthCtx = Depends(get_auth_ctx), db: Session = Depends(get_db)):
    ctx.require(VIEW)
    org = read_org(organization_id, ctx)
    try:
        ids = sorted({int(x) for x in candidate_job_ids.split(",") if x.strip()})
    except ValueError:
        unprocessable([{"field": "candidate_job_ids", "message": "Comma-separated integers"}])
    if len(ids) > 500:
        unprocessable([{"field": "candidate_job_ids", "message": "At most 500 ids"}])
    if not ids:
        return {"items": []}
    today = _today(db, org)

    try:
        items = {int(i["candidate_job_id"]): i for i in
                 clients.fetch_active_clawbacks(org).get("items") or []
                 if int(i.get("candidate_job_id") or 0) in ids}
    except Exception as exc:
        logger.warning("clawback-summary: job service unavailable (%s); next_reminder_date omitted", exc)
        items = None
    rules = [E.as_rule_spec(r) for r in E.active_rules(db, org)]
    working_days = E.get_settings(db, org).working_days or E.DEFAULT_WORKING_DAYS

    logs = (db.query(L).filter(L.organization_id == org, L.candidate_job_id.in_(ids))
            .order_by(L.id.desc()).all())
    last_log: Dict[int, L] = {}
    sent_today: Set[int] = set()
    for lg in logs:
        last_log.setdefault(lg.candidate_job_id, lg)
    checks = db.query(H).filter(H.organization_id == org, H.candidate_job_id.in_(ids)).all()
    today_check = {c.candidate_job_id: c for c in checks if c.due_date == today}
    open_checks: Dict[int, int] = {}
    for c in checks:
        if c.status in ("pending", "missed") and not (
                items is not None and today_list.open_check_is_stale(
                    c.status, c.due_date, c.candidate_job_id, items, today)):
            open_checks[c.candidate_job_id] = open_checks.get(c.candidate_job_id, 0) + 1
        if c.due_date == today:
            sent_today.add(c.candidate_job_id)

    out = []
    for cj in ids:
        nxt = None
        if items and cj in items:
            # Today's reminder is "next" until today's check exists.
            start = today + timedelta(days=1) if cj in sent_today else today
            d = E.next_reminder_date(rules, items[cj], start, working_days=working_days)
            nxt = d.isoformat() if d else None
        lg, chk = last_log.get(cj), today_check.get(cj)
        out.append({
            "candidate_job_id": cj,
            "next_reminder_date": nxt,
            "last_message": ({"id": lg.id, "status": lg.status,
                              "sent_at": _iso(lg.sent_at or lg.submitted_at)} if lg else None),
            "today_check": ({"id": chk.id, "status": chk.status, "outcome": chk.outcome}
                            if chk else None),
            "open_checks": open_checks.get(cj, 0),
        })
    return {"items": out}


@router.get("/team-health")
def team_health(period: str = Query("7d"), organization_id: Optional[int] = Query(None),
                ctx: AuthCtx = Depends(get_auth_ctx), db: Session = Depends(get_db)):
    ctx.require(VIEW)
    if period not in PERIOD_DAYS:
        unprocessable([{"field": "period", "message": "Must be today, 7d or 30d"}])
    org = read_org(organization_id, ctx)
    today = _today(db, org)
    start = today - timedelta(days=PERIOD_DAYS[period] - 1)
    scope = visible_recruiters(ctx, org)

    try:
        items = clients.fetch_active_clawbacks(org).get("items") or []
    except Exception as exc:
        logger.warning("team-health: job service unavailable (%s); clawback counts omitted", exc)
        items = []
    rules = [E.as_rule_spec(r) for r in E.active_rules(db, org)]
    checks = D.check_dicts(db, org, start)
    agg = D.aggregate(scope, items, checks, rules, today, start)

    if scope is None:
        rec_ids = set(agg["recruiters"]) | {E.recruiter_for(i, True) for i in items} - {None}
        label = f"Whole organisation ({len(rec_ids)} recruiter{'s' if len(rec_ids) != 1 else ''})"
    else:
        label = D.scope_label(len(scope - {ctx.user_id}))
    names = people.user_names(db, list(agg["recruiters"]))
    recruiters = sorted(({"user_id": uid, "name": names.get(uid), **v}
                         for uid, v in agg["recruiters"].items()),
                        key=lambda r: (-r["missed"], -r["due"], r["name"] or ""))
    at_risk_rows = (db.query(H).filter(H.id.in_(agg["at_risk_check_ids"]))
                    .order_by(H.due_date.desc()).all() if agg["at_risk_check_ids"] else [])
    rec_names = people.user_names(db, [E.recruiter_for(i, True) for i in agg["ending_soon_items"]])
    ending = sorted(({"candidate_job_id": i.get("candidate_job_id"),
                      "candidate_name": i.get("candidate_name"), "job_title": i.get("job_title"),
                      "clawback_completion_date": str(E.completion_date_of(i)),
                      "recruiter_name": rec_names.get(E.recruiter_for(i, True))}
                     for i in agg["ending_soon_items"]),
                    key=lambda x: x["clawback_completion_date"])
    return {"scope_label": label, "period": period, "totals": agg["totals"],
            "by_stage": agg["by_stage"], "recruiters": recruiters,
            "at_risk": serialize_checks(db, at_risk_rows), "ending_soon": ending}
