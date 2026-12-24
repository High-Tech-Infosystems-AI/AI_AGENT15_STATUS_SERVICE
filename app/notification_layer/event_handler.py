"""
Auto-Notification Event Handler.

Processes event triggers from other microservices:
1. Looks up the event config in notification_events table
2. Renders title/message from templates + data
3. Resolves target users based on event config + data
4. Creates the notification(s) + recipients — primary + optional banner
5. Publishes to Redis for real-time delivery (type: notification | banner | log)
6. Invalidates unread caches
"""

import logging
from datetime import datetime, timedelta
from typing import Optional, Tuple, List

from sqlalchemy.orm import Session

from app.notification_layer import store, redis_manager
from app.notification_layer.store import TargetValidationError
from app.notification_layer.models import NotificationEvent, Notification

logger = logging.getLogger("app_logger")

# Default banner TTL when event config doesn't override it
DEFAULT_BANNER_EXPIRES_HOURS = 24

# Target types whose recipient set spans an entire tenant (or the platform).
# For these, a missing organization_id means recipient resolution would run
# platform-wide and leak the notification into EVERY org — so we fail closed
# (skip + warn) rather than send.
ORG_SCOPED_TARGETS = {"all", "role"}


# Events with no row in notification_events that still notify. Missing keys
# take the defaults in handle_event (user target, push, campaigns domain).
# Clawback verification (job service): org-scoped, to the org's admins and
# super admins. `candidate_rejected` (reason dropped included) is configured in
# notification_events and already goes to admins / super admins.
_CLAWBACK_ADMINS = {
    "target_type": "role",
    "target_roles": "admin,super_admin",
    "delivery_mode": "push",
    "domain_type": "jobs",
    "visibility": "restricted",
    "priority": "medium",
    "source_service": "job-service",
}
BUILTIN_EVENTS = {
    "clawback_awaiting_verification": {
        **_CLAWBACK_ADMINS,
        "default_title_template": "Clawback awaiting verification: {candidate_name}",
        "default_message_template": "{candidate_name} – {job_title} ({company_name}): {user_name} marked the "
                                    "clawback completed on {completion_date}. Please verify or reject it.",
    },
    # One digest per org when a sweep moves many cases at once (first run
    # after deploy, or after downtime) instead of one push per case.
    "clawback_awaiting_verification_summary": {
        **_CLAWBACK_ADMINS,
        "default_title_template": "{count} clawback cases awaiting verification",
        "default_message_template": "{count} clawbacks were marked completed. "
                                    "Open Clawbacks → Awaiting verification to review them.",
    },
    # To the recruiter who owns the candidate (job service sends `user_ids`):
    # the period ended, so they mark it completed and an admin verifies it.
    "clawback_period_over": {
        **_CLAWBACK_ADMINS,
        "target_type": "user",
        "target_roles": None,
        "default_title_template": "Clawback period over: {candidate_name}",
        "default_message_template": "{candidate_name} – {job_title} ({company_name}): the clawback period "
                                    "ended on {completion_date}. Open Clawbacks → Period over and mark it "
                                    "completed so an admin can verify it.",
    },
    "clawback_period_over_summary": {
        **_CLAWBACK_ADMINS,
        "target_type": "user",
        "target_roles": None,
        "default_title_template": "{count} clawbacks to mark completed",
        "default_message_template": "The clawback period has ended for {count} of your candidates. "
                                    "Open Clawbacks → Period over to mark them completed.",
    },
    # Drop approval: a recruiter's (or team lead's) Dropped waits for an admin.
    "clawback_drop_requested": {
        **_CLAWBACK_ADMINS,
        "default_title_template": "Drop to approve: {candidate_name}",
        "default_message_template": "{user_name} asked to drop {candidate_name} – {job_title} ({company_name}), "
                                    "dropped on {drop_date}. {note} Open Clawbacks → Drop requests "
                                    "to approve or reject it.",
    },
    "clawback_drop_approved": {
        **_CLAWBACK_ADMINS,
        "target_type": "user",
        "target_roles": None,
        "default_title_template": "Drop approved: {candidate_name}",
        "default_message_template": "{user_name} approved dropping {candidate_name} – {job_title} "
                                    "({company_name}). The clawback is closed.",
    },
    "clawback_drop_rejected": {
        **_CLAWBACK_ADMINS,
        "target_type": "user",
        "target_roles": None,
        "default_title_template": "Drop rejected: {candidate_name}",
        "default_message_template": "{user_name} rejected the drop of {candidate_name} – {job_title} "
                                    "({company_name}). {note} The clawback carries on.",
    },
    "clawback_verified": {
        **_CLAWBACK_ADMINS,
        "default_title_template": "Clawback verified: {candidate_name}",
        "default_message_template": "{candidate_name} – {job_title} ({company_name}): clawback completion "
                                    "verified, completed on {completion_date}.",
    },
    "clawback_verification_rejected": {
        **_CLAWBACK_ADMINS,
        "default_title_template": "Clawback completion rejected: {candidate_name}",
        "default_message_template": "{candidate_name} – {job_title} ({company_name}): the completion request "
                                    "was rejected. Note: {note}",
    },
}


def _extract_org_id(data: dict) -> Optional[int]:
    """Pull organization_id out of an event's data payload, tolerating string
    ints and missing values. Returns None when absent/invalid."""
    raw = (data or {}).get("organization_id")
    if raw is None:
        return None
    try:
        return int(raw)
    except (ValueError, TypeError):
        logger.warning("Event data has non-int organization_id=%r — treating as None", raw)
        return None


def _banner_expiry(event_config_hours: Optional[int] = None) -> datetime:
    """
    Compute banner expiry time for auto-generated banners.

    Rule: all auto-generated banners expire at the NEXT midnight UTC
    (i.e. end of the current day). So every day at 00:00 UTC, yesterday's
    banners are gone — fresh start daily.

    If `event_config_hours` is provided AND > 24, we honor that (for long-lived
    banners like deadline_exceeded that may need 48/72h). Otherwise → next midnight.
    """
    now = datetime.utcnow()
    # Next midnight UTC
    next_midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)

    if event_config_hours and event_config_hours > 24:
        # Longer TTL requested — compute from now + hours, but still floor to midnight
        target = now + timedelta(hours=event_config_hours)
        # Align to that day's midnight
        return (target + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)

    return next_midnight


def _render_template(template: str, data: dict) -> str:
    """Render a template string with data dict using str.format_map with fallback."""
    try:
        class SafeDict(dict):
            def __missing__(self, key):
                return f"{{{key}}}"
        return template.format_map(SafeDict(data))
    except Exception as e:
        logger.warning("Template render error: %s (template=%s)", e, template)
        return template


def _determine_target(
    target_type: str,
    target_roles: Optional[str],
    data: dict,
) -> Tuple[str, Optional[str]]:
    """
    Resolve final (target_type, target_id) for a given configured target.

    The event config has a default target_type (role, job, user, all).
    The data dict can override/provide specific IDs:
      - data.user_id  → personal notification to that user
      - data.job_id   → job-targeted notification
      - data.user_ids → csv of user IDs
    """
    target_id = None

    if target_type == "role":
        target_id = target_roles  # csv of role names

    elif target_type == "user":
        if "user_ids" in data:
            target_id = str(data["user_ids"])
        elif "user_id" in data:
            target_id = str(data["user_id"])

    elif target_type == "job":
        if "job_id" in data:
            target_id = str(data["job_id"])

    elif target_type == "all":
        target_id = None

    return target_type, target_id


def _publish_notification(
    notif: Notification,
    user_ids: List[int],
    event_name: str,
    metadata: dict,
    unread_counts: dict,
    organization_id: Optional[int] = None,
) -> None:
    """Publish a push/log notification to Redis for WS fan-out."""
    payload = {
        "id": notif.id,
        "title": notif.title,
        "message": notif.message,
        "delivery_mode": notif.delivery_mode,  # push | log — ws_manager routes on this
        "domain_type": notif.domain_type,
        "visibility": notif.visibility,
        "priority": notif.priority,
        "source_service": notif.source_service,
        "event_type": event_name,
        "metadata": metadata,
        "created_at": str(notif.created_at),
    }

    # Broadcast (fan-out to ALL connected sockets) only for genuinely
    # platform-wide notifications (no org scope). When the notification is
    # scoped to an org, deliver only to the resolved recipients — otherwise a
    # public/all notification would leak across orgs in real time even though
    # the DB recipients are correctly org-scoped.
    if organization_id is None and (notif.visibility == "public" or notif.target_type == "all"):
        redis_manager.publish_broadcast(payload, user_unread_counts=unread_counts)
    else:
        redis_manager.publish_to_users(user_ids, payload, unread_counts=unread_counts)


def _publish_banner(
    notif: Notification,
    user_ids: List[int],
    event_name: str,
    metadata: dict,
    db: Optional[Session] = None,
) -> None:
    """Publish a banner to Redis for WS fan-out. Routed per-recipient by ws_manager.
    Also publishes per-user banner snapshots so clients have full current state.
    """
    payload = {
        "id": notif.id,
        "title": notif.title,
        "message": notif.message,
        "delivery_mode": "banner",
        "domain_type": notif.domain_type,
        "visibility": notif.visibility,
        "priority": notif.priority,
        "source_service": notif.source_service,
        "event_type": event_name,
        "metadata": metadata,
        "expires_at": str(notif.expires_at) if notif.expires_at else None,
        "created_at": str(notif.created_at),
        "recipient_ids": user_ids,  # ws_manager strips this before forwarding
    }
    redis_manager.publish_banner("create", payload)
    redis_manager.invalidate_banner_cache()

    # Publish full updated snapshots to each affected user
    if db is not None and user_ids:
        snapshots = store.get_active_banners_for_users_bulk(db, user_ids)
        redis_manager.publish_banner_snapshots(snapshots)


def _create_and_publish(
    db: Session,
    *,
    event_config: NotificationEvent,
    event_name: str,
    title: str,
    message: str,
    delivery_mode: str,
    target_type: str,
    target_id: Optional[str],
    metadata: dict,
    expires_at: Optional[datetime] = None,
    organization_id: Optional[int] = None,
) -> Tuple[Notification, List[int]]:
    """Create one notification row + recipients; caller does the publishing."""
    notif, user_ids = store.create_notification(
        db=db,
        title=title,
        message=message,
        delivery_mode=delivery_mode,
        domain_type=event_config.domain_type,
        visibility=event_config.visibility,
        priority=event_config.priority,
        target_type=target_type,
        target_id=target_id,
        source_service=event_config.source_service,
        event_type=event_name,
        metadata=metadata,
        expires_at=expires_at,
        organization_id=organization_id,
    )
    return notif, user_ids


def handle_event(
    db: Session,
    event_name: str,
    data: dict,
) -> Tuple[bool, Optional[int], str]:
    """
    Process an auto-notification event.

    Returns: (success, primary_notification_id_or_None, message)
    """
    # 1. Look up event config (with built-in fallback for per-user campaign AI
    #    events and the clawback verification events)
    event_config = store.get_event_config(db, event_name)
    if not event_config:
        builtin = BUILTIN_EVENTS.get(event_name) or {
            "email_template_ai_ready": {
                "default_title_template": "Email template ready: {template_name}",
                "default_message_template": "Your AI-generated email template \"{template_name}\" has been saved and is ready to review.",
            },
            "email_template_ai_failed": {
                "default_title_template": "Email template generation failed",
                "default_message_template": "AI generation for \"{template_name}\" failed: {error}",
            },
            # Campaign intake: ONE notification per received candidate (campaign service
            # sends `user_ids` as a csv, so each person gets it once). `outcome` is the
            # placement line, e.g. "Placed on Customer Care Exe (82), PC2 Fresher (71)."
            "candidate_received": {
                "default_title_template": "New candidate: {candidate_name}",
                "default_message_template": "{candidate_name} came in through \"{campaign_name}\". {outcome}",
            },
            # Older per-job / per-user events, kept for anything still sending them.
            "candidate_auto_assigned": {
                "default_title_template": "New candidate for {job_title}",
                "default_message_template": "{candidate_name} from \"{campaign_name}\" was placed on {job_title} (match score {score}).",
            },
            "candidate_needs_review": {
                "default_title_template": "Candidate to review: {candidate_name}",
                "default_message_template": "{candidate_name} from \"{campaign_name}\" did not reach the minimum score for any target job. Suggestions: {suggestions}.",
            },
        }.get(event_name)
        if not builtin:
            logger.warning("Unknown or disabled event: %s", event_name)
            return False, None, f"Event '{event_name}' not found or disabled"
        from types import SimpleNamespace
        event_config = SimpleNamespace(**{
            "target_type": "user",
            "target_roles": None,
            "delivery_mode": "push",
            "domain_type": "campaigns",
            "visibility": "private",
            "priority": "normal",
            "source_service": "campaign-service",
            "banner_expires_hours": None,
            "also_banner": 0,
            "banner_title_template": None,
            "banner_message_template": None,
            **builtin,
        })

    metadata = data.copy() if data else {}

    # Tenant scope: org-targeted events MUST carry organization_id in their data
    # payload (the emitting service supplies it). Without it the recipient
    # resolution runs platform-wide and the notification leaks into every org.
    organization_id = _extract_org_id(data)

    # 2. Primary delivery (push | banner | log) ---------------------------------
    title = _render_template(event_config.default_title_template, data)
    message = _render_template(event_config.default_message_template, data)
    target_type, target_id = _determine_target(
        event_config.target_type, event_config.target_roles, data,
    )

    # Fail closed: for tenant-/platform-wide target types we refuse to send
    # without an org scope rather than risk a cross-org leak.
    if organization_id is None and target_type in ORG_SCOPED_TARGETS:
        logger.error(
            "Event '%s' (target_type=%s) arrived with NO organization_id — "
            "SKIPPING to prevent cross-org notification leak. data keys=%s",
            event_name, target_type, list((data or {}).keys()),
        )
        return False, None, (
            f"Event '{event_name}' skipped: organization_id is required for "
            f"target_type='{target_type}' (cross-org leak guard)"
        )

    primary_expires = None
    if event_config.delivery_mode == "banner":
        # Auto-banners expire at next midnight UTC (fresh start every day)
        primary_expires = _banner_expiry(event_config.banner_expires_hours)

    try:
        primary_notif, primary_user_ids = _create_and_publish(
            db,
            event_config=event_config,
            event_name=event_name,
            title=title,
            message=message,
            delivery_mode=event_config.delivery_mode,
            target_type=target_type,
            target_id=target_id,
            metadata=metadata,
            expires_at=primary_expires,
            organization_id=organization_id,
        )
    except TargetValidationError as e:
        db.rollback()
        logger.warning(
            "Event '%s' skipped: %s (target_type=%s, target_id=%s)",
            event_name, e.message, target_type, target_id,
        )
        return False, None, f"Validation failed: {e.message}"

    # Invalidate unread caches BEFORE computing fresh counts
    # (logs don't count toward unread, but we invalidate defensively for push)
    if event_config.delivery_mode == "push":
        redis_manager.invalidate_unread_count(primary_user_ids)

    # Per-mode breakdown so WS clients receive {push, banner, log, total}
    unread_counts = store.get_unread_counts_by_mode_bulk(db, primary_user_ids)

    # Dispatch to the right Redis channel based on delivery_mode
    if event_config.delivery_mode == "banner":
        _publish_banner(primary_notif, primary_user_ids, event_name, metadata, db=db)
    else:
        # push OR log — both go through the per-user/broadcast channel;
        # ws_manager emits type="notification" or type="log" based on
        # the delivery_mode field embedded in the payload.
        _publish_notification(
            primary_notif, primary_user_ids, event_name, metadata, unread_counts,
            organization_id=organization_id,
        )

    # 3. Optional secondary banner ----------------------------------------------
    banner_id = None
    if event_config.also_banner:
        try:
            banner_title = _render_template(
                event_config.banner_title_template or event_config.default_title_template,
                data,
            )
            banner_message = _render_template(
                event_config.banner_message_template or event_config.default_message_template,
                data,
            )

            # Resolve banner's own target (may differ from primary)
            b_target_type_cfg = event_config.banner_target_type or event_config.target_type
            b_target_roles_cfg = (
                event_config.banner_target_roles
                if event_config.banner_target_type
                else event_config.target_roles
            )
            b_target_type, b_target_id = _determine_target(
                b_target_type_cfg, b_target_roles_cfg, data,
            )

            # Same cross-org guard for the secondary banner.
            if organization_id is None and b_target_type in ORG_SCOPED_TARGETS:
                raise TargetValidationError(
                    f"organization_id required for org-scoped banner (target_type={b_target_type})",
                    code="MISSING_ORG_ID",
                )

            banner_expires = _banner_expiry(event_config.banner_expires_hours)

            banner_notif, banner_user_ids = _create_and_publish(
                db,
                event_config=event_config,
                event_name=event_name,
                title=banner_title,
                message=banner_message,
                delivery_mode="banner",
                target_type=b_target_type,
                target_id=b_target_id,
                metadata=metadata,
                expires_at=banner_expires,
                organization_id=organization_id,
            )
            banner_id = banner_notif.id
            _publish_banner(banner_notif, banner_user_ids, event_name, metadata, db=db)

            logger.info(
                "Event '%s' → banner %s sent to %d users (also_banner)",
                event_name, banner_notif.id, len(banner_user_ids),
            )
        except TargetValidationError as e:
            # Banner failure doesn't abort the primary — just log it
            db.rollback()
            logger.warning(
                "Event '%s' banner skipped: %s (target_type=%s)",
                event_name, e.message, event_config.banner_target_type,
            )

    logger.info(
        "Event '%s' → notification %s (mode=%s) sent to %d users%s",
        event_name, primary_notif.id, event_config.delivery_mode, len(primary_user_ids),
        f"; banner {banner_id}" if banner_id else "",
    )
    return True, primary_notif.id, f"Notification sent to {len(primary_user_ids)} users"
