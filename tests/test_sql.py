"""Tests for SQL identifier and literal escape helpers."""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal

import pytest

from spicepy._sql import quote_ident, quote_literal, quote_qualified


class TestQuoteIdent:
    def test_simple(self) -> None:
        assert quote_ident("col") == '"col"'

    def test_with_double_quote(self) -> None:
        assert quote_ident('co"l') == '"co""l"'

    def test_empty(self) -> None:
        assert quote_ident("") == '""'

    def test_unicode(self) -> None:
        assert quote_ident("纽约") == '"纽约"'


class TestQuoteQualified:
    def test_schema_table(self) -> None:
        assert quote_qualified("public", "trips") == '"public"."trips"'

    def test_drops_empty(self) -> None:
        assert quote_qualified("", "trips") == '"trips"'


class TestQuoteLiteral:
    def test_none(self) -> None:
        assert quote_literal(None) == "NULL"

    def test_bool(self) -> None:
        assert quote_literal(True) == "TRUE"
        assert quote_literal(False) == "FALSE"

    def test_int(self) -> None:
        assert quote_literal(42) == "42"
        assert quote_literal(-1) == "-1"

    def test_float(self) -> None:
        assert quote_literal(3.14) == "3.14"

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (float("nan"), "CAST('NaN' AS DOUBLE)"),
            (float("inf"), "CAST('inf' AS DOUBLE)"),
            (float("-inf"), "CAST('-inf' AS DOUBLE)"),
        ],
    )
    def test_float_non_finite(self, value: float, expected: str) -> None:
        assert quote_literal(value) == expected

    def test_float_non_finite_in_list(self) -> None:
        assert (
            quote_literal([1.5, float("nan")])
            == "MAKE_ARRAY(1.5, CAST('NaN' AS DOUBLE))"
        )

    def test_float_subclass_non_finite(self) -> None:
        class MyFloat(float):
            pass

        assert quote_literal(MyFloat("inf")) == "CAST('inf' AS DOUBLE)"

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("1.23", "CAST('1.23' AS DECIMAL(3, 2))"),
            ("0.10", "CAST('0.10' AS DECIMAL(2, 2))"),
            ("-7", "CAST('-7' AS DECIMAL(1, 0))"),
            # More digits than a DOUBLE holds: a bare literal would round.
            (
                "12345678901234567.89",
                "CAST('12345678901234567.89' AS DECIMAL(19, 2))",
            ),
            # Exponent forms render as plain digits, never as a float literal.
            ("1E+3", "CAST('1000' AS DECIMAL(4, 0))"),
            ("1.234E-7", "CAST('0.0000001234' AS DECIMAL(10, 10))"),
            ("9" * 39, f"CAST('{'9' * 39}' AS DECIMAL(39, 0))"),
            # A zero's exponent adds no digits: 0 * 1E+80 is still one digit.
            ("0E+3", "CAST('0' AS DECIMAL(1, 0))"),
            ("0E+80", "CAST('0' AS DECIMAL(1, 0))"),
            ("-0E+80", "CAST('-0' AS DECIMAL(1, 0))"),
        ],
    )
    def test_decimal_keeps_exact_digits(self, value: str, expected: str) -> None:
        assert quote_literal(Decimal(value)) == expected

    def test_decimal_too_wide_raises(self) -> None:
        with pytest.raises(ValueError, match="at most 76"):
            quote_literal(Decimal("1" * 77))

    def test_decimal_in_list(self) -> None:
        assert (
            quote_literal([Decimal("1.5")])
            == "MAKE_ARRAY(CAST('1.5' AS DECIMAL(2, 1)))"
        )

    @pytest.mark.parametrize(
        "value",
        [0, -1, 2**63 - 1, -(2**63), 2**63, 2**64 - 1],
    )
    def test_int_in_64_bit_range_is_bare(self, value: int) -> None:
        assert quote_literal(value) == str(value)

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            # Past 64 bits a bare literal parses as a DOUBLE and rounds.
            (2**64, "CAST('18446744073709551616' AS DECIMAL(20, 0))"),
            (2**64 + 1, "CAST('18446744073709551617' AS DECIMAL(20, 0))"),
            (-(2**63) - 1, "CAST('-9223372036854775809' AS DECIMAL(19, 0))"),
            (10**75, f"CAST('1{'0' * 75}' AS DECIMAL(76, 0))"),
            (-(10**76) + 1, f"CAST('-{'9' * 76}' AS DECIMAL(76, 0))"),
        ],
    )
    def test_int_past_64_bits_keeps_exact_digits(
        self, value: int, expected: str
    ) -> None:
        assert quote_literal(value) == expected

    @pytest.mark.parametrize("exponent", [76, 77, 5000])
    @pytest.mark.parametrize("sign", [1, -1])
    def test_int_too_wide_raises(self, sign: int, exponent: int) -> None:
        with pytest.raises(ValueError, match="at most 76"):
            quote_literal(sign * 10**exponent)

    def test_int_past_64_bits_in_list_and_struct(self) -> None:
        wide = "CAST('18446744073709551617' AS DECIMAL(20, 0))"
        assert quote_literal([2**64 + 1]) == f"MAKE_ARRAY({wide})"
        assert quote_literal({"wei": 2**64 + 1}) == f"NAMED_STRUCT('wei', {wide})"

    @pytest.mark.parametrize("value", ["NaN", "sNaN", "Infinity", "-Infinity"])
    def test_decimal_non_finite_raises(self, value: str) -> None:
        with pytest.raises(ValueError, match="DECIMAL has no NaN or infinity"):
            quote_literal(Decimal(value))

    def test_string(self) -> None:
        assert quote_literal("hello") == "'hello'"

    def test_string_with_single_quote(self) -> None:
        assert quote_literal("O'Hara") == "'O''Hara'"

    def test_bytes(self) -> None:
        assert quote_literal(b"\x00\xff") == "X'00ff'"

    def test_date(self) -> None:
        assert quote_literal(date(2024, 5, 1)) == "CAST('2024-05-01' AS DATE)"

    def test_datetime(self) -> None:
        result = quote_literal(datetime(2024, 5, 1, 12, 30, 0))
        assert result == "CAST('2024-05-01 12:30:00' AS TIMESTAMP)"

    def test_time(self) -> None:
        assert quote_literal(time(9, 15, 30)) == "CAST('09:15:30' AS TIME)"

    def test_list_array(self) -> None:
        assert quote_literal([1, 2, 3]) == "MAKE_ARRAY(1, 2, 3)"

    def test_list_of_strings(self) -> None:
        assert quote_literal(["a", "b"]) == "MAKE_ARRAY('a', 'b')"

    def test_nested_list(self) -> None:
        assert (
            quote_literal([[1, 2], [3]])
            == "MAKE_ARRAY(MAKE_ARRAY(1, 2), MAKE_ARRAY(3))"
        )

    def test_dict_struct(self) -> None:
        assert quote_literal({"x": 1, "y": "a"}) == "NAMED_STRUCT('x', 1, 'y', 'a')"

    def test_unsupported_raises(self) -> None:
        with pytest.raises(TypeError, match="Cannot render"):
            quote_literal(object())
