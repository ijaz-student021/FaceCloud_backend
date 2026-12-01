from celery import shared_task
from django.db.utils import InterfaceError, OperationalError

from .lockout import purge_stale_attempts
from .services import purge_stale_registrations

TRANSIENT_INFRASTRUCTURE_ERRORS = (OperationalError, InterfaceError)


@shared_task(
    name="accounts.cleanup_login_attempts",
    autoretry_for=TRANSIENT_INFRASTRUCTURE_ERRORS,
    retry_backoff=True,
    retry_backoff_max=60,
    retry_jitter=True,
    max_retries=3,
)
def cleanup_login_attempts():
    return purge_stale_attempts()


@shared_task(
    name="accounts.cleanup_pending_registrations",
    autoretry_for=TRANSIENT_INFRASTRUCTURE_ERRORS,
    retry_backoff=True,
    retry_backoff_max=60,
    retry_jitter=True,
    max_retries=3,
)
def cleanup_pending_registrations():
    """The same code as ``manage.py cleanup_pending_registrations``, on a daily schedule."""
    return purge_stale_registrations()


@shared_task(name="accounts.send_admin_alert", ignore_result=True)
def send_admin_alert(to, subject, text, body):
    """Send one admin-portal security e-mail (accounts/admin_alerts.py). A mail problem is logged there, never retried into a flood."""
    from .admin_alerts import deliver

    deliver(to, subject, text, body)
