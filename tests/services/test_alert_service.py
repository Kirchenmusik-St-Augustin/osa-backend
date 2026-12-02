from unittest.mock import Mock

import pytest

from app.services import alert_service
from app.services.alert_service import (
    MAX_DETAIL_CHARACTERS,
    InvalidJobNameError,
    send_job_failure_alert,
)


@pytest.fixture
def mail(monkeypatch: pytest.MonkeyPatch) -> Mock:
    mock = Mock()
    monkeypatch.setattr(alert_service.mailer, "send_job_failure_alert", mock)
    return mock


def test_the_alarm_goes_to_every_alert_address_with_the_stage(
    monkeypatch: pytest.MonkeyPatch, mail: Mock
):
    monkeypatch.setenv("ALERT_EMAIL", "a@example.test,b@example.test")

    send_job_failure_alert("job-alarm@x.service", "  line one\nline two\n")

    mail.assert_called_once_with(
        ["a@example.test", "b@example.test"],
        stage="test",
        job="job-alarm@x.service",
        details="line one\nline two",
    )


def test_only_the_end_of_a_long_output_is_mailed(mail: Mock):
    send_job_failure_alert("backup_koofr", "a" * 10 + "b" * MAX_DETAIL_CHARACTERS)

    details = mail.call_args.kwargs["details"]
    assert details == "…\n" + "b" * MAX_DETAIL_CHARACTERS


def test_an_empty_output_says_so(mail: Mock):
    send_job_failure_alert("backup_koofr", " \n")

    assert mail.call_args.kwargs["details"] == "(keine Ausgabe)"


@pytest.mark.parametrize(
    "job",
    ["", "x\nBcc: evil@example.test", "a b", "x" * 129],
    ids=["empty", "header-injection", "space", "too-long"],
)
def test_a_job_name_that_could_break_the_subject_is_refused(job: str, mail: Mock):
    with pytest.raises(InvalidJobNameError):
        send_job_failure_alert(job, "details")

    mail.assert_not_called()
