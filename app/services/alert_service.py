"""Operating alarms: a mail to ALERT_EMAIL when a scheduled job fails.

Two kinds of callers: the nightly backup in the worker, and the hosts'
job-alarm@ unit (osa-deploy), which hands the journal of a failed systemd job
to scripts/send_job_alert.py inside the worker container. Both go through
the regular mailer, so every alarm shows up in the mail log as well.
"""

import re

from app.core import mailer
from app.core.config import get_settings, require_setting

# The job name ends up in the subject line: only the characters of systemd
# unit names and job ids, so nothing can start a second header line.
_JOB_NAME = re.compile(r"[A-Za-z0-9@._:-]{1,128}")
# The tail of a journal is what explains a failure; a mail of a few
# kilobytes stays readable on a phone.
MAX_DETAIL_CHARACTERS = 8000


class InvalidJobNameError(ValueError):
    """The job name is not one a systemd unit or a scheduled job could have."""


def _tail(details: str) -> str:
    text = details.strip()
    if len(text) <= MAX_DETAIL_CHARACTERS:
        return text
    return "…\n" + text[-MAX_DETAIL_CHARACTERS:]


def send_job_failure_alert(job: str, details: str) -> None:
    """Mails the stage, the job and the end of its output to ALERT_EMAIL."""
    if not _JOB_NAME.fullmatch(job):
        msg = f"Not a job name: {job!r}"
        raise InvalidJobNameError(msg)
    settings = get_settings()
    mailer.send_job_failure_alert(
        settings.alert_email_list,
        stage=require_setting(settings.app_environment, "APP_ENVIRONMENT"),
        job=job,
        details=_tail(details) or "(keine Ausgabe)",
    )
