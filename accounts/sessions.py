"""Signed-in sessions: one per login, named in every token as ``sid``.

* Login (password, or password + second factor) starts a session.
* Refresh requires the session to be active and moves it to the new refresh
  token (rotation).
* Authentication refuses an access token whose session has ended, so revoking a
  session takes effect at once, not when its short-lived access token expires.
* Revoking blacklists the session's current refresh token as well.
* Every session has two limits (``session_limits``): an **idle** window (the
  refresh token lives only that long, and each refresh starts it again, so a
  session nobody uses ends by itself) and an **absolute** one counted from the
  sign-in (``session_started`` claim, kept through every rotation), after which
  refresh is refused with the code ``session_expired`` even for an active
  person. Administrators get the shorter limits (SESSION_IDLE_MINUTES_ADMIN,
  SESSION_MAX_HOURS_ADMIN); everyone else SESSION_IDLE_MINUTES,
  SESSION_MAX_HOURS.

Tokens issued before sessions existed carry no ``sid``; they stay valid until
they expire (at most the refresh lifetime) and are not listed.
"""
import re
from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from .models import UserSession

SID_CLAIM = "sid"
SESSION_STARTED_CLAIM = "session_started"


def _is_admin(user):
    from .services import dashboard_for_user

    return dashboard_for_user(user) == "admin"


def idle_window(user):
    """How long a session may go without a refresh before it ends."""
    minutes = settings.SESSION_IDLE_MINUTES_ADMIN if _is_admin(user) else settings.SESSION_IDLE_MINUTES
    return timedelta(minutes=minutes)


def max_session_age(user):
    """How long after the sign-in a session ends however active it is."""
    hours = settings.SESSION_MAX_HOURS_ADMIN if _is_admin(user) else settings.SESSION_MAX_HOURS
    return timedelta(hours=hours)


def session_limits(user):
    """The two limits as the login response reports them to the frontend."""
    return {"idle_timeout_seconds": int(idle_window(user).total_seconds()), "max_age_seconds": int(max_session_age(user).total_seconds())}


def session_started(token, session=None):
    """When the sign-in that this token descends from happened.

    The ``session_started`` claim; for a token issued before the claim existed, its session's creation, else the token's own ``iat``.
    """
    from rest_framework_simplejwt.utils import datetime_from_epoch

    value = token.get(SESSION_STARTED_CLAIM)
    if value:
        return datetime_from_epoch(value)
    if session is None:
        session = session_for_token(token)
    if session is not None:
        return session.created_at
    return datetime_from_epoch(token["iat"]) if token.get("iat") else timezone.now()


def session_deadline(token, user, session=None):
    return session_started(token, session) + max_session_age(user)


def apply_limits(refresh_token, user, started):
    """Stamp the sign-in time and give the refresh token the idle window, never past the absolute deadline.

    Returns the matching access token (its expiry capped at the same deadline).
    """
    from rest_framework_simplejwt.utils import datetime_to_epoch

    refresh_token[SESSION_STARTED_CLAIM] = datetime_to_epoch(started)
    deadline = started + max_session_age(user)
    refresh_token.set_exp(from_time=min(refresh_token.current_time + idle_window(user), deadline), lifetime=timedelta(0))
    return capped_access(refresh_token, deadline)


def capped_access(refresh_token, deadline):
    """The access token for ``refresh_token``, expiring no later than ``deadline``."""
    from rest_framework_simplejwt.utils import datetime_to_epoch

    access = refresh_token.access_token
    if access["exp"] > datetime_to_epoch(deadline):
        access.set_exp(from_time=deadline, lifetime=timedelta(0))
    return access


def signed_refresh_payload(raw_token):
    """The claims of a refresh token this server signed, even when it is past its time or already rotated, else ``None``.

    The signature (and audience and issuer) are verified; only the expiry and the blacklist are not looked at. Use it only
    to explain a refusal or to END a session, never to grant access.
    """
    import jwt
    from rest_framework_simplejwt.state import token_backend

    try:
        payload = jwt.decode(
            raw_token, token_backend.get_verifying_key(raw_token), algorithms=[token_backend.algorithm],
            audience=token_backend.audience, issuer=token_backend.issuer,
            options={"verify_aud": token_backend.audience is not None, "verify_exp": False},
        )
    except Exception:  # noqa: BLE001 - not a token this server signed
        return None
    return payload if payload.get("token_type") == "refresh" else None


def ended_session_reason(raw_token):
    """For a refresh token refused as invalid: ``"session_expired"`` or ``"session_idle"`` when it is genuine and merely past its time, else ``None``.

    The signature is still verified; only the expiry check is skipped, and the answer only chooses the message of a refusal.
    """
    from rest_framework_simplejwt.utils import datetime_from_epoch

    payload = signed_refresh_payload(raw_token)
    if payload is None or not payload.get("exp") or datetime_from_epoch(payload["exp"]) > timezone.now():
        return None
    user = UserSession._meta.get_field("user").related_model.objects.filter(pk=payload.get("user_id")).first()
    if user is None:
        return None
    return "session_expired" if timezone.now() >= session_deadline(payload, user) else "session_idle"


def token_expiry(token):
    from rest_framework_simplejwt.utils import datetime_from_epoch

    return datetime_from_epoch(token["exp"])


def note_expiry(refresh_token):
    """Keep the blacklist app's record of this refresh token in step with its (shortened) expiry."""
    from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

    OutstandingToken.objects.filter(jti=refresh_token["jti"]).update(expires_at=token_expiry(refresh_token), token=str(refresh_token))


def start_session(user, request=None):
    from .services import get_client_ip

    now = timezone.now()
    agent = (request.META.get("HTTP_USER_AGENT", "") if request is not None else "")[:256]
    return UserSession.objects.create(
        user=user,
        token_version=user.token_version,
        user_agent=agent,
        ip_address=get_client_ip(request) if request is not None else None,
        last_seen_at=now,
        expires_at=now + idle_window(user),
    )


def attach(session, refresh_token, user):
    """Name the session in a newly issued refresh token, apply the session limits, and return the access token to hand out."""
    refresh_token[SID_CLAIM] = str(session.pk)
    access = apply_limits(refresh_token, user, session.created_at)
    note_expiry(refresh_token)
    session.refresh_jti = refresh_token["jti"]
    session.expires_at = token_expiry(refresh_token)
    session.save(update_fields=["refresh_jti", "expires_at"])
    return access


def session_for_token(token):
    """The session a refresh token (or its decoded claims) names, or ``None`` for a legacy token."""
    sid = token.get(SID_CLAIM)
    if not sid:
        return None
    return UserSession.objects.filter(pk=sid).first()


def token_session_is_active(token, user):
    """True for an active session of ``user``, or a legacy token with no session."""
    if not token.get(SID_CLAIM):
        return True
    session = session_for_token(token)
    return session is not None and session.user_id == user.pk and session.is_active_for(user, timezone.now())


def record_rotation(new_refresh_token):
    session = session_for_token(new_refresh_token)
    if session is None:
        return
    now = timezone.now()
    UserSession.objects.filter(pk=session.pk).update(
        previous_refresh_jti=session.refresh_jti, rotated_at=now,
        refresh_jti=new_refresh_token["jti"], last_seen_at=now, expires_at=token_expiry(new_refresh_token),
    )


def grace_reissue(token, user):
    """A refresh token that a rotation replaced a moment ago (the browser reloaded before it stored the new one): a fresh pair for the SAME session, or ``None``.

    Only the token the last rotation replaced, only within ``REFRESH_ROTATION_GRACE_SECONDS`` of that rotation, only for an active session of this user. The token the
    lost answer carried is blacklisted, so one chain stays valid. Anything else (an older token, after the window, a revoked session) is refused as before.
    """
    from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
    from rest_framework_simplejwt.tokens import RefreshToken

    grace = getattr(settings, "REFRESH_ROTATION_GRACE_SECONDS", 0)
    session = session_for_token(token)
    if (
        not grace or session is None or session.user_id != user.pk or not session.previous_refresh_jti
        or session.previous_refresh_jti != token.get("jti") or session.rotated_at is None
        or timezone.now() - session.rotated_at > timedelta(seconds=grace) or not session.is_active_for(user, timezone.now())
    ):
        return None
    for outstanding in OutstandingToken.objects.filter(jti=session.refresh_jti):
        BlacklistedToken.objects.get_or_create(token=outstanding)
    started = session_started(token, session)
    if timezone.now() >= started + max_session_age(user):
        return None
    fresh = RefreshToken.for_user(user)
    fresh["role"] = user.role
    fresh["token_version"] = user.token_version
    fresh[SID_CLAIM] = str(session.pk)
    access = apply_limits(fresh, user, started)
    note_expiry(fresh)
    now = timezone.now()
    UserSession.objects.filter(pk=session.pk).update(refresh_jti=fresh["jti"], last_seen_at=now, expires_at=token_expiry(fresh))
    return fresh, access


def revoke(session, reason):
    """End a session and blacklist its current refresh token."""
    from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

    if session.revoked_at is None:
        session.revoked_at = timezone.now()
        session.revoked_reason = reason[:32]
        session.save(update_fields=["revoked_at", "revoked_reason"])
    outstanding = OutstandingToken.objects.filter(jti=session.refresh_jti).first() if session.refresh_jti else None
    if outstanding is not None:
        BlacklistedToken.objects.get_or_create(token=outstanding)


def revoke_all(user, reason):
    for session in UserSession.objects.filter(user=user, revoked_at__isnull=True):
        revoke(session, reason)


def active_sessions(user):
    """The user's active sessions, newest activity first; old records are purged."""
    now = timezone.now()
    cutoff = now - timedelta(days=settings.SESSION_RECORD_RETENTION_DAYS)
    UserSession.objects.filter(user=user).filter(
        Q(revoked_at__lt=cutoff) | Q(expires_at__lt=cutoff)
        | (Q(last_seen_at__lt=cutoff) & ~Q(token_version=user.token_version)),
    ).delete()
    return [
        session for session in UserSession.objects.filter(user=user, revoked_at__isnull=True, expires_at__gt=now)
        if session.token_version == user.token_version
    ]


_BROWSERS = (("Edg/", "Edge"), ("OPR/", "Opera"), ("Firefox/", "Firefox"), ("Chrome/", "Chrome"), ("Safari/", "Safari"))
_SYSTEMS = (("iPhone", "iOS"), ("iPad", "iPadOS"), ("Android", "Android"), ("Mac OS X", "macOS"),
            ("Windows", "Windows"), ("Linux", "Linux"))


def describe_device(user_agent):
    """A short label such as "Chrome on macOS"; "Unknown device" when unclear."""
    browser = next((name for marker, name in _BROWSERS if marker in user_agent), None)
    system = next((name for marker, name in _SYSTEMS if marker in user_agent), None)
    if not browser and re.search(r"python|curl|okhttp|httpie", user_agent, re.I):
        browser = "API client"
    if browser and system:
        return f"{browser} on {system}"
    return browser or system or "Unknown device"
