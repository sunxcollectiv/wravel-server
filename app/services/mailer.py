"""The emails the server sends itself (so far, verification codes), through
Resend. Injected as a dependency so tests can read what was sent."""

import logging
from dataclasses import dataclass

from app.config import get_settings
from app.services.resend import ResendClient, ResendError, get_resend_client

logger = logging.getLogger(__name__)


class MailNotSent(Exception):
    pass


@dataclass(frozen=True)
class Mail:
    to: str
    subject: str
    text: str
    # The same message for mail apps that show HTML; text is the fallback.
    html: str | None = None


class Mailer:
    def __init__(self, resend: ResendClient, sender: str | None, environment: str) -> None:
        self._resend = resend
        self._sender = sender
        self._environment = environment

    def send(self, mail: Mail) -> None:
        """Raises MailNotSent if it wasn't. A local server with no MAIL_FROM
        logs the email instead, so registering works without Resend."""
        if not self._sender:
            if self._environment == "local":
                logger.warning(
                    "MAIL_FROM is not set; not sending to %s:\n%s\n\n%s",
                    mail.to, mail.subject, mail.text,
                )
                return
            raise MailNotSent("MAIL_FROM is not set")
        try:
            self._resend.send_email(
                sender=self._sender,
                to=mail.to,
                subject=mail.subject,
                text=mail.text,
                html=mail.html,
            )
        except ResendError as exc:
            logger.error("Couldn't email %s: %s", mail.to, exc)
            raise MailNotSent(str(exc)) from exc


def get_mailer() -> Mailer:
    settings = get_settings()
    return Mailer(get_resend_client(), settings.mail_from, settings.environment)
