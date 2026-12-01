import logging
from datetime import timedelta

from django.conf import settings
from django.core.mail import EmailMessage
from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import ContactMessage, EarlyAccessSignup

logger = logging.getLogger(__name__)


def contact_recipients():
    return [address for address in settings.CONTACT_RECIPIENT_EMAILS if address]


def purge_old_messages(now=None):
    cutoff = (now or timezone.now()) - timedelta(days=settings.CONTACT_MESSAGE_RETENTION_DAYS)
    return ContactMessage.objects.filter(created_at__lt=cutoff).delete()[0]


def submit_message(**fields):
    """Store the message, tell the administrators, and queue its e-mail once the row is committed (no recipient set: stored and shown in the admin inbox only)."""
    from .tasks import deliver_contact_message

    purge_old_messages()
    message = ContactMessage.objects.create(**fields)
    if contact_recipients():
        transaction.on_commit(lambda: deliver_contact_message.delay(message.pk))
    else:
        ContactMessage.objects.filter(pk=message.pk).update(delivery_status=ContactMessage.Delivery.SKIPPED)
    transaction.on_commit(lambda: _tell_admins("contact", message))
    return message


def submit_early_access(email):
    """Store an early-access address (once per address), invite it when EARLY_ACCESS_AUTO_INVITE is on, and tell the administrators.

    Returns ``(signup, created)``. The answer to the visitor never depends on the invitation (an existing account or a pending invitation
    is not revealed). The same address sent again gets a new invitation only when it has none pending (never sent, failed, or expired).
    """
    signup, created = _get_or_create_signup(email)
    if settings.EARLY_ACCESS_AUTO_INVITE:
        _auto_invite(signup, created)
    if created:
        transaction.on_commit(lambda: _tell_admins("early_access", signup))      # after the invitation's own callback: the notification says what happened
    return signup, created


def _auto_invite(signup, created):
    from accounts.invitations import invite_from_early_access

    invitation, token, outcome = invite_from_early_access(signup.email)
    if invitation is None and not created:
        return          # nothing new for an address seen before: keep what its row already says
    signup.auto_invite = outcome
    signup.invitation = invitation if invitation is not None else signup.invitation
    signup.save(update_fields=["auto_invite", "invitation"])
    if invitation is not None:
        transaction.on_commit(lambda: _send_auto_invitation(signup, invitation, token))


def _send_auto_invitation(signup, invitation, token):
    """Send the automatic invitation; never raises. On failure the invitation is cancelled so an administrator can invite the address by hand."""
    from accounts.invitations import send_invitation_email
    from accounts.models import AccountInvitation

    try:
        send_invitation_email(invitation, token)
    except Exception:
        logger.exception("Could not send the automatic early-access invitation for signup %s.", signup.pk)
        AccountInvitation.objects.filter(pk=invitation.pk, status=AccountInvitation.Status.PENDING).update(
            status=AccountInvitation.Status.CANCELLED, updated_at=timezone.now())
        EarlyAccessSignup.objects.filter(pk=signup.pk).update(auto_invite=EarlyAccessSignup.AutoInvite.FAILED)
        signup.auto_invite = EarlyAccessSignup.AutoInvite.FAILED


def _get_or_create_signup(email):
    existing = EarlyAccessSignup.objects.filter(email__iexact=email).first()
    if existing is not None:
        return existing, False
    try:
        with transaction.atomic():
            return EarlyAccessSignup.objects.create(email=email), True
    except IntegrityError:          # the same address arrived at the same moment
        return EarlyAccessSignup.objects.get(email__iexact=email), False


def _tell_admins(kind, row):
    """The in-app notification for every administrator; never raises (a notification problem must not lose or fail the submission)."""
    from notifications.events import notify_admins_contact_message, notify_admins_early_access

    try:
        (notify_admins_contact_message if kind == "contact" else notify_admins_early_access)(row)
    except Exception:
        logger.exception("Could not notify the administrators of %s %s.", kind, row.pk)


def deliver(message):
    """Send one message to the team; the submitter is the Reply-To address."""
    body = (
        f"From: {message.name} <{message.email}>\n"
        f"Company: {message.company or '-'}\n"
        f"Reason: {message.reason}\n"
        f"Received: {message.created_at.isoformat()}\n\n"
        f"{message.message}\n"
    )
    EmailMessage(
        subject=f"[FaceCloud contact] {message.reason}: {message.name}"[:200],
        body=body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=contact_recipients(),
        reply_to=[message.email],
    ).send(fail_silently=False)
