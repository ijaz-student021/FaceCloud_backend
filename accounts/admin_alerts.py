"""Security e-mails to the platform owner about the admin portal.

Two kinds, both sent to ADMIN_ALERT_EMAILS (one main owner address set on the server; empty = no e-mail at all):

* **Admin sign-in**: every successful sign-in by an account that lands in the admin portal.
* **Important admin change**: a role change, a suspension or reactivation, an account created, deleted or sent a password-reset link by an administrator,
  an administrator or moderator invitation, an admin account's password changed or the account deleted, an organization suspended or reactivated, an organization owner invited.

Each message says who, what, when (server time and ADMIN_ALERT_TIME_ZONE), from which address and browser, and carries "If this was not you" advice with two links:
change the password and check the activity (the admin audit log). It never contains a password, a token or a reset link.

The hooks are called from ``accounts.services.record_auth_event`` and ``organizations.services.record_audit_event``; they never raise, and the mail itself is sent
after the transaction commits, through Celery when a worker is there, so a slow mail server never slows a sign-in or undoes an action.
"""
import html
import logging
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

# AuthEvent -> what an administrator did (the event's ``user`` is the account it happened to).
ADMIN_ACTIONS = {
    "role_changed": "Changed the role of {target} to {role}",
    "suspended": "Suspended the account {target}",
    "reactivated": "Reactivated the account {target}",
    "admin_created_account": "Created the account {target} with the {role} role",
    "admin_password_reset_sent": "Sent a password-reset link to {target}",
    "account_invited": "Invited {identifier} to create an account with the {role} role",
}
INVITATION_ROLES_WORTH_AN_ALERT = {"admin", "moderator"}
# OrganizationAuditEvent actions an administrator takes on an organization.
ORGANIZATION_ACTIONS = {
    "organization_suspended": "Suspended the organization {organization}",
    "organization_reactivated": "Reactivated the organization {organization}",
    "owner_invited": "Invited an owner for the organization {organization}",
    # Not "admin_moderator_override": it always comes with an account invitation, an account created or a role change, each alerted above (one e-mail per action).
}


def recipients():
    return [address.strip() for address in settings.ADMIN_ALERT_EMAILS if address and address.strip()]


def _is_admin(user):
    return bool(user is not None and getattr(user, "is_authenticated", False) and (user.is_superuser or getattr(user, "role", "") == "admin"))


def _actor(request):
    user = getattr(request, "user", None) if request is not None else None
    return user if _is_admin(user) else None


def _account(user):
    return f"{user.get_username()} ({user.email})" if user is not None else "an unknown account"


def _when():
    now = timezone.now()
    local = now.astimezone(ZoneInfo(settings.ADMIN_ALERT_TIME_ZONE))
    return f"{local:%d %b %Y, %H:%M} ({settings.ADMIN_ALERT_TIME_ZONE}) / {now:%H:%M} UTC"


def _where(request):
    if request is None:
        return "unknown", "unknown"
    from .services import get_client_ip

    agent = (request.META.get("HTTP_USER_AGENT") or "unknown").strip()[:200]
    return get_client_ip(request) or "unknown", agent


def _links():
    site = settings.FRONTEND_URL.rstrip("/")
    return f"{site}/admin/settings", f"{site}/admin/audit-logs"


def _compose(subject, headline, facts, not_you):
    password_link, activity_link = _links()
    text = "\n".join(
        [headline, ""] + [f"{label}: {value}" for label, value in facts] + [
            "", not_you, "",
            f"Change password: {password_link}",
            f"Check activity: {activity_link}",
            "", "This is an automatic security message from FaceCloud AI.",
        ]
    )
    rows = "".join(
        f'<tr><td style="padding:4px 12px 4px 0;color:#666">{html.escape(label)}</td><td style="padding:4px 0"><b>{html.escape(str(value))}</b></td></tr>'
        for label, value in facts
    )
    button = 'display:inline-block;padding:10px 18px;margin:0 8px 8px 0;border-radius:8px;text-decoration:none;font-weight:bold;'
    body = (
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:15px;color:#222;max-width:560px">'
        f'<h2 style="color:#e8793a;margin:0 0 12px">{html.escape(headline)}</h2>'
        f'<table style="border-collapse:collapse;margin-bottom:16px">{rows}</table>'
        f'<p style="background:#fff4e5;border-left:4px solid #e8793a;padding:10px 12px">{html.escape(not_you)}</p>'
        f'<p><a href="{html.escape(password_link)}" style="{button}background:#e8793a;color:#fff">Change password</a>'
        f'<a href="{html.escape(activity_link)}" style="{button}background:#333;color:#fff">Check activity</a></p>'
        '<p style="color:#888;font-size:12px">This is an automatic security message from FaceCloud AI.</p></div>'
    )
    return subject, text, body


def _queue(subject, text, body):
    to = recipients()
    if not to:
        return

    def hand_over():
        from .tasks import send_admin_alert

        try:
            send_admin_alert.delay(to, subject, text, body)
        except Exception:  # noqa: BLE001 - no queue (broker down): send it here rather than lose a security message
            deliver(to, subject, text, body)

    transaction.on_commit(hand_over)


def deliver(to, subject, text, body):
    """Send one alert now. A mail problem is logged, never raised."""
    try:
        message = EmailMultiAlternatives(subject=subject, body=text, from_email=settings.DEFAULT_FROM_EMAIL, to=list(to))
        message.attach_alternative(body, "text/html")
        message.send(fail_silently=False)
        return True
    except Exception:  # noqa: BLE001
        logger.exception("Could not send the admin security alert %r.", subject)
        return False


NOT_YOU_SIGN_IN = "If this was not you, change the password of this admin account now and check the activity for anything you did not do."
NOT_YOU_CHANGE = "If you do not recognise this change, change the admin password now and check the activity."


def on_auth_event(event, request=None, user=None, identifier="", details=None):
    """Called for every AuthEvent; sends an alert for the ones that matter. Never raises."""
    try:
        if not recipients():
            return
        details = details or {}
        ip, agent = _where(request)
        if event == "login" and user is not None:
            from .services import dashboard_for_user

            if dashboard_for_user(user) != "admin":
                return
            _queue(*_compose(
                f"FaceCloud AI: admin sign-in ({user.get_username()})",
                "Someone signed in to your FaceCloud AI admin portal",
                [("Account", _account(user)), ("Time", _when()), ("IP address", ip), ("Browser", agent)],
                NOT_YOU_SIGN_IN,
            ))
        elif event in ("password_changed", "password_reset") and _is_admin_account(user):
            _queue(*_compose(
                f"FaceCloud AI: admin password changed ({user.get_username()})",
                "The password of a FaceCloud AI admin account was changed",
                [("Account", _account(user)), ("How", "changed while signed in" if event == "password_changed" else "reset with a forgot-password link"),
                 ("Time", _when()), ("IP address", ip), ("Browser", agent)],
                NOT_YOU_CHANGE,
            ))
        elif event == "account_deleted" and _is_admin_account(user):
            _queue(*_compose(
                f"FaceCloud AI: admin account deleted ({user.get_username()})",
                "A FaceCloud AI admin account was deleted",
                [("Account", _account(user)), ("Time", _when()), ("IP address", ip), ("Browser", agent)],
                NOT_YOU_CHANGE,
            ))
        elif event in ADMIN_ACTIONS:
            actor = _actor(request)
            if actor is None:
                return
            role = details.get("role") or getattr(user, "role", "")
            if event == "account_invited" and role not in INVITATION_ROLES_WORTH_AN_ALERT:
                return
            what = ADMIN_ACTIONS[event].format(target=_account(user), role=role, identifier=identifier)
            facts = [("Done by", _account(actor)), ("Change", what)]
            if details.get("reason"):
                facts.append(("Reason given", details["reason"]))
            facts += [("Time", _when()), ("IP address", ip), ("Browser", agent)]
            _queue(*_compose(f"FaceCloud AI: admin change - {what}"[:200], "A change was made in your FaceCloud AI admin portal", facts, NOT_YOU_CHANGE))
    except Exception:  # noqa: BLE001 - an alert must never break the sign-in or the action
        logger.exception("Could not prepare the admin security alert for %s.", event)


def on_organization_event(organization, actor, action, reason="", request=None):
    """Called for every OrganizationAuditEvent; alerts on the organization actions an administrator takes. Never raises."""
    try:
        if not recipients() or action not in ORGANIZATION_ACTIONS or not _is_admin(actor):
            return
        ip, agent = _where(request)
        what = ORGANIZATION_ACTIONS[action].format(organization=getattr(organization, "name", "?"))
        facts = [("Done by", _account(actor)), ("Change", what)]
        if reason:
            facts.append(("Reason given", reason))
        facts += [("Time", _when()), ("IP address", ip), ("Browser", agent)]
        _queue(*_compose(f"FaceCloud AI: admin change - {what}"[:200], "A change was made in your FaceCloud AI admin portal", facts, NOT_YOU_CHANGE))
    except Exception:  # noqa: BLE001
        logger.exception("Could not prepare the admin security alert for organization action %s.", action)


def _is_admin_account(user):
    return user is not None and (user.is_superuser or getattr(user, "role", "") == "admin")
