from django.db import models
from django.db.models.functions import Lower


class ContactMessage(models.Model):
    """A message from the public contact form: stored, shown to the administrators (the admin inbox, and a notification) and delivered to the team by email.

    Kept for follow-up; deleted after CONTACT_MESSAGE_RETENTION_DAYS (contact.services.purge_old_messages).
    """

    class Reason(models.TextChoices):
        GENERAL = "General question", "General question"
        PARTNERSHIP = "Enterprise / Datamart partnership", "Enterprise / Datamart partnership"
        SUPPORT = "Technical support", "Technical support"
        ISSUE = "Report an issue", "Report an issue"
        OTHER = "Other", "Other"

    class Delivery(models.TextChoices):
        QUEUED = "queued", "Queued"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"
        SKIPPED = "skipped", "Not e-mailed (no recipient set); stored and shown in the admin inbox"

    name = models.CharField(max_length=120)
    email = models.EmailField()
    company = models.CharField(max_length=150, blank=True)
    reason = models.CharField(max_length=64, choices=Reason.choices)
    message = models.TextField()
    delivery_status = models.CharField(max_length=8, choices=Delivery.choices, default=Delivery.QUEUED)
    delivery_attempts = models.PositiveSmallIntegerField(default=0)
    delivered_at = models.DateTimeField(null=True, blank=True)
    failure_reason = models.CharField(max_length=255, blank=True)
    read_at = models.DateTimeField(null=True, blank=True, help_text="When an administrator opened it in the admin inbox; null = unread.")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]


class EarlyAccessSignup(models.Model):
    """An e-mail address left in the landing page's "Enter your email for early access" box. One row per address (case-insensitive)."""

    class AutoInvite(models.TextChoices):
        NONE = "", "Not invited automatically (an administrator invites by hand)"
        SENT = "sent", "Invitation sent automatically"
        ACCOUNT_EXISTS = "account_exists", "Not sent: an account with this address already exists"
        ALREADY_INVITED = "already_invited", "Not sent: an invitation for this address is already pending"
        FAILED = "failed", "Sending the invitation failed; invite by hand"

    email = models.EmailField()
    source = models.CharField(max_length=32, default="landing")
    read_at = models.DateTimeField(null=True, blank=True, help_text="When an administrator opened it in the admin inbox; null = unread.")
    # With EARLY_ACCESS_AUTO_INVITE on, the system sends a user-role invitation by itself (contact.services.submit_early_access).
    auto_invite = models.CharField(max_length=16, choices=AutoInvite.choices, blank=True, default="")
    invitation = models.ForeignKey("accounts.AccountInvitation", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [models.UniqueConstraint(Lower("email"), name="early_access_email_once")]
