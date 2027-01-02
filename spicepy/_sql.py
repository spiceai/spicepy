"""SQL escape helpers for safe identifier/literal emission."""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
import math
import re
from typing import Any

_TABLE_PART = r'"(?:[^"]|"")+"|[^".]+'
_TABLE_NAME = re.compile(rf"(?:{_TABLE_PART})(?:\.(?:{_TABLE_PART})){{0,2}}")


def quote_ident(name: str) -> str:
    """Quote a SQL identifier (column, table, schema) using ANSI double quotes.

    Embedded double quotes are doubled per the SQL standard.
    """
    return '"' + name.replace('"', '""') + '"'


def quote_qualified(*parts: str) -> str:
    """Quote a multi-part identifier, e.g. ("schema", "table") -> '"schema"."table"'."""
    return ".".join(quote_ident(p) for p in parts if p)


def quote_table(name: str) -> str:
    """Quote a table name, qualifying it as the runtime reads a dataset name.

    Up to three dot-separated parts name the catalog, schema and table:
    ``eth.recent_blocks`` -> ``"eth"."recent_blocks"``. A part written in double
    quotes may itself hold a dot. Any other name is one identifier.
    """
    if not _TABLE_NAME.fullmatch(name):
        return quote_ident(name)
    return ".".join(
        quote_ident(part[1:-1].replace('""', '"') if part.startswith('"') else part)
        for part in re.findall(_TABLE_PART, name)
    )


def _quote_number(value: int | float | Decimal) -> str:
    """Render a number, spelling NaN and infinity as DOUBLE casts."""
    if isinstance(value, float) and not math.isfinite(value):
        if math.isnan(value):
            return "CAST('NaN' AS DOUBLE)"
        return "CAST('inf' AS DOUBLE)" if value > 0 else "CAST('-inf' AS DOUBLE)"
    if isinstance(value, Decimal):
        return _quote_decimal(value)
    if isinstance(value, int) and not _MIN_INT64 <= value <= _MAX_UINT64:
        return _quote_wide_int(value)
    return str(value)


_MIN_INT64 = -(2**63)
_MAX_UINT64 = 2**64 - 1


# The widest DECIMAL the runtime holds (Arrow decimal256).
_MAX_DECIMAL_PRECISION = 76
_MAX_DECIMAL_BITS = (10**_MAX_DECIMAL_PRECISION).bit_length()


def decimal_precision_scale(value: Decimal) -> tuple[int, int]:
    """Return the narrowest (precision, scale) that holds a finite ``value``.

    Decimal("123.45") -> (5, 2); Decimal("1E+3") -> (4, 0); Decimal("0.001")
    -> (3, 3). A positive exponent folds into the precision, since a SQL or
    Arrow DECIMAL has no negative scale here. A zero's positive exponent adds
    no digits: Decimal("0E+80"), which ``Decimal(0) * Decimal("1E+80")``
    yields, is still one digit, so it gives (1, 0).
    """
    _, digits, exponent = value.as_tuple()
    assert isinstance(exponent, int)  # only NaN and Infinity have a str exponent
    scale = max(-exponent, 0)
    integer_zeros = 0 if value.is_zero() else max(exponent, 0)
    precision = max(len(digits) + integer_zeros, scale, 1)
    return precision, scale


def _quote_decimal(value: Decimal) -> str:
    """Render a Decimal as a DECIMAL cast that keeps every digit.

    A bare ``12345678901234567.89`` parses as a DOUBLE and rounds to
    ``12345678901234568``, so the value is cast from its exact string at the
    narrowest precision and scale that hold it.
    """
    if not value.is_finite():
        raise ValueError(
            f"Cannot render Decimal({str(value)!r}) as a SQL literal: a SQL "
            "DECIMAL has no NaN or infinity; pass a float for those."
        )
    precision, scale = decimal_precision_scale(value)
    if precision > _MAX_DECIMAL_PRECISION:
        raise ValueError(
            f"Cannot render Decimal({str(value)!r}) as a SQL literal: it has "
            f"{precision} digits and a SQL DECIMAL holds at most "
            f"{_MAX_DECIMAL_PRECISION}."
        )
    return f"CAST('{value:f}' AS DECIMAL({precision}, {scale}))"


def _quote_wide_int(value: int) -> str:
    """Render an integer no 64-bit type holds as a DECIMAL cast of its digits.

    A bare ``18446744073709551617`` parses as a DOUBLE and rounds to
    ``18446744073709551616``.
    """
    # https://docs.python.org/3/library/stdtypes.html#int-max-str-digits
    too_wide = value.bit_length() > _MAX_DECIMAL_BITS
    digits = "" if too_wide else str(abs(value))
    if too_wide or len(digits) > _MAX_DECIMAL_PRECISION:
        raise ValueError(
            "Cannot render an integer of more than "
            f"{_MAX_DECIMAL_PRECISION} digits as a SQL literal: a SQL DECIMAL "
            f"holds at most {_MAX_DECIMAL_PRECISION}."
        )
    sign = "-" if value < 0 else ""
    return f"CAST('{sign}{digits}' AS DECIMAL({len(digits)}, 0))"


def quote_literal(value: Any) -> str:
    """Render a Python value as a SQL literal.

    Supports None, bool, int, float, Decimal, str, bytes, date, datetime, time,
    list (rendered as ``MAKE_ARRAY(...)``), and dict (rendered as
    ``NAMED_STRUCT(...)``); lists and dicts render their items recursively.
    A NaN or infinite float renders as a DOUBLE cast of its name, since SQL
    has no bare literal for it. A Decimal renders as a DECIMAL cast of its
    exact digits, since a bare decimal literal parses as a lossy DOUBLE, and
    so does an int outside the 64-bit range (below -2**63 or above 2**64 - 1).
    Raises TypeError for unsupported types — use parameterized queries instead.
    Raises ValueError for a NaN or infinite Decimal, or a Decimal or int with
    more than 76 digits, which a SQL DECIMAL cannot hold.
    """
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float, Decimal)):
        return _quote_number(value)
    if isinstance(value, str):
        escaped = value.replace("'", "''")
        return "'" + escaped + "'"
    if isinstance(value, bytes):
        return "X'" + value.hex() + "'"
    if isinstance(value, datetime):
        return "CAST('" + value.isoformat(sep=" ") + "' AS TIMESTAMP)"
    if isinstance(value, date):
        return "CAST('" + value.isoformat() + "' AS DATE)"
    if isinstance(value, time):
        return "CAST('" + value.isoformat() + "' AS TIME)"
    if isinstance(value, list):
        return "MAKE_ARRAY(" + ", ".join(quote_literal(v) for v in value) + ")"
    if isinstance(value, dict):
        parts: list[str] = []
        for key, item in value.items():
            parts.append(quote_literal(str(key)))
            parts.append(quote_literal(item))
        return "NAMED_STRUCT(" + ", ".join(parts) + ")"
    raise TypeError(
        f"Cannot render {type(value).__name__} as a SQL literal; "
        "use a parameterized query."
    )
