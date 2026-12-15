"""Unit tests for spreadsheet formula-injection sanitization in CSV exports."""

from __future__ import annotations

import pytest

from app.services.reporting import sanitize_csv_cell

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ""),
        ("", ""),
        ("Example Studio", "Example Studio"),
        ("=CMD|'/C calc'!A0", "'=CMD|'/C calc'!A0"),
        ("+SUM(1,2)", "'+SUM(1,2)"),
        ("-100+20", "'-100+20"),
        ("@SUM(A1:A2)", "'@SUM(A1:A2)"),
        ("\t=1+1", "'\t=1+1"),
        ('  =HYPERLINK("http://evil")', '\'  =HYPERLINK("http://evil")'),
        ("Line1\r\n=Line2", "Line1 =Line2"),
        ("=Line1\nLine2", "'=Line1 Line2"),
    ],
)
def test_t22_sanitize_csv_cell_escapes_formula_prefixes(raw: str | None, expected: str) -> None:
    assert sanitize_csv_cell(raw) == expected
