import io
import smtplib
import sys
from unittest.mock import Mock

import pytest

from app.services.alert_service import InvalidJobNameError
from scripts import send_job_alert


def _run(monkeypatch: pytest.MonkeyPatch, sender: Mock, stdin: str = "journal") -> int:
    monkeypatch.setattr(send_job_alert, "send_job_failure_alert", sender)
    monkeypatch.setattr(sys, "argv", ["send_job_alert.py", "--job", "unit.service"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    try:
        send_job_alert.main()
    except SystemExit as exit_:
        return int(exit_.code or 0)
    return 0


def test_the_output_on_standard_input_is_mailed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    sender = Mock()

    assert _run(monkeypatch, sender, "line one\nline two\n") == 0

    sender.assert_called_once_with("unit.service", "line one\nline two\n")
    assert "Alarm about unit.service sent." in capsys.readouterr().out


@pytest.mark.parametrize(
    "error",
    [
        smtplib.SMTPAuthenticationError(535, b"bad"),
        ConnectionRefusedError("refused"),
        RuntimeError("SMTP_HOST is not set."),
    ],
    ids=["smtp", "network", "unconfigured"],
)
def test_a_mail_that_cannot_be_sent_fails_the_alarm_unit(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
):
    assert _run(monkeypatch, Mock(side_effect=error)) == 1
    assert "the alarm mail could not be sent" in capsys.readouterr().err


def test_a_bad_job_name_is_reported(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    sender = Mock(side_effect=InvalidJobNameError("Not a job name: 'a b'"))

    assert _run(monkeypatch, sender) == 2
    assert "Not a job name" in capsys.readouterr().err
