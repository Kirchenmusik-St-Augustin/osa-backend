import ssl
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from jinja2 import Template
from pydantic import SecretStr
from sqlalchemy.exc import SQLAlchemyError

from app.core import mailer
from app.db.models.sent_email import SentEmail
from tests.sent_emails import sent_email


@pytest.fixture(autouse=True)
def _clear_sent_emails(db_session):
    """The shared test-session DB has no per-test transaction
    rollback (unlike a per-test SAVEPOINT setup) -- kill-switch tests
    count ALL rows in `sent_emails`, so leftover rows from an earlier
    test would otherwise make these tests order-dependent."""
    db_session.query(SentEmail).delete()
    db_session.commit()
    return


def test_format_ymd_timestamp():
    now = datetime(2026, 3, 5, 9, 7, tzinfo=UTC)
    assert mailer._format_ymd_timestamp(now) == "2026-03-05 09:07"


def test_format_short_datetime_pads_month_but_not_day():
    # Day without leading zeros, month WITH leading zeros -- a single-digit
    # month must not be conflated with the day's no-padding rule.
    assert (
        mailer._format_short_datetime(datetime(2026, 3, 5, 9, 7, tzinfo=UTC))
        == "5. 03. 2026, 09:07"
    )


def test_format_short_datetime_uses_24_hour_clock():
    assert (
        mailer._format_short_datetime(datetime(2026, 12, 24, 18, 30, tzinfo=UTC))
        == "24. 12. 2026, 18:30"
    )


def test_format_notification_timestamp_has_no_leading_zeros():
    now = datetime(2026, 3, 5, 9, 7, tzinfo=UTC)
    assert mailer._format_notification_timestamp(now) == "5. 3. 2026, 09:07"


def test_kill_switch_inactive_with_no_prior_emails(db_session):
    status = mailer.get_kill_switch_status(db_session)
    assert status.active is False
    assert status.period_days == 30
    assert status.threshold == 950
    assert status.sent == 0


def test_kill_switch_activates_at_threshold(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("MAIL_KILL_SWITCH_THRESHOLD", "3")
    now = datetime.now(UTC)
    db_session.add(
        sent_email(to="a@example.test, b@example.test, c@example.test", created_at=now)
    )
    db_session.commit()

    status = mailer.get_kill_switch_status(db_session)
    assert status.active is True
    assert status.threshold == 3
    assert status.sent == 3


def test_kill_switch_ignores_emails_outside_rolling_window(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("MAIL_KILL_SWITCH_THRESHOLD", "1")
    monkeypatch.setenv("MAIL_KILL_SWITCH_PERIOD_DAYS", "30")
    stale = datetime.now(UTC) - timedelta(days=31)
    db_session.add(sent_email(to="a@example.test", created_at=stale))
    db_session.commit()

    assert mailer.get_kill_switch_status(db_session).active is False


def test_kill_switch_fails_safe_to_active_on_db_error():
    """A failed count query must never silently look like "mail sending is
    fine"."""
    broken_session = MagicMock()
    broken_session.execute.side_effect = SQLAlchemyError("boom")

    status = mailer.get_kill_switch_status(broken_session)

    assert status.active is True
    assert status.period_days == 30
    assert status.threshold == 950
    # Real count is unknown -- reports the threshold itself, consistent
    # with active=True (not a false "0 sent" contradicting the warning).
    assert status.sent == 950


def _make_smtp_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SMTP_HOST", "smtp.test.invalid")
    monkeypatch.setenv("SMTP_PORT", "587")


def test_send_verification_email_sends_and_logs(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    _make_smtp_settings(monkeypatch)

    with patch("app.core.mailer._send_message") as mock_send:
        mailer.send_verification_email(
            "user@example.test", "https://x.test/verify?token=abc"
        )

    mock_send.assert_called_once()
    recipients = mock_send.call_args.args[1]
    assert recipients == ["user@example.test"]

    row = (
        db_session.query(SentEmail)
        .filter(SentEmail.template_key == "verify-email")
        .one()
    )
    assert row.to == "user@example.test"
    assert "verify" in row.body.lower() or "bestätig" in row.body.lower()


def test_send_verification_email_subject_uses_app_timezone_not_utc(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """Regression: email subjects must show Settings.app_timezone
    wall-clock, not UTC (datetime.now(UTC) must never leak straight into
    the subject). fixed_local is chosen so that UTC and Vienna (CEST,
    UTC+2) render both a different hour AND a different calendar day -- a
    coincidental hour match wouldn't catch the bug."""
    _make_smtp_settings(monkeypatch)
    fixed_local = datetime(2026, 8, 15, 0, 30)  # noqa: DTZ001 -- naive Vienna wall-clock
    monkeypatch.setattr(mailer, "local_now", lambda: fixed_local)

    with patch("app.core.mailer._send_message"):
        mailer.send_verification_email("user@example.test", "https://x.test/verify")

    row = (
        db_session.query(SentEmail)
        .filter(SentEmail.template_key == "verify-email")
        .one()
    )
    assert "15. 8. 2026, 00:30" in row.subject


def test_send_user_message_email_subject_uses_app_timezone_not_utc(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """Same regression as above, covering the _format_ymd_timestamp code
    path (distinct from _format_notification_timestamp)."""
    _make_smtp_settings(monkeypatch)
    fixed_local = datetime(2026, 8, 15, 0, 30)  # noqa: DTZ001 -- naive Vienna wall-clock
    monkeypatch.setattr(mailer, "local_now", lambda: fixed_local)

    with patch("app.core.mailer._send_message"):
        mailer.send_user_message_email(["a@example.test"], "Muster, Max", "Hallo!")

    row = (
        db_session.query(SentEmail)
        .filter(SentEmail.template_key == "user-message")
        .one()
    )
    assert "2026-08-15 00:30" in row.subject


def test_send_password_reset_email_body_contains_ttl_minutes(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    _make_smtp_settings(monkeypatch)

    with patch("app.core.mailer._send_message"):
        mailer.send_password_reset_email(
            "user@example.test", "https://x.test/reset?token=abc"
        )

    row = (
        db_session.query(SentEmail)
        .filter(SentEmail.template_key == "password-reset")
        .one()
    )
    assert "60 Minuten" in row.body


def test_send_new_registration_notice_goes_to_disponent_address(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    _make_smtp_settings(monkeypatch)
    monkeypatch.setenv("MAIL_DISPONENT", "einteilung@hochamt.at")

    with patch("app.core.mailer._send_message") as mock_send:
        mailer.send_new_registration_notice(
            surname="SCHIMPL",
            givenname="Michael",
            email="m@example.test",
            phone="+43 1 234",
        )

    recipients = mock_send.call_args.args[1]
    assert recipients == ["einteilung@hochamt.at"]

    row = (
        db_session.query(SentEmail)
        .filter(SentEmail.template_key == "new-registration")
        .one()
    )
    assert "SCHIMPL" in row.body
    assert "Michael" in row.body


def test_kill_switch_suppresses_send_without_logging_or_sending(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    _make_smtp_settings(monkeypatch)
    monkeypatch.setenv("MAIL_KILL_SWITCH_THRESHOLD", "1")
    db_session.add(
        sent_email(to="preexisting@example.test", created_at=datetime.now(UTC))
    )
    db_session.commit()

    rows_before = db_session.query(SentEmail).count()

    with patch("app.core.mailer._send_message") as mock_send:
        mailer.send_verification_email("user@example.test", "https://x.test/verify")

    mock_send.assert_not_called()
    assert db_session.query(SentEmail).count() == rows_before


def test_send_message_uses_ssl_for_port_465(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SMTP_HOST", "smtp.test.invalid")
    monkeypatch.setenv("SMTP_PORT", "465")
    monkeypatch.setenv("SMTP_USER", "user")
    monkeypatch.setenv("SMTP_PASSWORD", "secret")

    with patch("app.core.mailer.smtplib.SMTP_SSL") as mock_ssl:
        mock_server = mock_ssl.return_value.__enter__.return_value
        mailer._send_message(MagicMock(), ["a@example.test"])

    mock_ssl.assert_called_once()
    assert mock_ssl.call_args.args == ("smtp.test.invalid", 465)
    assert mock_ssl.call_args.kwargs["timeout"] == 30
    assert mock_ssl.call_args.kwargs["context"].verify_mode == ssl.CERT_REQUIRED
    assert mock_ssl.call_args.kwargs["context"].check_hostname is True
    mock_server.login.assert_called_once_with("user", "secret")


def test_send_message_uses_starttls_when_available(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SMTP_HOST", "smtp.test.invalid")
    monkeypatch.setenv("SMTP_PORT", "587")

    with patch("app.core.mailer.smtplib.SMTP") as mock_smtp:
        mock_server = mock_smtp.return_value.__enter__.return_value
        mock_server.has_extn.return_value = True
        mailer._send_message(MagicMock(), ["a@example.test"])

    mock_server.starttls.assert_called_once()
    assert mock_server.ehlo.call_count == 2


def test_starttls_connection_verifies_the_server_certificate_and_times_out(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("SMTP_HOST", "smtp.test.invalid")
    monkeypatch.setenv("SMTP_PORT", "587")

    with patch("app.core.mailer.smtplib.SMTP") as mock_smtp:
        mock_server = mock_smtp.return_value.__enter__.return_value
        mock_server.has_extn.return_value = True
        mailer._send_message(MagicMock(), ["a@example.test"])

    context = mock_server.starttls.call_args.kwargs["context"]
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert mock_smtp.call_args.kwargs["timeout"] == 30


def test_send_message_refuses_to_send_when_starttls_unavailable(
    monkeypatch: pytest.MonkeyPatch,
):
    # Silently falling back to plaintext would leak SMTP login credentials
    # (and the mail body) to anyone on the network path -- a server that
    # stops offering STARTTLS must fail the send, not degrade quietly.
    monkeypatch.setenv("SMTP_HOST", "smtp.test.invalid")
    monkeypatch.setenv("SMTP_PORT", "587")

    with patch("app.core.mailer.smtplib.SMTP") as mock_smtp:
        mock_server = mock_smtp.return_value.__enter__.return_value
        mock_server.has_extn.return_value = False
        with pytest.raises(RuntimeError, match="STARTTLS"):
            mailer._send_message(MagicMock(), ["a@example.test"])

    mock_server.starttls.assert_not_called()
    mock_server.login.assert_not_called()
    mock_server.sendmail.assert_not_called()


def test_send_message_skips_login_without_credentials(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("SMTP_HOST", "smtp.test.invalid")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.delenv("SMTP_USER", raising=False)
    monkeypatch.delenv("SMTP_PASSWORD", raising=False)

    with patch("app.core.mailer.smtplib.SMTP") as mock_smtp:
        mock_server = mock_smtp.return_value.__enter__.return_value
        mock_server.has_extn.return_value = True
        mailer._send_message(MagicMock(), ["a@example.test"])

    mock_server.login.assert_not_called()
    mock_server.sendmail.assert_called_once()


def test_send_message_skips_login_over_ssl_without_credentials(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("SMTP_HOST", "smtp.test.invalid")
    monkeypatch.setenv("SMTP_PORT", "465")
    monkeypatch.delenv("SMTP_USER", raising=False)
    monkeypatch.delenv("SMTP_PASSWORD", raising=False)

    with patch("app.core.mailer.smtplib.SMTP_SSL") as mock_ssl:
        mock_server = mock_ssl.return_value.__enter__.return_value
        mailer._send_message(MagicMock(), ["a@example.test"])

    mock_server.login.assert_not_called()
    mock_server.sendmail.assert_called_once()


@pytest.mark.parametrize(
    ("user", "password"),
    [("user", None), (None, SecretStr("secret"))],
    ids=["only-user", "only-password"],
)
def test_login_is_skipped_when_only_one_credential_is_set(
    monkeypatch: pytest.MonkeyPatch, user: str | None, password: SecretStr | None
):
    # Settings refuse such a pair at boot; the helper still must never log in
    # with half a credential.
    monkeypatch.setattr(
        mailer,
        "get_settings",
        lambda: SimpleNamespace(smtp_user=user, smtp_password=password),
    )
    server = MagicMock()

    mailer._login_if_configured(server)

    server.login.assert_not_called()


def test_send_message_logs_in_with_the_word_null_as_a_real_credential(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("SMTP_HOST", "smtp.test.invalid")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_USER", "null")
    monkeypatch.setenv("SMTP_PASSWORD", "null")

    with patch("app.core.mailer.smtplib.SMTP") as mock_smtp:
        mock_server = mock_smtp.return_value.__enter__.return_value
        mock_server.has_extn.return_value = True
        mailer._send_message(MagicMock(), ["a@example.test"])

    mock_server.login.assert_called_once_with("null", "null")


def test_send_message_logs_in_after_starttls(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SMTP_HOST", "smtp.test.invalid")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_USER", "user")
    monkeypatch.setenv("SMTP_PASSWORD", "secret")

    with patch("app.core.mailer.smtplib.SMTP") as mock_smtp:
        mock_server = mock_smtp.return_value.__enter__.return_value
        mock_server.has_extn.return_value = True
        mailer._send_message(MagicMock(), ["a@example.test"])

    mock_server.login.assert_called_once_with("user", "secret")
    method_names = [call[0] for call in mock_server.method_calls]
    assert method_names.index("starttls") < method_names.index("login")


def test_send_message_requires_smtp_host_and_port(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.delenv("SMTP_PORT", raising=False)

    with pytest.raises(RuntimeError, match="SMTP_HOST"):
        mailer._send_message(MagicMock(), ["a@example.test"])


def test_log_sent_email_swallows_db_errors(caplog):
    with patch("app.core.mailer.SessionLocal") as mock_session_local:
        mock_session_local.return_value.commit.side_effect = SQLAlchemyError("boom")
        mailer._log_sent_email("a@example.test", "Subject", "<p>hi</p>", "test-key")

    assert "Failed to log sent email" in caplog.text


def _booking_status_entry(**overrides: object) -> mailer.BookingStatusMailEntry:
    defaults: dict[str, object] = {
        "ordinariumwork_artist_name": "MOZART Wolfgang Amadé",
        "ordinariumwork_name": "Krönungsmesse",
        "schedule": datetime(2026, 8, 9, 11, 0, tzinfo=UTC),
        "location_name": "Augustinerkirche",
        "location_address": "Augustinerstraße 3",
        "user_name": "Muster, Max",
        "booked": True,
    }
    defaults.update(overrides)
    return mailer.BookingStatusMailEntry(**defaults)  # type: ignore[arg-type]


class TestSendBookingStatusEmail:
    def test_sends_and_logs_with_singular_intro_for_one_entry(
        self, db_session, monkeypatch: pytest.MonkeyPatch
    ):
        _make_smtp_settings(monkeypatch)
        with patch("app.core.mailer._send_message") as mock_send:
            mailer.send_booking_status_email(
                "user@example.test", [_booking_status_entry()]
            )

        recipients = mock_send.call_args.args[1]
        assert recipients == ["user@example.test"]
        row = (
            db_session.query(SentEmail)
            .filter(SentEmail.template_key == "booking-status")
            .one()
        )
        assert "die folgende Aufführung" in row.body
        assert "gebucht" in row.body
        assert "9. 08. 2026, 11:00" in row.body

    def test_plural_intro_for_multiple_entries(
        self, db_session, monkeypatch: pytest.MonkeyPatch
    ):
        _make_smtp_settings(monkeypatch)
        with patch("app.core.mailer._send_message"):
            mailer.send_booking_status_email(
                "user@example.test",
                [_booking_status_entry(), _booking_status_entry(booked=False)],
            )

        row = (
            db_session.query(SentEmail)
            .filter(SentEmail.template_key == "booking-status")
            .one()
        )
        assert "die folgenden Aufführungen" in row.body
        assert "nicht gebucht" in row.body


class TestBookingCanceledMailEntryLabel:
    @staticmethod
    def _entry(previous_status: int) -> mailer.BookingCanceledMailEntry:
        return mailer.BookingCanceledMailEntry(
            ordinariumwork_artist_name="HAYDN Joseph",
            ordinariumwork_name="Nelsonmesse",
            schedule=datetime(2026, 9, 1, 10, 0, tzinfo=UTC),
            location_name="Stephansdom",
            location_address=None,
            previous_status=previous_status,
            position_name="Violine 1",
        )

    def test_names_standby_and_booked(self):
        assert self._entry(3).previous_status_label == "Standby"
        assert self._entry(4).previous_status_label == "Gebucht"

    def test_marks_any_other_status_as_unknown(self):
        assert self._entry(1).previous_status_label == "[unbekannter Status: 1]"


class TestSendBookedOrStandbyCanceledEmail:
    def test_sends_to_all_disponent_addresses(
        self, db_session, monkeypatch: pytest.MonkeyPatch
    ):
        _make_smtp_settings(monkeypatch)
        entry = mailer.BookingCanceledMailEntry(
            ordinariumwork_artist_name="HAYDN Joseph",
            ordinariumwork_name="Nelsonmesse",
            schedule=datetime(2026, 9, 1, 10, 0, tzinfo=UTC),
            location_name="Stephansdom",
            location_address=None,
            previous_status=4,
            position_name="Violine 1",
        )
        with patch("app.core.mailer._send_message") as mock_send:
            mailer.send_booked_or_standby_canceled_email(
                ["disponent1@example.test", "disponent2@example.test"],
                "Muster, Max",
                entry,
            )

        recipients = mock_send.call_args.args[1]
        assert recipients == ["disponent1@example.test", "disponent2@example.test"]
        row = (
            db_session.query(SentEmail)
            .filter(SentEmail.template_key == "booked-or-standby-canceled")
            .one()
        )
        assert "Muster, Max hat soeben folgende Buchung storniert" in row.body
        assert "Gebucht" in row.body
        assert "Violine 1" in row.body
        assert "1. 09. 2026, 10:00" in row.body


class TestSendRegistrationConflictEmails:
    def test_known_address_mail_links_to_login_and_password_reset(
        self, db_session, monkeypatch: pytest.MonkeyPatch
    ):
        _make_smtp_settings(monkeypatch)
        monkeypatch.setenv(
            "FRONTEND_VERIFY_EMAIL_URL", "https://app.example.com/verify-email"
        )
        with patch("app.core.mailer._send_message") as mock_send:
            mailer.send_registration_account_exists_email("user@example.test")

        message, recipients = mock_send.call_args.args
        assert message["Subject"] == "Registrierung mit bereits bekannter Adresse"
        assert recipients == ["user@example.test"]
        row = (
            db_session.query(SentEmail)
            .filter(SentEmail.template_key == "registration-account-exists")
            .one()
        )
        assert "Du hast bereits ein Konto" in row.body
        assert '<a href="https://app.example.com/login">Anmelden</a>' in row.body
        assert (
            '<a href="https://app.example.com/forgot-password">Passwort vergessen</a>'
            in row.body
        )

    def test_known_address_mail_needs_the_frontend_url(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        _make_smtp_settings(monkeypatch)
        monkeypatch.delenv("FRONTEND_VERIFY_EMAIL_URL", raising=False)

        with (
            patch("app.core.mailer._send_message") as mock_send,
            pytest.raises(RuntimeError, match="FRONTEND_VERIFY_EMAIL_URL"),
        ):
            mailer.send_registration_account_exists_email("user@example.test")

        mock_send.assert_not_called()

    def test_taken_name_mail_names_the_person_and_the_disposition(
        self, db_session, monkeypatch: pytest.MonkeyPatch
    ):
        _make_smtp_settings(monkeypatch)
        monkeypatch.setenv("MAIL_DISPONENT", "disposition@example.com")
        with patch("app.core.mailer._send_message") as mock_send:
            mailer.send_registration_entry_exists_email(
                "user@example.test", givenname="Max", surname="Muster"
            )

        message, recipients = mock_send.call_args.args
        assert message["Subject"] == "Registrierung: Name bereits vorhanden"
        assert recipients == ["user@example.test"]
        row = (
            db_session.query(SentEmail)
            .filter(SentEmail.template_key == "registration-entry-exists")
            .one()
        )
        assert "Für den Namen Max Muster gibt es bereits einen Eintrag." in row.body
        assert "(disposition@example.com)" in row.body

    def test_taken_name_mail_escapes_the_submitted_name(
        self, db_session, monkeypatch: pytest.MonkeyPatch
    ):
        _make_smtp_settings(monkeypatch)
        with patch("app.core.mailer._send_message"):
            mailer.send_registration_entry_exists_email(
                "user@example.test", givenname="<b>Max</b>", surname="Muster"
            )

        row = (
            db_session.query(SentEmail)
            .filter(SentEmail.template_key == "registration-entry-exists")
            .one()
        )
        assert "<b>Max</b>" not in row.body
        assert "&lt;b&gt;Max&lt;/b&gt;" in row.body


class TestSendUserMessageEmail:
    def test_sends_and_logs_message_body(
        self, db_session, monkeypatch: pytest.MonkeyPatch
    ):
        _make_smtp_settings(monkeypatch)
        with patch("app.core.mailer._send_message") as mock_send:
            mailer.send_user_message_email(
                ["a@example.test", "b@example.test"], "Muster, Max", "Hallo zusammen!"
            )

        recipients = mock_send.call_args.args[1]
        assert recipients == ["a@example.test", "b@example.test"]
        row = (
            db_session.query(SentEmail)
            .filter(SentEmail.template_key == "user-message")
            .one()
        )
        assert "Muster, Max hat folgende Nachricht geschickt" in row.body
        assert "Hallo zusammen!" in row.body

    def test_sends_via_bcc_so_recipients_never_see_each_other(
        self, db_session, monkeypatch: pytest.MonkeyPatch
    ):
        """Data protection: a MessageToCast blast
        can go out to dozens of musicians/singers who don't know each
        other -- none of their addresses may appear in a header any of
        them can see, even though every one of them still gets delivered
        the message via the SMTP envelope (`_send_message`'s `recipients`
        argument, asserted above/unaffected by this)."""
        _make_smtp_settings(monkeypatch)
        with patch("app.core.mailer._send_message") as mock_send:
            mailer.send_user_message_email(
                ["a@example.test", "b@example.test"], "Muster, Max", "Hallo zusammen!"
            )

        msg = mock_send.call_args.args[0]
        assert "a@example.test" not in msg["To"]
        assert "b@example.test" not in msg["To"]

        row = (
            db_session.query(SentEmail)
            .filter(SentEmail.template_key == "user-message")
            .one()
        )
        assert row.to is None
        assert row.bcc == "a@example.test, b@example.test"

    def test_message_html_is_escaped(self, db_session, monkeypatch: pytest.MonkeyPatch):
        _make_smtp_settings(monkeypatch)
        with patch("app.core.mailer._send_message"):
            mailer.send_user_message_email(
                ["a@example.test"], "Angreifer", "<script>alert(1)</script>"
            )

        row = (
            db_session.query(SentEmail)
            .filter(SentEmail.template_key == "user-message")
            .one()
        )
        assert "<script>" not in row.body
        assert "&lt;script&gt;" in row.body


class TestStoredBodiesOmitOneTimeLinks:
    """A verification or password-reset URL is a credential until it expires:
    the mail carries it, the stored copy must not."""

    def _sent_html(self, mock_send: MagicMock) -> str:
        message = mock_send.call_args.args[0]
        return message.get_payload()[0].get_payload(decode=True).decode()

    def test_stored_password_reset_mail_has_no_link(
        self, db_session, monkeypatch: pytest.MonkeyPatch
    ):
        _make_smtp_settings(monkeypatch)
        link = (
            "https://app.example/reset-password?token=SECRET-TOKEN&email=a@example.test"
        )

        with patch("app.core.mailer._send_message") as mock_send:
            mailer.send_password_reset_email("a@example.test", link)

        stored = db_session.query(SentEmail).one()
        assert "SECRET-TOKEN" not in stored.body
        assert "[Link entfernt]" in stored.body
        assert stored.template_key == "password-reset"
        assert "SECRET-TOKEN" in self._sent_html(mock_send)

    def test_stored_verification_mail_has_no_link(
        self, db_session, monkeypatch: pytest.MonkeyPatch
    ):
        _make_smtp_settings(monkeypatch)
        link = "https://app.example/verify-email?token=ANOTHER-SECRET"

        with patch("app.core.mailer._send_message") as mock_send:
            mailer.send_verification_email("a@example.test", link)

        stored = db_session.query(SentEmail).one()
        assert "ANOTHER-SECRET" not in stored.body
        assert "Bestätigungslink" in stored.body
        assert "ANOTHER-SECRET" in self._sent_html(mock_send)

    def test_other_mails_are_stored_unchanged(
        self, db_session, monkeypatch: pytest.MonkeyPatch
    ):
        _make_smtp_settings(monkeypatch)

        with patch("app.core.mailer._send_message"):
            mailer.send_user_message_email(["a@example.test"], "Sender", "Hallo Welt")

        stored = db_session.query(SentEmail).one()
        assert "Hallo Welt" in stored.body
        assert "[Link entfernt]" not in stored.body

    def test_only_link_bearing_templates_get_the_placeholder(self):
        template = Template('<a href="{{ url }}">Link</a>')
        context: dict[str, object] = {"url": "https://x.test/?t=SECRET"}
        html = template.render(**context)

        link_bearing = mailer._storable_body(template, html, "password-reset", context)
        other = mailer._storable_body(template, html, "some-other-mail", context)

        assert "SECRET" not in link_bearing
        assert "[Link entfernt]" in link_bearing
        assert other == html


def test_job_failure_alert_names_stage_and_job_and_escapes_the_output(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    _make_smtp_settings(monkeypatch)
    fixed_local = datetime(2026, 11, 30, 0, 5)  # noqa: DTZ001 -- naive Vienna wall-clock
    monkeypatch.setattr(mailer, "local_now", lambda: fixed_local)

    with patch("app.core.mailer._send_message") as mock_send:
        mailer.send_job_failure_alert(
            ["ops@example.test"],
            stage="production",
            job="augustiner-stats-filter.service",
            details="<b>killed</b> by the OOM killer",
        )

    assert mock_send.call_args.args[1] == ["ops@example.test"]
    row = (
        db_session.query(SentEmail)
        .filter(SentEmail.template_key == "job-failure")
        .one()
    )
    assert row.subject == (
        "[OSA production] Job fehlgeschlagen: augustiner-stats-filter.service "
        "(2026-11-30 00:05)"
    )
    assert "30. 11. 2026, 00:05" in row.body
    assert "&lt;b&gt;killed&lt;/b&gt; by the OOM killer" in row.body


def test_job_failure_alert_is_sent_despite_the_kill_switch(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """The switch guards against mass mailings; an alarm is rare and is
    needed most when something has gone wrong. It is still logged."""
    _make_smtp_settings(monkeypatch)
    monkeypatch.setenv("MAIL_KILL_SWITCH_THRESHOLD", "1")
    db_session.add(
        sent_email(to="preexisting@example.test", created_at=datetime.now(UTC))
    )
    db_session.commit()

    with patch("app.core.mailer._send_message") as mock_send:
        mailer.send_job_failure_alert(
            ["ops@example.test"], stage="qa", job="backup_koofr", details="x"
        )

    mock_send.assert_called_once()
    assert (
        db_session.query(SentEmail)
        .filter(SentEmail.template_key == "job-failure")
        .count()
        == 1
    )


def test_every_mail_has_its_own_message_id_and_a_local_date(
    monkeypatch: pytest.MonkeyPatch,
):
    _make_smtp_settings(monkeypatch)
    monkeypatch.setenv("SMTP_FROM_EMAIL", "no-reply@example.test")

    with patch("app.core.mailer._send_message") as mock_send:
        mailer.send_verification_email("a@example.test", "https://x.test/verify")
        mailer.send_verification_email("a@example.test", "https://x.test/verify")

    first, second = (call.args[0] for call in mock_send.call_args_list)
    assert first["Message-ID"] != second["Message-ID"]
    for msg in (first, second):
        assert msg["Message-ID"].startswith("<")
        assert msg["Message-ID"].endswith("@example.test>")
        sent_at = parsedate_to_datetime(msg["Date"])
        assert abs(datetime.now(UTC) - sent_at) < timedelta(minutes=1)
        vienna = sent_at.astimezone(ZoneInfo("Europe/Vienna"))
        assert sent_at.utcoffset() == vienna.utcoffset()
