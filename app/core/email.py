import logging
import smtplib
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.core.config import Settings

logger = logging.getLogger("app.email")

TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates"
env = Environment(
    loader=FileSystemLoader(TEMPLATE_DIR),
    autoescape=select_autoescape(["html", "xml"]),
)


def render_email(template: str, context: dict[str, Any]) -> tuple[str, str]:
    text = env.get_template(f"email/{template}.txt").render(**context)
    html = env.get_template(f"email/{template}.html").render(**context)
    return text, html


def send_email(
    settings: Settings,
    to: str,
    subject: str,
    body: str,
    html_body: str | None = None,
) -> None:
    """Send mail when SMTP is configured; otherwise log it for local development."""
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
    if html_body is not None:
        message.add_alternative(html_body, subtype="html")

    try:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=5) as server:
            if settings.smtp_use_tls:
                server.starttls()
            if settings.smtp_user and settings.smtp_password:
                server.login(
                    settings.smtp_user, settings.smtp_password.get_secret_value()
                )
            server.send_message(message)
    except OSError as exc:
        logger.warning(
            "email delivery failed",
            extra={"to": to, "subject": subject, "error": str(exc)},
        )
