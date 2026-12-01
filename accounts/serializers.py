import re

from django.contrib.auth import get_user_model, password_validation
from django.contrib.auth.models import update_last_login
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils.encoding import force_str
from django.utils.http import urlsafe_base64_decode
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import Throttled
from rest_framework_simplejwt.serializers import TokenRefreshSerializer
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.tokens import RefreshToken

from . import lockout
from .overrides import clean_override_reason
from .services import (ModeratorWithoutOrganization, dashboard_for_user, derive_username, has_moderator_organization,
                       issue_login_tokens, record_auth_event,
                       resolve_moderator_organization, split_full_name)
from .sessions import (apply_limits, capped_access, ended_session_reason, record_rotation, revoke, session_deadline, session_for_token,
                       session_started, token_session_is_active)

User = get_user_model()


def normalize_email(value):
    return User.objects.normalize_email(value).strip().lower()


def validate_unique_email(value, instance=None):
    email = normalize_email(value)
    queryset = User.objects.annotate(email_lower=Lower("email")).filter(email_lower=email)
    if instance:
        queryset = queryset.exclude(pk=instance.pk)
    if queryset.exists():
        raise serializers.ValidationError("A user with this email already exists.")
    return email


def clean_full_name(value):
    """Trim and collapse inner whitespace; a name must have a visible character."""
    cleaned = " ".join((value or "").split())
    if not cleaned:
        raise serializers.ValidationError("Enter your full name.")
    return cleaned


# Public endpoints take text from anyone, so every identifier, email and password has a ceiling: 254 characters is the longest an email address can be, and no real password needs more
# than 1024. Without it a 300,000-character identifier reached a LIKE query (HTTP 500 on SQLite) and a huge password reached the password hasher.
MAX_IDENTIFIER_LENGTH = 254
MAX_PASSWORD_LENGTH = 1024
TOO_LONG_IDENTIFIER = {"max_length": f"This is too long: use at most {MAX_IDENTIFIER_LENGTH} characters."}
TOO_LONG_PASSWORD = {"max_length": f"The password is too long: use at most {MAX_PASSWORD_LENGTH} characters."}


class RegisterSerializer(serializers.Serializer):
    full_name = serializers.CharField(max_length=150)
    # Optional: when absent (or blank) the view derives it from the email's local part.
    username = serializers.CharField(max_length=150, required=False, allow_blank=True)
    email = serializers.EmailField(required=True, allow_blank=False, max_length=MAX_IDENTIFIER_LENGTH, error_messages=TOO_LONG_IDENTIFIER)
    password = serializers.CharField(write_only=True, trim_whitespace=False, max_length=MAX_PASSWORD_LENGTH, error_messages=TOO_LONG_PASSWORD)
    password_confirm = serializers.CharField(
        required=False,
        write_only=True,
        trim_whitespace=False,
        max_length=MAX_PASSWORD_LENGTH,
        error_messages=TOO_LONG_PASSWORD,
    )
    invitation_token = serializers.CharField(
        required=False, allow_blank=True, write_only=True, max_length=256,
        help_text="The token of an organization invitation sent to this email address (from the link in the invitation email). "
                  "With it the address counts as verified: the account is created, the invitation accepted and the login tokens returned (201).",
    )

    def validate_full_name(self, value):
        return clean_full_name(value)

    def validate_username(self, value):
        value = User.normalize_username(value).strip()
        if value and User.objects.filter(username__iexact=value).exists():
            raise serializers.ValidationError("A user with this username already exists.")
        return value

    def validate_email(self, value):
        return validate_unique_email(value)

    def validate(self, attrs):
        password_confirm = attrs.pop("password_confirm", None)
        if password_confirm is not None and password_confirm != attrs["password"]:
            raise serializers.ValidationError(
                {"password_confirm": "Passwords do not match."}
            )
        if not attrs.get("username"):
            attrs.pop("username", None)
        first_name, last_name = split_full_name(attrs["full_name"])
        candidate = User(
            username=attrs.get("username") or attrs["email"].partition("@")[0],
            email=attrs.get("email"), first_name=first_name, last_name=last_name,
        )
        password_validation.validate_password(attrs["password"], user=candidate)
        return attrs


class VerifyRegistrationSerializer(serializers.Serializer):
    registration_id = serializers.UUIDField()
    token = serializers.CharField(
        max_length=256,
        error_messages={"blank": "The verification link is incomplete.", "required": "The verification link is incomplete."},
    )


class ResendVerificationSerializer(serializers.Serializer):
    registration_id = serializers.UUIDField()


class FaceCloudTokenObtainPairSerializer(serializers.Serializer):
    identifier = serializers.CharField(required=False, write_only=True, max_length=MAX_IDENTIFIER_LENGTH, error_messages=TOO_LONG_IDENTIFIER)
    username = serializers.CharField(required=False, write_only=True, max_length=MAX_IDENTIFIER_LENGTH, error_messages=TOO_LONG_IDENTIFIER)
    email = serializers.EmailField(required=False, write_only=True, max_length=MAX_IDENTIFIER_LENGTH, error_messages=TOO_LONG_IDENTIFIER)
    password = serializers.CharField(write_only=True, trim_whitespace=False, max_length=MAX_PASSWORD_LENGTH, error_messages=TOO_LONG_PASSWORD)

    @staticmethod
    def get_dashboard(user):
        return dashboard_for_user(user)

    def validate(self, attrs):
        request = self.context.get("request")
        supplied = [attrs.get("identifier"), attrs.get("username"), attrs.get("email")]
        identifiers = [value.strip() for value in supplied if value and value.strip()]
        if len(identifiers) != 1:
            raise serializers.ValidationError(
                {"detail": "Provide exactly one login identifier: identifier, username, or email."}
            )
        identifier = identifiers[0]
        user = User.objects.filter(
            Q(username__iexact=identifier) | Q(email__iexact=identifier)
        ).first()
        key = lockout.attempt_key(user, identifier)
        remaining = lockout.seconds_locked(key)
        if remaining:
            # Refused before the password is even checked, for real and unknown
            # accounts alike.
            record_auth_event("login_failed", request, user, identifier, {"reason": "locked"})
            raise Throttled(
                wait=remaining,
                detail=f"Too many failed sign-in attempts. Try again in {remaining} seconds.",
            )
        if not user:
            # Hash anyway so an unknown account takes as long as a wrong password.
            User().set_password(attrs["password"])
        if not user or not user.check_password(attrs["password"]):
            record_auth_event("login_failed", request, user, identifier, {"reason": "invalid_credentials"})
            delay = lockout.record_failure(key)
            if delay:
                record_auth_event("login_locked", request, user, identifier, {"seconds": delay})
            raise serializers.ValidationError({"detail": "Invalid username/email or password."})
        lockout.clear(key)
        if not user.is_active:
            record_auth_event("login_failed", request, user, identifier, {"reason": "account_inactive"})
            raise serializers.ValidationError({"detail": "This account is inactive."})
        if user and not user.is_email_verified:
            record_auth_event("login_failed", request, user, identifier, {"reason": "email_unverified"})
            raise serializers.ValidationError({"detail": "Email verification is required."})
        if user and user.is_suspended:
            record_auth_event("login_failed", request, user, identifier, {"reason": "account_suspended"})
            raise serializers.ValidationError({"detail": "This account is suspended."})
        if user.role == "moderator" and not has_moderator_organization(user):
            record_auth_event("login_failed", request, user, identifier, {"reason": "no_organization"})
            raise ModeratorWithoutOrganization(user)
        record_auth_event("login", request, user, identifier)
        if api_settings.UPDATE_LAST_LOGIN:
            # SimpleJWT does this in its own serializer, which this one replaces; without it `last_login` stayed null for everyone.
            update_last_login(None, user)
        return issue_login_tokens(user, request)


SESSION_ENDED_MESSAGES = {
    "session_idle": "You were signed out because the session was not used for a while. Please sign in again.",
    "session_expired": "Your session has reached its time limit. Please sign in again.",
}


def session_ended(code):
    """A 401 ``{"detail", "code"}`` the frontend shows as "please sign in again" (``session_idle`` or ``session_expired``)."""
    from rest_framework_simplejwt.exceptions import InvalidToken

    return InvalidToken({"detail": SESSION_ENDED_MESSAGES[code], "code": code})


class FaceCloudTokenRefreshSerializer(TokenRefreshSerializer):
    def validate(self, attrs):
        from rest_framework_simplejwt.exceptions import TokenError
        from rest_framework_simplejwt.tokens import UntypedToken

        rotated_away = False
        try:
            token = RefreshToken(attrs["refresh"])
        except TokenError:
            reason = ended_session_reason(attrs["refresh"])
            if reason:
                raise session_ended(reason) from None
            # Signature and expiry still checked (UntypedToken); only "already rotated" may be forgiven, and only by sessions.grace_reissue below.
            token = UntypedToken(attrs["refresh"])
            if token.get("token_type") != "refresh":
                raise
            rotated_away = True
        user = User.objects.filter(pk=token.get("user_id")).first()
        if rotated_away:
            # A token that was already rotated (or blacklisted by a logout): forgiven only by the short reload grace; otherwise the same 401 as always.
            from rest_framework_simplejwt.exceptions import InvalidToken

            from .sessions import grace_reissue

            usable = user is not None and user.is_active and user.is_email_verified and not user.is_suspended and token.get("token_version", 0) == user.token_version
            if user is not None and user.role == "moderator" and not has_moderator_organization(user):
                usable = False
            reissued = grace_reissue(token, user) if usable else None
            if reissued is None:
                raise InvalidToken("Token is blacklisted")
            fresh, access = reissued
            return {"access": str(access), "refresh": str(fresh)}
        if not user or not user.is_active:
            raise serializers.ValidationError({"detail": "Account is inactive."})
        if not user.is_email_verified:
            raise serializers.ValidationError({"detail": "Email verification is required."})
        if user.is_suspended:
            raise serializers.ValidationError({"detail": "This account is suspended."})
        if user.role == "moderator" and not has_moderator_organization(user):
            raise ModeratorWithoutOrganization(user)
        if token.get("token_version", 0) != user.token_version:
            raise serializers.ValidationError({"detail": "This token has been revoked."})
        if not token_session_is_active(token, user):
            raise serializers.ValidationError({"detail": "This session has been signed out."})
        from django.utils import timezone

        session = session_for_token(token)
        if timezone.now() >= session_deadline(token, user, session):
            # The absolute limit: however active, the person signs in again (accounts/sessions.py).
            if session is not None:
                revoke(session, "session_expired")
            raise session_ended("session_expired")
        started = session_started(token, session)
        if not api_settings.ROTATE_REFRESH_TOKENS:
            return {"access": str(capped_access(token, session_deadline(token, user, session)))}
        # SimpleJWT's own rotation (blacklist the presented token, new jti and iat), but with this person's idle window and the
        # sign-in time carried over instead of the fixed REFRESH_TOKEN_LIFETIME.
        if api_settings.BLACKLIST_AFTER_ROTATION:
            token.blacklist()
        token.set_jti()
        token.set_iat()
        access = apply_limits(token, user, started)
        token.outstand()
        record_rotation(token)
        return {"access": str(access), "refresh": str(token)}


PROFILE_TEXT_FIELDS = ("display_name", "organization_name", "job_title", "country")
PHONE_PATTERN = re.compile(r"^\+?[0-9][0-9 ()\-]{0,30}$")


class UserSerializer(serializers.ModelSerializer):
    full_name = serializers.CharField(read_only=True, help_text="First and last name, or the username when no name is set.")
    avatar_url = serializers.SerializerMethodField(
        help_text="Authenticated URL of the user's own avatar (changes when it is replaced), or null.",
    )

    class Meta:
        model = User
        fields = [
            "id", "username", "email", "full_name", "role", "is_email_verified", "date_joined",
            "display_name", "organization_name", "job_title", "phone", "country", "avatar_url",
        ]
        read_only_fields = ["id", "full_name", "role", "is_email_verified", "date_joined", "avatar_url"]
        extra_kwargs = {
            "organization_name": {"help_text": "Free text about the user. It grants no organization access."},
        }

    def get_avatar_url(self, user) -> str | None:
        if not user.avatar:
            return None
        version = int(user.avatar_updated_at.timestamp()) if user.avatar_updated_at else 0
        return f"/api/user/avatar/?v={version}"

    def _clean_text(self, value, field):
        value = " ".join(str(value).split())
        if any(ord(character) < 32 for character in value):
            raise serializers.ValidationError(f"{field} contains control characters.")
        return value

    def validate_display_name(self, value):
        return self._clean_text(value, "Name")

    def validate_organization_name(self, value):
        return self._clean_text(value, "Organization")

    def validate_job_title(self, value):
        return self._clean_text(value, "Job title")

    def validate_country(self, value):
        return self._clean_text(value, "Country")

    def validate_phone(self, value):
        value = value.strip()
        if value and not PHONE_PATTERN.match(value):
            raise serializers.ValidationError("Use digits, spaces, brackets, hyphens and an optional leading +.")
        return value

    def validate_username(self, value):
        value = User.normalize_username(value).strip()
        if User.objects.filter(username__iexact=value).exclude(pk=self.instance.pk).exists():
            raise serializers.ValidationError("A user with this username already exists.")
        return value

    def validate_email(self, value):
        return validate_unique_email(value, self.instance)


class ProfileUpdateSerializer(UserSerializer):
    """Profile edits. Changing the email re-routes password recovery to a new
    mailbox, so it needs proof of the current password: a stolen access token
    alone must not be enough to take over an account."""

    current_password = serializers.CharField(
        write_only=True, required=False, trim_whitespace=False
    )
    full_name = serializers.CharField(required=False, max_length=150, help_text="Stored as first name (first word) and last name (the rest).")

    class Meta(UserSerializer.Meta):
        fields = UserSerializer.Meta.fields + ["current_password"]
        read_only_fields = [name for name in UserSerializer.Meta.read_only_fields if name != "full_name"]

    def validate_full_name(self, value):
        return clean_full_name(value)

    def update(self, instance, validated_data):
        full_name = validated_data.pop("full_name", None)
        if full_name is not None:
            instance.first_name, instance.last_name = split_full_name(full_name)
        return super().update(instance, validated_data)

    def validate(self, attrs):
        password = attrs.pop("current_password", None)
        new_email = attrs.get("email")
        if new_email and new_email != self.instance.email:
            if not password or not self.instance.check_password(password):
                raise serializers.ValidationError(
                    {"current_password": "Current password is required to change the email."}
                )
        return attrs


class ChangePasswordSerializer(serializers.Serializer):
    current_password = serializers.CharField(write_only=True, trim_whitespace=False)
    new_password = serializers.CharField(write_only=True, trim_whitespace=False)

    def validate_current_password(self, value):
        if not self.context["request"].user.check_password(value):
            raise serializers.ValidationError("Current password is incorrect.")
        return value

    def validate_new_password(self, value):
        password_validation.validate_password(value, self.context["request"].user)
        return value

    def validate(self, attrs):
        # Compared with what was typed as the current password, which is only reached once that has been checked as correct: asking "is this the
        # current password?" of the new-password field would let a stolen session test guesses without knowing it.
        if attrs["new_password"] == attrs["current_password"]:
            raise serializers.ValidationError({"new_password": ["Choose a password you have not just used."]})
        return attrs


class PasswordResetRequestSerializer(serializers.Serializer):
    email = serializers.EmailField(max_length=MAX_IDENTIFIER_LENGTH, error_messages=TOO_LONG_IDENTIFIER)


class PasswordResetConfirmSerializer(serializers.Serializer):
    uidb64 = serializers.CharField(max_length=64)
    token = serializers.CharField(max_length=256)
    new_password = serializers.CharField(write_only=True, trim_whitespace=False, max_length=MAX_PASSWORD_LENGTH, error_messages=TOO_LONG_PASSWORD)

    def validate(self, attrs):
        try:
            uid = force_str(urlsafe_base64_decode(attrs["uidb64"]))
            user = User.objects.get(pk=uid)
        except (User.DoesNotExist, ValueError, TypeError, OverflowError):
            raise serializers.ValidationError({"detail": "Invalid or expired reset link."})
        if not default_token_generator.check_token(user, attrs["token"]):
            raise serializers.ValidationError({"detail": "Invalid or expired reset link."})
        password_validation.validate_password(attrs["new_password"], user)
        attrs["user"] = user
        return attrs


class LogoutSerializer(serializers.Serializer):
    refresh = serializers.CharField()


class DeleteAccountSerializer(serializers.Serializer):
    password = serializers.CharField(write_only=True, trim_whitespace=False)

    def validate_password(self, value):
        if not self.context["request"].user.check_password(value):
            raise serializers.ValidationError("Password is incorrect.")
        return value


class AdminUserSerializer(serializers.ModelSerializer):
    full_name = serializers.CharField(read_only=True)
    uploads_count = serializers.SerializerMethodField(help_text="Photos this account has uploaded (the list computes it for every row at once).")
    shared_organization_count = serializers.SerializerMethodField(help_text="In how many shared organizations (not their own private workspace) the account is an active member.")
    account_type = serializers.SerializerMethodField(help_text="`personal`: only their own private workspace. `organization`: an active member of at least one shared organization (owner, moderator or member); they still have a private workspace too.")

    password_setup_pending = serializers.SerializerMethodField(help_text="True when the account has no usable password yet (created without one): the person must use the e-mailed setup link, or the administrator can resend it.")
    login_ready = serializers.SerializerMethodField(help_text="True only when nothing stops this person signing in right now (see `login_blockers`). An 'Active' account can still be not ready.")
    login_blockers = serializers.SerializerMethodField(help_text="Why the person cannot sign in yet: `inactive`, `suspended`, `email_unverified`, `password_setup_pending`, `no_active_moderator_membership` (a moderator account without an active moderator membership in an active organization).")
    moderator_portal_ready = serializers.SerializerMethodField(help_text="null when the person moderates no organization; otherwise whether the moderator portal will let them in now (sign-in possible AND an active moderator membership in an active organization). An invited moderator keeps the account role `user`, so `login_ready` alone does not answer this.")
    moderator_memberships = serializers.SerializerMethodField(help_text="The person's moderator memberships in shared organizations, whatever their state: `{organization_id, organization_name, status, organization_status}`.")
    setup_email = serializers.SerializerMethodField(help_text="The last account/setup e-mail attempt: `{status: sent|failed|none, at, kind}`. `sent` means the mail server accepted it, not that it reached an inbox. Never carries a link or token.")

    class Meta:
        model = User
        fields = [
            "id", "username", "email", "full_name", "role", "is_email_verified", "is_suspended",
            "suspension_reason", "is_active", "date_joined", "last_login", "uploads_count", "account_type", "shared_organization_count",
            "password_setup_pending", "login_ready", "login_blockers", "moderator_memberships", "setup_email", "moderator_portal_ready",
        ]
        read_only_fields = ["id", "username", "email", "full_name", "is_email_verified", "date_joined", "last_login", "uploads_count", "account_type", "shared_organization_count"]

    def _moderator_memberships(self, user):
        cached = getattr(user, "mod_memberships", None)
        if cached is not None:
            return cached
        from organizations.models import OrganizationMembership

        return list(OrganizationMembership.objects.select_related("organization").filter(user=user, role="moderator", organization__is_personal=False))

    @extend_schema_field(serializers.BooleanField())
    def get_password_setup_pending(self, user):
        return not user.has_usable_password()

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_login_blockers(self, user):
        blockers = []
        if not user.is_active:
            blockers.append("inactive")
        if user.is_suspended:
            blockers.append("suspended")
        if not user.is_email_verified:
            blockers.append("email_unverified")
        if not user.has_usable_password():
            blockers.append("password_setup_pending")
        if user.role == "moderator" and not any(m.status == "active" and m.organization.status == "active" for m in self._moderator_memberships(user)):
            blockers.append("no_active_moderator_membership")
        return blockers

    @extend_schema_field(serializers.BooleanField(allow_null=True))
    def get_moderator_portal_ready(self, user):
        memberships = self._moderator_memberships(user)
        if user.role != "moderator" and not memberships:
            return None
        return not self.get_login_blockers(user) and any(m.status == "active" and m.organization.status == "active" for m in memberships)

    @extend_schema_field(serializers.BooleanField())
    def get_login_ready(self, user):
        return not self.get_login_blockers(user)

    @extend_schema_field(serializers.ListField(child=serializers.DictField()))
    def get_moderator_memberships(self, user):
        return [
            {"organization_id": m.organization_id, "organization_name": m.organization.name, "status": m.status, "organization_status": m.organization.status}
            for m in self._moderator_memberships(user)
        ]

    @extend_schema_field(serializers.DictField())
    def get_setup_email(self, user):
        from .models import AuthEvent

        event = getattr(user, "setup_email_event", None)
        if event is None and not hasattr(user, "setup_email_event"):
            latest = (AuthEvent.objects.filter(user=user, event__in=("account_email_sent", "account_email_failed"), details__kind__in=("account_created", "password_reset"))
                      .order_by("-id").values("event", "created_at", "details").first())
            event, at, kind = (latest["event"], latest["created_at"], latest["details"].get("kind")) if latest else (None, None, None)
        else:
            at, kind = getattr(user, "setup_email_at", None), getattr(user, "setup_email_kind", None)
        if not event:
            return {"status": "none", "at": None, "kind": None}
        return {"status": "sent" if event == "account_email_sent" else "failed", "at": at.isoformat() if at else None, "kind": kind}

    def get_uploads_count(self, user) -> int:
        annotated = getattr(user, "uploads_count", None)
        return annotated if annotated is not None else user.image_uploads.count()

    def get_shared_organization_count(self, user) -> int:
        annotated = getattr(user, "shared_organization_count", None)
        if annotated is not None:
            return annotated
        return user.organization_memberships.filter(status="active", organization__is_personal=False).count()

    @extend_schema_field(serializers.ChoiceField(choices=["personal", "organization"]))
    def get_account_type(self, user):
        return "organization" if self.get_shared_organization_count(user) else "personal"

    def validate(self, attrs):
        if attrs.get("is_suspended") is False:
            attrs["suspension_reason"] = ""
        return attrs


class AdminUserUpdateSerializer(AdminUserSerializer):
    """PATCH /api/user/admin/users/{id}/: the account's fields plus, when making someone a moderator, the organization they will work for."""

    organization_id = serializers.IntegerField(
        write_only=True, required=False, allow_null=True,
        help_text="With role=moderator: the organization the moderator will work for (needed when there is more than one, and when the account "
                  "has no moderator membership yet). Ignored otherwise.",
    )

    reason = serializers.CharField(
        write_only=True, required=False, allow_blank=True, max_length=500,
        help_text="Required (at least 8 characters) when the role changes to moderator: why an administrator does this instead of the organization's owner inviting them. Kept in the organization's audit log.",
    )

    class Meta(AdminUserSerializer.Meta):
        fields = AdminUserSerializer.Meta.fields + ["organization_id", "reason"]


class AdminUserDetailSerializer(AdminUserSerializer):
    """Read-only detail for administrators; PATCH still uses AdminUserSerializer."""

    active_sessions = serializers.SerializerMethodField()
    organizations = serializers.SerializerMethodField()
    usage = serializers.SerializerMethodField()

    class Meta(AdminUserSerializer.Meta):
        fields = AdminUserSerializer.Meta.fields + [
            "last_login", "display_name", "organization_name", "job_title", "country",
            "active_sessions", "organizations", "usage",
        ]
        read_only_fields = fields

    def get_active_sessions(self, user) -> int:
        from .sessions import active_sessions

        return len(active_sessions(user))

    def get_organizations(self, user) -> list[dict]:
        return [
            {"id": membership.organization_id, "name": membership.organization.name, "is_personal": membership.organization.is_personal,
             "role": membership.role, "status": membership.status}
            for membership in user.organization_memberships.select_related("organization").order_by("organization__name")
        ]

    def get_usage(self, user) -> dict:
        from django.db.models import Sum

        from uploads.models import ImageUpload

        return {
            "upload_batches": user.upload_batches.count(),
            "images": user.image_uploads.count(),
            "enhancements": user.image_enhancement_results.count(),
            # the size of the original uploads, the trash included until it is purged
            "storage_bytes": ImageUpload.all_objects.filter(owner=user).aggregate(total=Sum("file_size"))["total"] or 0,
        }


class AdminUserCreateSerializer(serializers.Serializer):
    """What an administrator sends to create an account: the same checks as signup, without the verification email."""

    username = serializers.CharField(max_length=150, required=False, allow_blank=True)
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True, trim_whitespace=False, required=False, help_text=(
        "Optional, and better left out: without it the account has no password and the person is e-mailed a link to choose their own, so nobody else ever knows it. "
        "If given, it is checked like a sign-up password and stored hashed; it is never e-mailed or returned."))
    role = serializers.ChoiceField(choices=["user", "moderator"], default="user",
                                   help_text="`user` or `moderator`. An administrator account cannot be created here.")
    organization_id = serializers.IntegerField(required=False, allow_null=True,
                                               help_text="Moderators only. Needed when there is more than one organization.")
    full_name = serializers.CharField(required=False, allow_blank=True, max_length=150)
    reason = serializers.CharField(required=False, allow_blank=True, max_length=500, help_text=(
        "Required (at least 8 characters) when role is moderator: why an administrator adds this moderator instead of the organization's owner inviting them. Kept in the organization's audit log."))

    def validate_username(self, value):
        value = User.normalize_username(value).strip()
        if value and User.objects.filter(username__iexact=value).exists():
            raise serializers.ValidationError("A user with this username already exists.")
        return value

    def validate_email(self, value):
        return validate_unique_email(value)

    def validate_full_name(self, value):
        return " ".join((value or "").split())

    def validate(self, attrs):
        username = attrs.get("username") or derive_username(attrs["email"])
        first_name, last_name = split_full_name(attrs.get("full_name", ""))
        candidate = User(username=username, email=attrs["email"], first_name=first_name, last_name=last_name)
        if attrs.get("password"):
            try:
                password_validation.validate_password(attrs["password"], user=candidate)
            except DjangoValidationError as error:
                raise serializers.ValidationError({"password": list(error.messages)}) from error
        attrs["username"] = username
        organization_id = attrs.get("organization_id")
        if attrs["role"] == "moderator":
            attrs["reason"] = clean_override_reason(attrs.get("reason"))
            attrs["organization"] = resolve_moderator_organization(organization_id)
        elif organization_id is not None:
            raise serializers.ValidationError({"organization_id": ["Only a moderator is placed in an organization."]})
        return attrs


# -- User dashboard (GET /api/user/dashboard/) --------------------------------
# The response is rendered through these serializers, and a test compares them
# with accounts.dashboard.build_user_dashboard key by key.

class DashboardSummarySerializer(serializers.Serializer):
    total_images = serializers.IntegerField(help_text="Every image the user uploaded, accepted or rejected.")
    upload_batches = serializers.IntegerField()
    enhanced_images = serializers.IntegerField(help_text="Distinct images with at least one completed enhancement.")
    accepted_images = serializers.IntegerField(help_text="Completed quality decisions of 'accepted'.")
    rejected_images = serializers.IntegerField(
        help_text="Uploads rejected at validation plus uploaded images whose quality decision is 'rejected'.",
    )
    needs_review_images = serializers.IntegerField()
    average_quality_score = serializers.FloatField(help_text="Mean overall quality score (0-100); 0 when none.")
    most_common_rejection_reason = serializers.CharField(allow_null=True)
    processing_images = serializers.IntegerField(help_text="Images with enhancement or quality analysis in flight.")
    failed_images = serializers.IntegerField()
    identity_groups = serializers.IntegerField()
    identity_grouped_images = serializers.IntegerField()
    identity_review_items = serializers.IntegerField()
    identity_groups_available = serializers.BooleanField(help_text="False when identity grouping is switched off.")
    storage_bytes = serializers.IntegerField(help_text="Originals, standardized copies and enhanced outputs, including those of photographs in the trash (they are still stored).")
    trash_images = serializers.IntegerField(help_text="Photographs in the trash. They are not counted in any other figure here.")
    trash_bytes = serializers.IntegerField(help_text="Size of the originals in the trash.")


class DashboardDaySerializer(serializers.Serializer):
    date = serializers.DateField(help_text="Server local date.")
    uploads = serializers.IntegerField()
    accepted = serializers.IntegerField(help_text="Images given an 'accepted' quality decision that day.")
    rejected = serializers.IntegerField(help_text="Images given a 'rejected' quality decision that day.")


class DashboardRecentUploadSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    filename = serializers.CharField()
    status = serializers.CharField()
    batch_id = serializers.IntegerField()
    uploaded_at = serializers.DateTimeField()


class DashboardActivitySerializer(serializers.Serializer):
    type = serializers.CharField(help_text="e.g. image_uploaded, enhancement_completed, quality_rejected.")
    message = serializers.CharField()
    image_id = serializers.IntegerField()
    status = serializers.CharField()
    created_at = serializers.DateTimeField()
    enhancement_id = serializers.IntegerField(required=False)
    validation_id = serializers.IntegerField(required=False)
    quality_id = serializers.IntegerField(required=False)


class UserDashboardSerializer(serializers.Serializer):
    summary = DashboardSummarySerializer()
    uploads_last_7_days = DashboardDaySerializer(many=True, help_text="Seven rows, oldest first, zero-filled.")
    recent_uploads = DashboardRecentUploadSerializer(many=True, help_text="Up to five, newest first.")
    recent_activity = DashboardActivitySerializer(many=True, help_text="Newest first.")
