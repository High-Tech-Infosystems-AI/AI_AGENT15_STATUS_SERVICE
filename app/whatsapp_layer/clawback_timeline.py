"""One clawback case's history as a single timeline, oldest first:
health checks (due, outcome, missed / cancelled), WhatsApp messages for the
case, and the job service's remarks and state changes (joined, awaiting
verification, verified, rejected, dropped).

Item shape: {"at": iso, "kind": "message"|"checkin"|"outcome"|"remark"|"state",
"title": str, "detail": str|None, "actor": {"id", "name"}|None, "status": str|None}.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, time, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

logger = logging.getLogger("app_logger")

KINDS = ("message", "checkin", "outcome", "remark", "state")
# Same instant: the check falls due, then messages about it, then what was recorded.
_KIND_ORDER = {"state": 0, "checkin": 1, "message": 2, "outcome": 3, "remark": 4}
MAX_LOGS = 500

_MESSAGE_TITLES = {
    "reminder": "Check-in reminder sent",
    "batch_reminder": "Daily check-in list sent",
    "final_validation": "Cooling period completed message sent",
    "manual": "Reminder sent manually",
}
_OUTCOME_LABELS = {"engaged": "Engaged", "at_risk": "At risk", "not_reachable": "Not reachable",
                   "dropped": "Dropped"}
_CANCEL_LABELS = {"completed": "case completed", "verified": "case completed",
                  "rejected": "candidate rejected", "dropped": "candidate dropped",
                  "case_closed": "case closed", "period_ended": "clawback period ended",
                  "joined": "joining details changed", "joined_updated": "joining details changed",
                  "superseded": "covered by a later call"}


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value.replace(microsecond=0).isoformat() + "Z"
    if isinstance(value, date):
        return datetime.combine(value, time(0, 0)).isoformat() + "Z"
    return str(value)


def _sort_key(item: Dict[str, Any]):
    """Chronological; ISO strings with or without Z / offset compare by instant."""
    raw = str(item.get("at") or "")
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        key = dt.astimezone(timezone.utc).replace(tzinfo=None)
    except ValueError:
        key = datetime.max
    return (key, _KIND_ORDER.get(item.get("kind"), 9))


def sort_items(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted((i for i in items if i.get("at")), key=_sort_key)


def _actor(uid: Optional[int], names: Dict[int, str]) -> Optional[Dict[str, Any]]:
    return {"id": int(uid), "name": names.get(int(uid))} if uid else None


def _local_date(value: Optional[datetime], tz_name: Optional[str]) -> Optional[date]:
    """A naive-UTC timestamp's day in the org's timezone."""
    if value is None:
        return None
    from app.whatsapp_layer.clawback_engine import local_now
    return local_now(tz_name, value).date()


def check_items(checks, names: Dict[int, str], tz_name: Optional[str] = None,
                cutoff: str = "23:00") -> List[Dict[str, Any]]:
    """Each check as "due" (and, once recorded, "outcome") items. A check
    recorded after its due date says how many days late; one closed by a later
    call says which call covered it."""
    out: List[Dict[str, Any]] = []
    done = sorted(((c, _local_date(c.recorded_at, tz_name)) for c in checks
                   if c.status == "done" and c.recorded_at),
                  key=lambda x: x[0].recorded_at)
    for c in checks:
        label = c.stage_label or "Check-in"
        day = f" (day {c.day_number})" if c.day_number is not None else ""
        detail = None
        status = c.status
        recorded_on = _local_date(c.recorded_at, tz_name) if c.status == "done" else None
        late_days = ((recorded_on - c.due_date).days
                     if recorded_on and c.due_date and recorded_on > c.due_date else 0)
        covered = None
        if c.status == "cancelled" and c.cancelled_reason == "superseded":
            # Not called on its day; a later call covered it. It still counts as missed.
            by = next(((d, on) for d, on in done if d.id != c.id and on and c.due_date and on >= c.due_date),
                      None)
            if by:
                covered = {"check_id": by[0].id, "day_number": by[0].day_number,
                           "recorded_on": by[1].isoformat(),
                           "late_days": (by[1] - c.due_date).days if c.due_date else None}
            status = "missed"
            detail = (f"Not recorded on its day. Covered by the call on {by[1].strftime('%d %b %Y')}"
                      if by else "Not recorded on time. Covered by a later call")
        elif c.status == "cancelled":
            reason = c.cancelled_reason or ""
            detail = f"Cancelled: {_CANCEL_LABELS.get(reason, reason or 'no reason given')}"
        elif c.status == "missed":
            detail = f"Not recorded by {cutoff} on its due date"
        elif late_days:
            detail = f"Recorded {late_days} day{'s' if late_days != 1 else ''} late, on {recorded_on.strftime('%d %b %Y')}"
        timing = {"recorded_at": _iso(c.recorded_at) if c.status == "done" else None,
                  "recorded_on": recorded_on.isoformat() if recorded_on else None,
                  "recorded_by_name": names.get(int(c.recorded_by)) if c.recorded_by else None,
                  "late_days": late_days, "covered_by": covered}
        out.append({"at": _iso(c.due_date), "kind": "checkin", "title": f"{label} due{day}",
                    "detail": detail, "actor": _actor(c.recruiter_user_id, names),
                    "status": status, "check_status": c.status,
                    "cancelled_reason": c.cancelled_reason, "check_id": c.id, "day_number": c.day_number,
                    "due_date": c.due_date.isoformat() if c.due_date else None,
                    "label": label, "outcome": c.outcome, **timing})
        if c.status == "done" or c.outcome:
            out.append({"at": _iso(c.recorded_at or c.updated_at or c.due_date), "kind": "outcome",
                        "title": f"{label}: {_OUTCOME_LABELS.get(c.outcome, c.outcome or 'recorded')}",
                        "detail": c.notes or None, "actor": _actor(c.recorded_by, names),
                        "status": c.outcome, "check_id": c.id, "day_number": c.day_number,
                        "due_date": c.due_date.isoformat() if c.due_date else None,
                        "late_days": late_days})
    return out


def message_items(logs) -> List[Dict[str, Any]]:
    out = []
    for lg in logs:
        title = _MESSAGE_TITLES.get(lg.kind, "WhatsApp message")
        if lg.recipient_name:
            title = f"{title} to {lg.recipient_name}"
        detail = lg.rendered_body or (f"Template {lg.template_name}" if lg.template_name else None)
        if lg.status in ("skipped", "failed"):
            why = lg.skip_reason or lg.error_message or lg.error_code
            if why:
                detail = f"{lg.status.capitalize()}: {why}" + (f"\n{detail}" if detail else "")
        out.append({"at": _iso(lg.sent_at or lg.submitted_at or lg.scheduled_for or lg.created_at),
                    "kind": "message", "title": title, "detail": detail,
                    "actor": ({"id": lg.created_by, "name": None} if lg.created_by else None),
                    "status": lg.status})
    return out


def _clean_job_item(it: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(it, dict) or not it.get("at"):
        return None
    kind = it.get("kind") if it.get("kind") in KINDS else "state"
    actor = it.get("actor") if isinstance(it.get("actor"), dict) else None
    return {"at": str(it["at"]), "kind": kind, "title": str(it.get("title") or "-"),
            "detail": it.get("detail"), "actor": actor, "status": it.get("status")}


def period_end_item(item: Optional[Dict[str, Any]], today: date) -> Optional[Dict[str, Any]]:
    """The clawback period's end as a milestone, upcoming or reached."""
    from app.whatsapp_layer.clawback_engine import completion_date_of
    comp = completion_date_of(item) if item else None
    if not comp:
        return None
    ahead = comp > today
    return {"at": _iso(comp), "kind": "state", "milestone": True,
            "title": "Clawback period ends" if ahead else "Clawback period ended",
            "detail": f"{(comp - today).days} days to go" if ahead else None,
            "actor": None, "status": "upcoming" if ahead else None}


def build_timeline(db: Session, org: int, candidate_id: str, job_id: int,
                   fetch_job_events=None, fetch_case_item=None,
                   today: Optional[date] = None) -> Dict[str, Any]:
    """Local checks + messages for the case, merged with the job service's
    events. The job service failing leaves its part out (logged)."""
    from app.whatsapp_layer import clients, people
    from app.whatsapp_layer.models import ClawbackHealthCheck as H, WhatsAppMessageLog as L

    checks = (db.query(H).filter(H.organization_id == org, H.candidate_id == str(candidate_id),
                                 H.job_id == int(job_id)).all())
    check_ids = {c.id for c in checks}
    logs = (db.query(L).filter(L.organization_id == org, L.candidate_id == str(candidate_id),
                               L.job_id == int(job_id))
            .order_by(L.id.desc()).limit(MAX_LOGS).all())
    seen = {lg.id for lg in logs}
    if check_ids:
        # Daily lists name several candidates: the ones covering this case's checks.
        first_due = min(c.due_date for c in checks)
        batch = (db.query(L).filter(L.organization_id == org, L.kind == "batch_reminder",
                                    L.created_at >= datetime.combine(first_due, time(0, 0)),
                                    L.recipient_user_id.in_({c.recruiter_user_id for c in checks
                                                             if c.recruiter_user_id} or {0}))
                 .order_by(L.id.desc()).limit(MAX_LOGS).all())
        logs += [lg for lg in batch if lg.id not in seen
                 and check_ids & {int(x) for x in (lg.health_check_ids or []) if str(x).isdigit()}]
    names = people.user_names(db, [c.recruiter_user_id for c in checks]
                              + [c.recorded_by for c in checks] + [lg.created_by for lg in logs])
    from app.whatsapp_layer.clawback_engine import get_settings
    st = get_settings(db, org, create=False)
    tz_name = getattr(st, "timezone", None)
    cutoff = getattr(st, "missed_check_cutoff_time", None) or "23:00"
    items = check_items(checks, names, tz_name, cutoff) + message_items(logs)
    for it in items:
        if it["kind"] == "message" and it["actor"]:
            it["actor"]["name"] = names.get(it["actor"]["id"])

    fetch = fetch_job_events or clients.fetch_clawback_events
    job_ok = True
    try:
        for raw in fetch(candidate_id, job_id, org) or []:
            clean = _clean_job_item(raw)
            if clean:
                items.append(clean)
    except Exception as exc:
        job_ok = False
        logger.warning("Clawback timeline: job service events unavailable for %s/%s: %s",
                       candidate_id, job_id, exc)
    for it in items:
        if it["kind"] == "state":
            it.setdefault("milestone", True)
    cj = next((c.candidate_job_id for c in checks if c.candidate_job_id), None)
    if cj:
        try:
            item = (fetch_case_item or clients.fetch_clawback_item)(org, cj)
            end = period_end_item(item, today or datetime.utcnow().date())
            if end and not any(i["kind"] == "state" and i["title"].startswith(("Completion verified", "Dropped"))
                               for i in items):
                items.append(end)
        except Exception as exc:
            logger.info("Clawback timeline: no period end for %s/%s: %s", candidate_id, job_id, exc)
    return {"items": sort_items(items), "job_events_available": job_ok,
            # How check-ins turn missed / overdue, for the history to explain itself.
            "rules": {"missed_cutoff": cutoff, "timezone": tz_name}}
