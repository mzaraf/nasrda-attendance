"""Best-effort email notifications. Mail must never interrupt a business action."""
import logging
import threading

from django.conf import settings
from django.core.mail import EmailMessage, get_connection, send_mail

logger = logging.getLogger(__name__)

# The agreed initial password for newly provisioned staff accounts. Staff are
# instructed to change it immediately after their first sign-in.
INITIAL_STAFF_PASSWORD = "nasrdastaffattendance"


def send_email(subject, message, recipients):
    recipients = list({email.strip() for email in recipients if email and email.strip()})
    # Do not even attempt an SMTP connection until the deployment has configured it.
    if not recipients or not getattr(settings, "EMAIL_HOST", "") or not getattr(settings, "DEFAULT_FROM_EMAIL", ""):
        return False
    try:
        # Keep the business action resilient, but let the server log the actual
        # SMTP reason so an administrator can correct mail configuration.
        return bool(send_mail(subject, message, settings.DEFAULT_FROM_EMAIL, recipients, fail_silently=False))
    except Exception:  # A mail outage must never break attendance or approvals.
        logger.exception("Email notification could not be sent")
        return False


def send_credentials(user, password, reason="Your account has been created"):
    return send_email(
        "NASRDA Staff Attendance account details",
        f"Hello {user.get_full_name() or user.ippis_number},\n\n{reason}.\n\n"
        f"Username (IPPIS Number): {user.ippis_number}\nPassword: {password}\n\n"
        "Please sign in and change this password immediately.\n\nNASRDA Staff Attendance System",
        [user.email],
    )


def send_credentials_batch(users, password, reason="Your account has been created"):
    """Deliver bulk-import credentials over one SMTP connection.

    This must be called only after the staff database transaction commits: an
    email cannot be undone if a later database operation rolls back.
    """
    users = [user for user in users if user.email]
    if not users or not getattr(settings, "EMAIL_HOST", "") or not getattr(settings, "DEFAULT_FROM_EMAIL", ""):
        return 0
    messages = [
        EmailMessage(
            "NASRDA Staff Attendance account details",
            f"Hello {user.get_full_name() or user.ippis_number},\n\n{reason}.\n\n"
            f"Username (IPPIS Number): {user.ippis_number}\nPassword: {password}\n\n"
            "Please sign in and change this password immediately.\n\nNASRDA Staff Attendance System",
            settings.DEFAULT_FROM_EMAIL,
            [user.email],
        )
        for user in users
    ]
    try:
        # One connection avoids opening an SMTP session for every staff member.
        return get_connection().send_messages(messages)
    except Exception:
        logger.exception("Bulk credential email delivery failed")
        return 0


def send_credentials_batch_async(users, password, reason="Your account has been created"):
    """Start post-commit credential delivery without delaying the HTTP request."""
    users = list(users)
    if not users:
        return 0
    thread = threading.Thread(
        target=send_credentials_batch,
        args=(users, password, reason),
        name="staff-credential-email",
        daemon=True,
    )
    thread.start()
    return len(users)
