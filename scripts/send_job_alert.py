#!/usr/bin/env python3
"""Mail an alarm about a failed job; its output comes on standard input.

Usage (the job-alarm@ unit of osa-deploy runs it in the worker container):
    journalctl --user -u UNIT -n 40 | python scripts/send_job_alert.py --job UNIT

Exits 1 when the mail could not be sent, so the alarm unit itself shows up
as failed in the journal.
"""

import argparse
import smtplib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services.alert_service import InvalidJobNameError, send_job_failure_alert


def main() -> None:
    parser = argparse.ArgumentParser(description="Mail an alarm about a failed job.")
    parser.add_argument("--job", required=True, help="the failed unit or job")
    args = parser.parse_args()
    try:
        send_job_failure_alert(args.job, sys.stdin.read())
    except InvalidJobNameError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(2)
    # RuntimeError: SMTP unconfigured or the server offers no STARTTLS.
    except (smtplib.SMTPException, OSError, RuntimeError) as exc:
        print(f"ERROR: the alarm mail could not be sent: {exc}", file=sys.stderr)
        sys.exit(1)
    print(f"Alarm about {args.job} sent.")


if __name__ == "__main__":
    main()
