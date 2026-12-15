"""Verify verified email sender DNS records (MX, SPF, DMARC, DKIM) and SMTP STARTTLS."""

from __future__ import annotations

import argparse
import json

from app.adapters.email_readiness import check_email_deliverability_readiness
from app.config import get_settings


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify production email sender readiness.")
    parser.add_argument("--sender", default=None)
    parser.add_argument("--dkim-selector", default=None)
    parser.add_argument("--check-starttls", action="store_true")
    args = parser.parse_args()

    settings = get_settings()
    sender = args.sender or str(settings.email_from)
    report = check_email_deliverability_readiness(
        sender_email=sender,
        dkim_selector=args.dkim_selector,
        smtp_host=settings.smtp_host,
        smtp_port=settings.smtp_port,
        check_smtp_starttls=args.check_starttls,
    )
    print(
        json.dumps(
            {
                "sender_email": report.sender_email,
                "domain": report.domain,
                "non_placeholder_domain": report.non_placeholder_domain,
                "mx_records": report.mx_records,
                "spf_present": report.spf_present,
                "dmarc_present": report.dmarc_present,
                "dkim_checked": report.dkim_checked,
                "dkim_present": report.dkim_present,
                "smtp_starttls_ok": report.smtp_starttls_ok,
                "warnings": report.warnings,
                "ready_for_production": report.ready_for_production,
            },
            indent=2,
        )
    )
    return 0 if report.ready_for_production else 1


if __name__ == "__main__":
    raise SystemExit(main())
