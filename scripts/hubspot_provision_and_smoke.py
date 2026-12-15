"""Provision custom HubSpot contact properties and run portal smoke verification."""

from __future__ import annotations

import argparse
import json
import sys

from app.adapters.hubspot_ops import run_hubspot_portal_smoke_check
from app.config import get_settings


def main() -> int:
    parser = argparse.ArgumentParser(description="Provision HubSpot properties and run smoke test.")
    parser.add_argument("--test-email", default="leadpilot-smoke-test@example.com")
    parser.add_argument("--keep-contact", action="store_true")
    args = parser.parse_args()

    settings = get_settings()
    token = settings.hubspot_token.get_secret_value() if settings.hubspot_token else ""
    if not token:
        print(
            "ERROR: HUBSPOT_TOKEN is required to run portal provisioning and smoke check.",
            file=sys.stderr,
        )
        return 2

    res = run_hubspot_portal_smoke_check(
        token=token,
        test_email=args.test_email,
        provision_properties=True,
        archive_after=not args.keep_contact,
    )
    print(
        json.dumps(
            {
                "properties_created": res.properties_created,
                "properties_existing": res.properties_existing,
                "hubspot_contact_id": res.hubspot_contact_id,
                "upsert_outcome": res.upsert_outcome,
                "lookup_verified": res.lookup_verified,
                "archived_cleanup": res.archived_cleanup,
            },
            indent=2,
        )
    )
    return 0 if res.lookup_verified else 1


if __name__ == "__main__":
    raise SystemExit(main())
