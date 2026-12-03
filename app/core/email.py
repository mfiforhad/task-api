import logging
import smtplib
from email.message import EmailMessage

from app.core.config import Settings

logger = logging.getLogger("app.email")


def send_email(settings: Settings, to: str, subject: str, body: str) -> None:
    """Send mail when SMTP is configured; otherwise log it for local development.

    Production uses a real provider (chapter 11 covers SPF/DKIM/DMARC). The lab
    works with Mailpit or with the console outbox below, and never logs a token
    when ``smtp_host`` is configured.
    """
    if not settings.smtp_host:
        if settings.environment == "production":
            logger.error("SMTP is not configured; refusing to log message body")
        else:
            logger.info(
                "development email outbox",
                extra={"to": to, "subject": subject, "body": body},
            )
        return

    message = EmailMessage()
    message["From"] = settings.smtp_from
    message["To"] = to
    message["Subject"] = subject
    message.set_content(body)

    try:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=5) as server:
            server.send_message(message)
    except OSError as exc:
        logger.warning(
            "email delivery failed",
            extra={"to": to, "subject": subject, "error": str(exc)},
        )
