"""Jinja2 templates + stdlib smtplib, every send logged to `sent_emails`.

Called from the arq worker's job wrappers (app.worker.tasks, which run each
sync function in Starlette's threadpool, not `asyncio.to_thread`) -- there
is no request and thus no request DB session at all by then, so every
function here opens its own short-lived session via SessionLocal()
(the documented exception to the SessionLocal-outside-Depends ruff ban,
see pyproject.toml's per-file-ignores).
"""

import logging
import smtplib
import ssl
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import format_datetime, make_msgid
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urljoin

from jinja2 import Environment, FileSystemLoader, Template
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import get_settings, require_setting
from app.core.datetime_utils import get_app_timezone, local_now
from app.db.database import SessionLocal
from app.db.models.sent_email import SentEmail
from app.schemas.performance import BookingStatus

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates" / "email"
# autoescape=True: new_registration.html renders raw user-submitted
# registration fields (givenname/surname/phone) -- without escaping, a
# registration would let attacker-controlled HTML slip straight into a
# real mailbox (stored HTML-injection into the disponent's inbox).
_jinja_env = Environment(loader=FileSystemLoader(str(_TEMPLATES_DIR)), autoescape=True)

# smtplib has no timeout by default, so a stalled relay would block a worker
# thread until the job timeout.
_SMTP_TIMEOUT_SECONDS = 30

# Templates whose body carries a one-time link (a bearer credential until it
# expires): the copy stored in `sent_emails` keeps everything but the link.
_LINK_BEARING_TEMPLATES = frozenset({"verify-email", "password-reset"})
_REMOVED_LINK_PLACEHOLDER = "[Link entfernt]"


def _format_short_datetime(value: datetime) -> str:
    # Day WITHOUT leading zeros, month WITH leading zeros (unlike
    # `_format_notification_timestamp`, where neither has any) -- easy to
    # conflate. Rendered in Python rather than as a Jinja template
    # filter/global -- Jinja's type stubs don't model arbitrary-callable
    # globals cleanly, and every other value already reaches these templates
    # pre-formatted the same way (see e.g. send_password_reset_email's
    # `count=`).
    return f"{value.day}. {value.month:02d}. {value.year}, {value:%H:%M}"


def _format_ymd_timestamp(now: datetime) -> str:
    return now.strftime("%Y-%m-%d %H:%M")


def _format_notification_timestamp(now: datetime) -> str:
    # Day/month without leading zeros, unlike strftime's %d/%m.
    return f"{now.day}. {now.month}. {now.year}, {now.strftime('%H:%M')}"


@dataclass(frozen=True)
class MailKillSwitchStatus:
    """Frontend-facing kill-switch status -- see get_kill_switch_status().
    `sent` is exclusively for the Statistics page -- deliberately NOT part of
    EmailKillSwitchStatusOutput/GET /auth/me: a live counter on every login
    is unnecessary weight, it belongs on its own dedicated endpoint."""

    active: bool
    period_days: int
    threshold: int
    sent: int


def get_kill_switch_status(db: Session) -> MailKillSwitchStatus:
    """Rolling window (default 30 days) over `sent_emails`: once the summed
    recipient count (to+cc+bcc) of everything sent in the window reaches the
    threshold (default 950), mail sending switches globally to pure logging
    -- never a failed request, see _send_templated_email. Public (unlike
    the private helpers around it) because it also drives the frontend's
    proactive warning icon/card (GET /auth/me, MessageToContactpersonView,
    MessageToCastView) and the Statistics page's "sent" counter.

    Fail-safe: if the counting query itself fails, treat mail as disabled rather than
    risk silently missing an over-threshold state. `sent` reports the configured
    threshold itself in that case (the real count is genuinely unknown, but
    `active=True` already signals "at/over limit" -- reporting anything below threshold
    there would visually contradict that)."""
    settings = get_settings()
    try:
        window_start = datetime.now(UTC) - timedelta(
            days=settings.mail_kill_switch_period_days
        )
        total_recipients = db.execute(
            select(func.coalesce(func.sum(SentEmail.recipient_count), 0)).where(
                SentEmail.created_at >= window_start
            )
        ).scalar_one()
    except SQLAlchemyError:
        logger.exception("Failed to evaluate mail kill switch; treating as active.")
        return MailKillSwitchStatus(
            active=True,
            period_days=settings.mail_kill_switch_period_days,
            threshold=settings.mail_kill_switch_threshold,
            sent=settings.mail_kill_switch_threshold,
        )
    return MailKillSwitchStatus(
        active=total_recipients >= settings.mail_kill_switch_threshold,
        period_days=settings.mail_kill_switch_period_days,
        threshold=settings.mail_kill_switch_threshold,
        sent=total_recipients,
    )


def _build_from_header() -> tuple[str, str]:
    settings = get_settings()
    return (
        settings.smtp_from_email,
        f'"{settings.smtp_from_name}" <{settings.smtp_from_email}>',
    )


def _add_identity_headers(msg: MIMEMultipart) -> None:
    """Date and Message-ID, set here rather than left to the relay.

    Spam filters count a mail without them against it, and a Message-ID of
    our own tells a mail delivered twice from one sent twice. The id carries
    the domain of the sender address: make_msgid's default, the host name,
    would be the container's internal name. The date is in the app's time
    zone with its offset, since the container itself runs in UTC.
    """
    domain = get_settings().smtp_from_email.rpartition("@")[2]
    msg["Date"] = format_datetime(datetime.now(get_app_timezone()))
    msg["Message-ID"] = make_msgid(domain=domain)


def _login_if_configured(server: smtplib.SMTP) -> None:
    """Authenticate only when both credentials are configured; a relay that
    needs no authentication is configured by leaving them unset."""
    settings = get_settings()
    if settings.smtp_user is None or settings.smtp_password is None:
        return
    server.login(settings.smtp_user, settings.smtp_password.get_secret_value())


def _send_message(msg: MIMEMultipart, recipients: list[str]) -> None:
    settings = get_settings()
    smtp_host = require_setting(settings.smtp_host, "SMTP_HOST")
    smtp_port = require_setting(settings.smtp_port, "SMTP_PORT")
    from_email = settings.smtp_from_email
    # Verify the server certificate and host name: smtplib's own default
    # context does neither, which would let anyone on the network path read
    # the credentials and the mail.
    tls_context = ssl.create_default_context()

    if smtp_port == 465:
        with smtplib.SMTP_SSL(
            smtp_host, smtp_port, timeout=_SMTP_TIMEOUT_SECONDS, context=tls_context
        ) as server:
            _login_if_configured(server)
            server.sendmail(from_email, recipients, msg.as_string())
    else:
        with smtplib.SMTP(
            smtp_host, smtp_port, timeout=_SMTP_TIMEOUT_SECONDS
        ) as server:
            server.ehlo()
            if not server.has_extn("STARTTLS"):
                msg_text = (
                    f"SMTP server {smtp_host}:{smtp_port} does not offer "
                    "STARTTLS -- refusing to send credentials and mail in "
                    "plaintext."
                )
                raise RuntimeError(msg_text)
            server.starttls(context=tls_context)
            server.ehlo()
            _login_if_configured(server)
            server.sendmail(from_email, recipients, msg.as_string())


def _storable_body(
    template: Template,
    html_content: str,
    template_key: str,
    context: dict[str, object],
) -> str:
    """The mail body as it is persisted in `sent_emails`. For link-bearing
    templates the template is rendered again with a placeholder instead of
    the one-time URL, so the log table, the admin viewer, the SQL browser and
    the database backups never hold a usable verification or password-reset
    link (a token at rest is a risk, which is why password_reset_tokens
    keeps only a hash)."""
    if template_key not in _LINK_BEARING_TEMPLATES:
        return html_content
    return template.render(**{**context, "url": _REMOVED_LINK_PLACEHOLDER})


def _log_sent_email(
    to_str: str,
    subject: str,
    html_body: str,
    template_key: str,
    *,
    use_bcc: bool = False,
) -> None:
    settings = get_settings()
    try:
        db = SessionLocal()
        try:
            db.add(
                SentEmail(
                    mail_from=settings.smtp_from_email,
                    to=None if use_bcc else to_str,
                    bcc=to_str if use_bcc else None,
                    subject=subject,
                    body=html_body,
                    template_key=template_key,
                    mailer="smtp",
                )
            )
            db.commit()
        finally:
            db.close()
    except SQLAlchemyError:
        # A logging failure must never make an already-sent email look
        # like it failed -- log and move on.
        logger.exception("Failed to log sent email (template=%s)", template_key)


def _kill_switch_active() -> bool:
    db = SessionLocal()
    try:
        return get_kill_switch_status(db).active
    finally:
        db.close()


def _send_templated_email(
    to_emails: list[str],
    subject: str,
    template_name: str,
    template_key: str,
    *,
    use_bcc: bool = False,
    respect_kill_switch: bool = True,
    **context: object,
) -> None:
    settings = get_settings()
    to_str = ", ".join(to_emails)

    if respect_kill_switch and _kill_switch_active():
        logger.warning(
            "Mail suppressed by kill switch (>=%d recipients in the last %d days): "
            "template=%s, to=%s",
            settings.mail_kill_switch_threshold,
            settings.mail_kill_switch_period_days,
            template_key,
            to_str,
        )
        return

    template = _jinja_env.get_template(template_name)
    html_content = template.render(**context)
    _from_email, from_header = _build_from_header()

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = from_header
    # BCC: every address in `to_emails` is still delivered individually via
    # the SMTP envelope (`_send_message`'s `recipients` argument controls
    # actual delivery, independent of this header) -- but the visible "To"
    # header shows only our own sender address instead of the full list, so
    # a multi-recipient blast (e.g. MessageToCast) never exposes one
    # recipient's address to another (data protection).
    msg["To"] = from_header if use_bcc else to_str
    msg["Reply-To"] = f'"{settings.smtp_from_name}" <{settings.mail_disponent}>'
    _add_identity_headers(msg)
    msg.attach(MIMEText(html_content, "html", "utf-8"))

    _send_message(msg, to_emails)
    _log_sent_email(
        to_str,
        subject,
        _storable_body(template, html_content, template_key, context),
        template_key,
        use_bcc=use_bcc,
    )


def send_verification_email(to_email: str, verify_url: str) -> None:
    now = local_now()
    subject = f"E-Mail-Adresse bestätigen ({_format_notification_timestamp(now)})"
    _send_templated_email(
        [to_email], subject, "verify_email.html", "verify-email", url=verify_url
    )


def send_password_reset_email(to_email: str, reset_url: str) -> None:
    now = local_now()
    timestamp = _format_notification_timestamp(now)
    subject = f"Benachrichtigung zur Passwort-Rücksetzung ({timestamp})"
    settings = get_settings()
    _send_templated_email(
        [to_email],
        subject,
        "reset_password.html",
        "password-reset",
        url=reset_url,
        count=settings.password_reset_ttl_minutes,
    )


def _frontend_page_url(page: str) -> str:
    # All frontend pages share one origin, and the verification link setting is
    # the one every deployment configures already: the other pages are derived
    # from it instead of adding one variable per page.
    verify_url = require_setting(
        get_settings().frontend_verify_email_url, "FRONTEND_VERIFY_EMAIL_URL"
    )
    return urljoin(verify_url, f"/{page}")


def send_registration_account_exists_email(to_email: str) -> None:
    """Sent instead of a verification mail when someone registers with an
    address that already has an account."""
    _send_templated_email(
        [to_email],
        "Registrierung mit bereits bekannter Adresse",
        "registration_account_exists.html",
        "registration-account-exists",
        login_url=_frontend_page_url("login"),
        forgot_password_url=_frontend_page_url("forgot-password"),
    )


def send_registration_entry_exists_email(
    to_email: str, *, givenname: str, surname: str
) -> None:
    """Sent instead of a verification mail when the name is already taken
    (or the address belongs to a deleted account) and no account was created."""
    _send_templated_email(
        [to_email],
        "Registrierung: Name bereits vorhanden",
        "registration_entry_exists.html",
        "registration-entry-exists",
        name=f"{givenname} {surname}",
        disponent_email=get_settings().mail_disponent,
    )


def send_new_registration_notice(
    *, surname: str, givenname: str, email: str, phone: str | None
) -> None:
    """Takes plain fields, not a User ORM instance -- this runs inside a
    arq job, long after the request's DB session (and thus the User
    instance's attribute access) has already been closed."""
    settings = get_settings()
    now = local_now()
    timestamp = _format_ymd_timestamp(now)
    subject = f"Benachrichtigung über eine neue Registrierung ({timestamp})"
    _send_templated_email(
        [settings.mail_disponent],
        subject,
        "new_registration.html",
        "new-registration",
        surname=surname,
        givenname=givenname,
        email=email,
        phone=phone,
    )


@dataclass(frozen=True)
class BookingStatusMailEntry:
    """One row of a `send_booking_status_email` mail -- one per
    BookingLog transition."""

    ordinariumwork_artist_name: str
    ordinariumwork_name: str
    schedule: datetime
    location_name: str
    location_address: str | None
    user_name: str
    booked: bool


def _booking_status_entry_context(entry: BookingStatusMailEntry) -> dict[str, object]:
    return {**asdict(entry), "schedule": _format_short_datetime(entry.schedule)}


def send_booking_status_email(
    to_email: str, entries: list[BookingStatusMailEntry]
) -> None:
    """Booking-status notification, sent by the
    `notify_upcoming_booking_status` scheduled job (see
    app.services.booking_jobs) -- one mail per user, bundling every
    booking-log transition they haven't been notified about yet."""
    now = local_now()
    subject = f"Benachrichtigung Buchungs-Status ({_format_ymd_timestamp(now)})"
    _send_templated_email(
        [to_email],
        subject,
        "booking_status.html",
        "booking-status",
        entries=[_booking_status_entry_context(entry) for entry in entries],
    )


@dataclass(frozen=True)
class BookingCanceledMailEntry:
    """Template variables of the `booked_or_standby_canceled` mail."""

    ordinariumwork_artist_name: str
    ordinariumwork_name: str
    schedule: datetime
    location_name: str
    location_address: str | None
    previous_status: int
    position_name: str

    @property
    def previous_status_label(self) -> str:
        labels: dict[int, str] = {
            BookingStatus.STANDBY: "Standby",
            BookingStatus.BOOKED: "Gebucht",
        }
        return labels.get(
            self.previous_status, f"[unbekannter Status: {self.previous_status}]"
        )


def send_booked_or_standby_canceled_email(
    to_emails: list[str], canceling_user_name: str, entry: BookingCanceledMailEntry
) -> None:
    """Cancellation notice -- sent synchronously to every `disponent` user when
    someone self-cancels a booking/standby
    (booking_status_service.change_user_request_status)."""
    now = local_now()
    subject = f"Eine Buchung wurde storniert! ({_format_ymd_timestamp(now)})"
    _send_templated_email(
        to_emails,
        subject,
        "booked_or_standby_canceled.html",
        "booked-or-standby-canceled",
        canceling_user_name=canceling_user_name,
        entry={
            **asdict(entry),
            "schedule": _format_short_datetime(entry.schedule),
            "previous_status_label": entry.previous_status_label,
        },
    )


def send_user_message_email(
    to_emails: list[str], sender_name: str, message: str
) -> None:
    """Free-text message mail, used by both the Selfadmin/Support "message a
    contact person" feature and MessageToCast (see
    message_service.send_message_to_cast). Sent via Bcc (data protection):
    `to_emails` here is a disponent-picked, potentially large group of
    musicians/singers who don't necessarily know each other and have no
    reason to see one another's address, unlike e.g. the small, fixed
    disponent group send_booked_or_standby_canceled_email addresses."""
    now = local_now()
    subject = f"Kirchenmusik-Benachrichtigung ({_format_ymd_timestamp(now)})"
    _send_templated_email(
        to_emails,
        subject,
        "user_message.html",
        "user-message",
        use_bcc=True,
        sender_name=sender_name,
        message=message,
    )


def send_job_failure_alert(
    to_emails: list[str], *, stage: str, job: str, details: str
) -> None:
    """Tells the operator that a scheduled job failed.

    Ignores the kill switch: the switch guards the monthly quota against
    mass mailings, while an alarm matters most when something has gone
    wrong. Alarms are rare (the host sends at most one per job every six
    hours), and each one is still logged and counted like any other mail.
    """
    now = local_now()
    _send_templated_email(
        to_emails,
        f"[OSA {stage}] Job fehlgeschlagen: {job} ({_format_ymd_timestamp(now)})",
        "job_failure.html",
        "job-failure",
        respect_kill_switch=False,
        stage=stage,
        job=job,
        details=details,
        when=_format_short_datetime(now),
    )
