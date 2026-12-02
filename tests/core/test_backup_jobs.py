import logging
import smtplib
from unittest.mock import Mock

import pytest

from app.services import backup_jobs
from app.services.backup_service import BackupError


@pytest.fixture(autouse=True)
def mock_record_job_run(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """job_backup_koofr() self-reports via record_job_run() -- mocked at
    backup_jobs' own import site (same pattern as run_backup/
    cleanup_old_backups below), never touching a real DB session in this
    otherwise pure unit-test file."""
    mock = Mock()
    monkeypatch.setattr(backup_jobs, "record_job_run", mock)
    return mock


@pytest.fixture(autouse=True)
def mock_alert(monkeypatch: pytest.MonkeyPatch) -> Mock:
    mock = Mock()
    monkeypatch.setattr(backup_jobs, "send_job_failure_alert", mock)
    return mock


class TestJobBackupKoofr:
    def test_success_runs_backup_then_cleanup(
        self, monkeypatch: pytest.MonkeyPatch, mock_record_job_run: Mock
    ):
        calls: list[str] = []

        def fake_run_backup() -> str:
            calls.append("backup")
            return "archive.dump"

        def fake_cleanup() -> list[str]:
            calls.append("cleanup")
            return []

        monkeypatch.setattr(backup_jobs, "run_backup", fake_run_backup)
        monkeypatch.setattr(backup_jobs, "cleanup_old_backups", fake_cleanup)

        backup_jobs.job_backup_koofr()

        assert calls == ["backup", "cleanup"]
        mock_record_job_run.assert_called_once()
        _job_id, _started_at = mock_record_job_run.call_args.args
        assert _job_id == "backup_koofr"
        assert mock_record_job_run.call_args.kwargs == {
            "status": "success",
            "output": None,
        }

    def test_success_logs_when_cleanup_actually_deleted_something(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        mock_record_job_run: Mock,
    ):
        monkeypatch.setattr(backup_jobs, "run_backup", lambda: "archive.dump")
        monkeypatch.setattr(
            backup_jobs, "cleanup_old_backups", lambda: ["old-1.dump", "old-2.dump"]
        )

        with caplog.at_level(logging.INFO):
            backup_jobs.job_backup_koofr()

        assert "Cleaned up 2 expired" in caplog.text
        assert mock_record_job_run.call_args.kwargs == {
            "status": "success",
            "output": "Cleaned up 2 expired backup(s).",
        }

    def test_backup_failure_skips_cleanup_and_logs(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        mock_record_job_run: Mock,
    ):
        def failing_backup() -> str:
            msg = "upload failed"
            raise BackupError(msg)

        def unexpected_cleanup() -> list[str]:
            msg = "cleanup must not run when backup itself failed"
            raise AssertionError(msg)

        monkeypatch.setattr(backup_jobs, "run_backup", failing_backup)
        monkeypatch.setattr(backup_jobs, "cleanup_old_backups", unexpected_cleanup)

        with caplog.at_level(logging.ERROR):
            backup_jobs.job_backup_koofr()

        assert "backup failed" in caplog.text.lower()
        assert mock_record_job_run.call_args.kwargs == {
            "status": "failure",
            "output": "upload failed",
        }

    def test_backup_failure_mails_an_alarm(
        self, monkeypatch: pytest.MonkeyPatch, mock_alert: Mock
    ):
        def failing_backup() -> str:
            msg = "upload failed"
            raise BackupError(msg)

        monkeypatch.setattr(backup_jobs, "run_backup", failing_backup)

        backup_jobs.job_backup_koofr()

        mock_alert.assert_called_once_with("backup_koofr", "upload failed")

    @pytest.mark.parametrize(
        "error",
        [smtplib.SMTPServerDisconnected("gone"), OSError("down"), RuntimeError("x")],
        ids=["smtp", "network", "unconfigured"],
    )
    def test_an_alarm_that_cannot_be_sent_is_logged_not_raised(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        mock_alert: Mock,
        mock_record_job_run: Mock,
        error: Exception,
    ):
        def failing_backup() -> str:
            msg = "upload failed"
            raise BackupError(msg)

        monkeypatch.setattr(backup_jobs, "run_backup", failing_backup)
        mock_alert.side_effect = error

        with caplog.at_level(logging.ERROR):
            backup_jobs.job_backup_koofr()

        assert "alarm about the failed backup could not be sent" in caplog.text
        assert mock_record_job_run.call_args.kwargs["status"] == "failure"

    def test_cleanup_failure_still_counts_backup_as_successful(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        mock_record_job_run: Mock,
    ):
        monkeypatch.setattr(backup_jobs, "run_backup", lambda: "archive.dump")

        def failing_cleanup() -> list[str]:
            msg = "delete failed"
            raise BackupError(msg)

        monkeypatch.setattr(backup_jobs, "cleanup_old_backups", failing_cleanup)

        with caplog.at_level(logging.ERROR):
            backup_jobs.job_backup_koofr()

        assert "cleanup failed" in caplog.text.lower()
        assert "archive.dump" in caplog.text
        # Overall success, not failure -- the backup itself (this job's
        # actual safety-net purpose) succeeded, only retention housekeeping
        # failed afterward. output records the caveat.
        recorded = mock_record_job_run.call_args.kwargs
        assert recorded["status"] == "success"
        assert "archive.dump" in recorded["output"]
        assert "delete failed" in recorded["output"]


class TestJobManualBackupKoofr:
    def test_runs_a_manual_backup_without_the_retention_cleanup(
        self, monkeypatch: pytest.MonkeyPatch, mock_record_job_run: Mock
    ):
        run_backup_calls: list[dict[str, object]] = []

        def fake_run_backup(**kwargs: object) -> str:
            run_backup_calls.append(kwargs)
            return "production-2026-08-13_12-00-00-manual.dump"

        def unexpected_cleanup() -> list[str]:
            msg = "a manual backup must not clean up older backups"
            raise AssertionError(msg)

        monkeypatch.setattr(backup_jobs, "run_backup", fake_run_backup)
        monkeypatch.setattr(backup_jobs, "cleanup_old_backups", unexpected_cleanup)

        backup_jobs.job_manual_backup_koofr()

        assert run_backup_calls == [{"manual": True}]
        mock_record_job_run.assert_called_once()
        assert mock_record_job_run.call_args.args[0] == "backup_koofr"
        assert mock_record_job_run.call_args.kwargs == {
            "status": "success",
            "output": (
                "Manual backup production-2026-08-13_12-00-00-manual.dump created."
            ),
        }

    def test_records_the_failure_with_the_backup_error_message(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        mock_record_job_run: Mock,
    ):
        def failing_backup(**_kwargs: object) -> str:
            msg = "Koofr upload failed"
            raise BackupError(msg)

        monkeypatch.setattr(backup_jobs, "run_backup", failing_backup)

        with caplog.at_level(logging.ERROR):
            backup_jobs.job_manual_backup_koofr()

        assert "manual koofr backup failed" in caplog.text.lower()
        assert mock_record_job_run.call_args.args[0] == "backup_koofr"
        assert mock_record_job_run.call_args.kwargs == {
            "status": "failure",
            "output": "Koofr upload failed",
        }


class TestAlarmScope:
    def test_a_successful_backup_with_a_failed_cleanup_mails_nothing(
        self, monkeypatch: pytest.MonkeyPatch, mock_alert: Mock
    ):
        def failing_cleanup() -> list[str]:
            msg = "delete failed"
            raise BackupError(msg)

        monkeypatch.setattr(backup_jobs, "run_backup", lambda: "archive.dump")
        monkeypatch.setattr(backup_jobs, "cleanup_old_backups", failing_cleanup)

        backup_jobs.job_backup_koofr()

        mock_alert.assert_not_called()

    def test_a_failed_manual_backup_mails_nothing(
        self, monkeypatch: pytest.MonkeyPatch, mock_alert: Mock
    ):
        """Whoever starts it sees the outcome on the scheduler page."""

        def failing_backup(**_kwargs: object) -> str:
            msg = "upload failed"
            raise BackupError(msg)

        monkeypatch.setattr(backup_jobs, "run_backup", failing_backup)

        backup_jobs.job_manual_backup_koofr()

        mock_alert.assert_not_called()
