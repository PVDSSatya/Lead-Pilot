"""Email sender domain readiness checks: SPF, DMARC, MX, DKIM, and SMTP STARTTLS."""

from __future__ import annotations

import smtplib
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import dns.exception
import dns.resolver

_PLACEHOLDER_DOMAINS = frozenset({"example.com", "example.org", "example.net"})


@dataclass(frozen=True, slots=True)
class EmailReadinessReport:
    sender_email: str
    domain: str
    non_placeholder_domain: bool
    mx_records: list[str]
    spf_present: bool
    spf_record: str | None
    dmarc_present: bool
    dmarc_record: str | None
    dkim_checked: bool
    dkim_present: bool | None
    smtp_starttls_ok: bool | None
    warnings: list[str]
    ready_for_production: bool


def _query_txt_records(
    name: str, *, txt_lookup: Callable[[str, str], list[str]] | None = None
) -> list[str]:
    if txt_lookup is not None:
        return txt_lookup(name, "TXT")
    answers = dns.resolver.resolve(name, "TXT", lifetime=5.0)
    return ["".join(part.decode("utf-8", errors="ignore") for part in r.strings) for r in answers]


def _query_mx_records(
    domain: str, *, txt_lookup: Callable[[str, str], list[str]] | None = None
) -> list[str]:
    if txt_lookup is not None:
        return txt_lookup(domain, "MX")
    answers = dns.resolver.resolve(domain, "MX", lifetime=5.0)
    return [str(r.exchange).rstrip(".") for r in answers]


def check_email_deliverability_readiness(
    *,
    sender_email: str,
    dkim_selector: str | None = None,
    smtp_host: str | None = None,
    smtp_port: int = 587,
    check_smtp_starttls: bool = False,
    txt_lookup: Callable[[str, str], list[str]] | None = None,
    smtp_factory: Callable[..., Any] | None = None,
) -> EmailReadinessReport:
    """Verify domain DNS authentication records (SPF/DMARC/MX/DKIM) and optional STARTTLS."""
    domain = sender_email.strip().rsplit("@", maxsplit=1)[-1].lower()
    non_placeholder = domain not in _PLACEHOLDER_DOMAINS
    warnings: list[str] = []

    if not non_placeholder:
        warnings.append(f"Sender domain '{domain}' is an example/placeholder domain.")

    mx_records: list[str] = []
    try:
        mx_records = _query_mx_records(domain, txt_lookup=txt_lookup)
    except (dns.exception.DNSException, OSError):
        warnings.append(f"No MX records resolved for '{domain}'.")

    spf_record: str | None = None
    try:
        txts = _query_txt_records(domain, txt_lookup=txt_lookup)
        spf_record = next((t for t in txts if "v=spf1" in t.lower()), None)
    except (dns.exception.DNSException, OSError):
        spf_record = None
    if spf_record is None:
        warnings.append(f"Missing SPF record (v=spf1) on '{domain}'.")

    dmarc_record: str | None = None
    try:
        dmarc_txts = _query_txt_records(f"_dmarc.{domain}", txt_lookup=txt_lookup)
        dmarc_record = next((t for t in dmarc_txts if "v=dmarc1" in t.lower()), None)
    except (dns.exception.DNSException, OSError):
        dmarc_record = None
    if dmarc_record is None:
        warnings.append(f"Missing DMARC record (v=DMARC1) on '_dmarc.{domain}'.")

    dkim_checked = bool(dkim_selector and dkim_selector.strip())
    dkim_present: bool | None = None
    if dkim_checked and dkim_selector:
        sel_name = f"{dkim_selector.strip()}._domainkey.{domain}"
        try:
            dkim_txts = _query_txt_records(sel_name, txt_lookup=txt_lookup)
            dkim_present = any("v=dkim1" in t.lower() or "k=rsa" in t.lower() for t in dkim_txts)
        except (dns.exception.DNSException, OSError):
            dkim_present = False
        if not dkim_present:
            warnings.append(f"Missing DKIM TXT record at '{sel_name}'.")

    smtp_ok: bool | None = None
    if check_smtp_starttls and smtp_host:
        try:
            client = smtp_factory(timeout=8.0) if smtp_factory else smtplib.SMTP(timeout=8.0)
            client.connect(smtp_host, smtp_port)
            client.ehlo()
            client.starttls(context=ssl.create_default_context())
            client.ehlo()
            client.quit()
            smtp_ok = True
        except (OSError, TimeoutError, smtplib.SMTPException, ssl.SSLError):
            smtp_ok = False
            warnings.append(f"SMTP STARTTLS handshake failed for {smtp_host}:{smtp_port}.")

    ready = (
        non_placeholder
        and bool(mx_records)
        and spf_record is not None
        and dmarc_record is not None
        and (not dkim_checked or bool(dkim_present))
        and (not check_smtp_starttls or bool(smtp_ok))
    )

    return EmailReadinessReport(
        sender_email=sender_email,
        domain=domain,
        non_placeholder_domain=non_placeholder,
        mx_records=mx_records,
        spf_present=spf_record is not None,
        spf_record=spf_record,
        dmarc_present=dmarc_record is not None,
        dmarc_record=dmarc_record,
        dkim_checked=dkim_checked,
        dkim_present=dkim_present,
        smtp_starttls_ok=smtp_ok,
        warnings=warnings,
        ready_for_production=ready,
    )
