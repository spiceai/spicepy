"""Tests for the Expr DSL."""

from __future__ import annotations

import pyarrow as pa
import pytest

from spicepy import WindowFrame, case, col, lit
from spicepy import functions as F
from spicepy._expr import _has_aggregate, _Raw


class TestColAndLit:
    def test_col(self) -> None:
        assert col("city").to_sql() == '"city"'

    def test_col_qualified(self) -> None:
        assert col("city", "l").to_sql() == '"l"."city"'

    def test_lit_int(self) -> None:
        assert lit(5).to_sql() == "5"

    def test_int_past_64_bits_keeps_exact_digits(self) -> None:
        wide = "CAST('18446744073709551617' AS DECIMAL(20, 0))"
        assert lit(2**64 + 1).to_sql() == wide
        assert (col("wei") - (2**64 + 1)).to_sql() == f'("wei" - {wide})'
        assert col("wei").between(2**64 + 1, 2**64 + 2).to_sql() == (
            f"(\"wei\" BETWEEN {wide} AND CAST('18446744073709551618' AS DECIMAL(20, 0)))"
        )

    def test_lit_str(self) -> None:
        assert lit("a").to_sql() == "'a'"

    def test_lit_none(self) -> None:
        assert lit(None).to_sql() == "NULL"


class TestOperators:
    def test_add(self) -> None:
        assert (col("x") + 1).to_sql() == '("x" + 1)'

    def test_radd(self) -> None:
        assert (1 + col("x")).to_sql() == '(1 + "x")'

    def test_sub(self) -> None:
        assert (col("x") - 2).to_sql() == '("x" - 2)'

    def test_mul(self) -> None:
        assert (col("x") * 3).to_sql() == '("x" * 3)'

    def test_div(self) -> None:
        assert (col("x") / 2).to_sql() == '("x" / 2)'

    def test_mod(self) -> None:
        assert (col("x") % 3).to_sql() == '("x" % 3)'

    def test_rmod(self) -> None:
        assert (10 % col("x")).to_sql() == '(10 % "x")'

    def test_rand(self) -> None:
        assert (True & col("x")).to_sql() == '(TRUE AND "x")'

    def test_ror(self) -> None:
        assert (False | col("x")).to_sql() == '(FALSE OR "x")'

    def test_neg(self) -> None:
        assert (-col("x")).to_sql() == '(- "x")'

    def test_eq(self) -> None:
        assert (col("x") == 1).to_sql() == '("x" = 1)'

    def test_ne(self) -> None:
        assert (col("x") != 1).to_sql() == '("x" <> 1)'

    def test_lt(self) -> None:
        assert (col("x") < 5).to_sql() == '("x" < 5)'

    def test_le(self) -> None:
        assert (col("x") <= 5).to_sql() == '("x" <= 5)'

    def test_gt(self) -> None:
        assert (col("x") > 5).to_sql() == '("x" > 5)'

    def test_ge(self) -> None:
        assert (col("x") >= 5).to_sql() == '("x" >= 5)'

    def test_and(self) -> None:
        assert (
            (col("x") > 0) & (col("y") < 10)
        ).to_sql() == '(("x" > 0) AND ("y" < 10))'

    def test_or(self) -> None:
        assert (
            (col("x") > 0) | (col("y") < 10)
        ).to_sql() == '(("x" > 0) OR ("y" < 10))'

    def test_invert(self) -> None:
        assert (~col("flag")).to_sql() == '(NOT "flag")'


class TestPredicates:
    def test_is_null(self) -> None:
        assert col("x").is_null().to_sql() == '("x" IS NULL)'

    def test_is_not_null(self) -> None:
        assert col("x").is_not_null().to_sql() == '("x" IS NOT NULL)'

    def test_in(self) -> None:
        assert col("x").in_([1, 2, 3]).to_sql() == '("x" IN (1, 2, 3))'

    def test_in_strings(self) -> None:
        assert col("c").in_(["a", "b"]).to_sql() == """("c" IN ('a', 'b'))"""

    def test_in_empty(self) -> None:
        assert col("x").in_([]).to_sql() == "FALSE"

    def test_in_literals_made_with_lit(self) -> None:
        assert col("x").in_([lit(1), 2]).to_sql() == '("x" IN (1, 2))'

    def test_in_columns_and_expressions(self) -> None:
        expr = col("x").in_([col("y"), col("z") + 1, "a"])
        assert expr.to_sql() == """("x" IN ("y", ("z" + 1), 'a'))"""

    def test_in_function_call(self) -> None:
        expr = col("name").in_([F.lower(col("other")), None])
        assert expr.to_sql() == '("name" IN (LOWER("other"), NULL))'

    def test_in_finds_an_aggregate_among_its_values(self) -> None:
        assert _has_aggregate(col("x").in_([F.max(col("y"))]))
        assert not _has_aggregate(col("x").in_([col("y"), 1]))

    def test_between(self) -> None:
        assert col("x").between(1, 10).to_sql() == '("x" BETWEEN 1 AND 10)'


class TestPatternMatching:
    def test_like(self) -> None:
        assert col("name").like("%foo%").to_sql() == """("name" LIKE '%foo%')"""

    def test_ilike(self) -> None:
        assert col("name").ilike("%FOO%").to_sql() == """("name" ILIKE '%FOO%')"""

    def test_not_like(self) -> None:
        assert col("name").not_like("%bar%").to_sql() == """("name" NOT LIKE '%bar%')"""

    def test_not_ilike(self) -> None:
        assert (
            col("name").not_ilike("%bar%").to_sql() == """("name" NOT ILIKE '%bar%')"""
        )


class TestElementAccess:
    def test_array_element_zero_indexed(self) -> None:
        # Python 0-based -> DataFusion 1-based array_element
        assert col("arr")[0].to_sql() == 'ARRAY_ELEMENT("arr", 1)'

    def test_array_element_nonzero(self) -> None:
        assert col("arr")[2].to_sql() == 'ARRAY_ELEMENT("arr", 3)'

    def test_struct_field(self) -> None:
        assert col("s")["city"].to_sql() == """GET_FIELD("s", 'city')"""

    def test_negative_index_raises(self) -> None:
        with pytest.raises(IndexError, match="negative array indices"):
            _ = col("arr")[-1]

    def test_bool_key_raises(self) -> None:
        with pytest.raises(TypeError, match="not bool"):
            _ = col("arr")[True]

    def test_float_key_raises(self) -> None:
        with pytest.raises(TypeError, match="index must be"):
            _ = col("arr")[1.5]


class TestAliasAndCast:
    def test_alias(self) -> None:
        assert col("x").alias("y").to_sql() == '"x" AS "y"'

    def test_cast_string(self) -> None:
        assert col("x").cast("BIGINT").to_sql() == 'CAST("x" AS BIGINT)'

    def test_cast_arrow_type(self) -> None:
        assert col("x").cast(pa.int32()).to_sql() == 'CAST("x" AS INT)'

    def test_cast_arrow_string(self) -> None:
        assert col("x").cast(pa.string()).to_sql() == 'CAST("x" AS VARCHAR)'

    def test_cast_arrow_float(self) -> None:
        assert col("x").cast(pa.float64()).to_sql() == 'CAST("x" AS DOUBLE)'

    def test_cast_bad_type(self) -> None:
        with pytest.raises(TypeError):
            col("x").cast(object())

    def test_try_cast_string(self) -> None:
        assert col("x").try_cast("BIGINT").to_sql() == 'TRY_CAST("x" AS BIGINT)'

    def test_try_cast_arrow_type(self) -> None:
        assert col("x").try_cast(pa.int32()).to_sql() == 'TRY_CAST("x" AS INT)'


class TestAliasIsAProjectionName:
    """``AS`` is valid only in a select list; elsewhere the alias is dropped."""

    doubled = (col("fare") * 2).alias("doubled")

    def test_last_alias_wins(self) -> None:
        assert self.doubled.alias("d2").to_sql() == '("fare" * 2) AS "d2"'

    def test_operand(self) -> None:
        assert (self.doubled > 20).to_sql() == '(("fare" * 2) > 20)'
        assert (lit(1) + self.doubled).to_sql() == '(1 + ("fare" * 2))'
        assert (-self.doubled).to_sql() == '(- ("fare" * 2))'

    def test_predicates(self) -> None:
        assert self.doubled.is_null().to_sql() == '(("fare" * 2) IS NULL)'
        assert self.doubled.between(1, 2).to_sql() == ('(("fare" * 2) BETWEEN 1 AND 2)')
        assert col("fare").in_([self.doubled]).to_sql() == (
            '("fare" IN (("fare" * 2)))'
        )

    def test_function_argument_and_filter(self) -> None:
        total = F.sum(self.doubled).filter(self.doubled > 1).alias("total")
        assert total.to_sql() == (
            'SUM(("fare" * 2)) FILTER (WHERE (("fare" * 2) > 1)) AS "total"'
        )

    def test_cast(self) -> None:
        assert self.doubled.cast(pa.int64()).to_sql() == (
            'CAST(("fare" * 2) AS BIGINT)'
        )

    def test_case(self) -> None:
        expr = case().when(self.doubled > 1, self.doubled).otherwise(self.doubled)
        assert expr.to_sql() == (
            '(CASE WHEN (("fare" * 2) > 1) THEN ("fare" * 2) ELSE ("fare" * 2) END)'
        )

    def test_sort_and_window(self) -> None:
        assert self.doubled.desc().to_sql() == '("fare" * 2) DESC NULLS FIRST'
        window = F.row_number().over(
            partition_by=[self.doubled], order_by=[self.doubled]
        )
        assert window.to_sql() == (
            'ROW_NUMBER() OVER (PARTITION BY ("fare" * 2) ORDER BY ("fare" * 2))'
        )


class TestSortQualifier:
    def test_asc(self) -> None:
        assert col("x").asc().to_sql() == '"x" ASC NULLS LAST'

    def test_desc(self) -> None:
        assert col("x").desc().to_sql() == '"x" DESC NULLS FIRST'

    def test_asc_nulls_first(self) -> None:
        assert col("x").asc(nulls_first=True).to_sql() == '"x" ASC NULLS FIRST'


class TestCase:
    def test_basic(self) -> None:
        e = case().when(col("x") > 0, "pos").otherwise("neg")
        assert e.to_sql() == """(CASE WHEN ("x" > 0) THEN 'pos' ELSE 'neg' END)"""

    def test_multiple_branches(self) -> None:
        e = case().when(col("x") > 0, "pos").when(col("x") < 0, "neg").otherwise("zero")
        assert "WHEN" in e.to_sql() and e.to_sql().count("WHEN") == 2

    def test_no_branches_raises(self) -> None:
        with pytest.raises(ValueError, match="no WHEN"):
            case().to_sql()


class TestWindowFrame:
    def test_rows_unbounded_to_current(self) -> None:
        assert (
            WindowFrame("rows", None, 0).to_sql()
            == "ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW"
        )

    def test_rows_trailing_window(self) -> None:
        assert (
            WindowFrame("rows", 6, 0).to_sql()
            == "ROWS BETWEEN 6 PRECEDING AND CURRENT ROW"
        )

    def test_range_unbounded_both(self) -> None:
        assert (
            WindowFrame("range").to_sql()
            == "RANGE BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING"
        )

    def test_groups_centered(self) -> None:
        assert (
            WindowFrame("groups", 1, 1).to_sql()
            == "GROUPS BETWEEN 1 PRECEDING AND 1 FOLLOWING"
        )

    def test_units_case_insensitive(self) -> None:
        assert WindowFrame("ROWS", 0, 0).to_sql().startswith("ROWS BETWEEN")

    def test_bad_units_raises(self) -> None:
        with pytest.raises(ValueError, match="units"):
            WindowFrame("bogus")

    def test_negative_bound_raises(self) -> None:
        with pytest.raises(ValueError, match="non-negative"):
            WindowFrame("rows", -1, 0)


class TestRaw:
    def test_raw_passthrough(self) -> None:
        assert _Raw("FOO()").to_sql() == "FOO()"
