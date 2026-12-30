"""An Expr has no truth value: Python's ``and``, ``or``, ``not`` and chained
comparisons test their operands' truth and cannot build SQL.

https://docs.python.org/3/reference/expressions.html#boolean-operations
https://docs.python.org/3/reference/expressions.html#comparisons
"""

import pytest

from spicepy import col
from spicepy._dataframe import SpiceDataFrame


def _frame() -> SpiceDataFrame:
    return SpiceDataFrame(None, "SELECT * FROM t")  # type: ignore[arg-type]


def test_and_does_not_drop_the_left_predicate():
    with pytest.raises(TypeError, match="&"):
        _frame().filter(col("a") > 1 and col("b") < 5)


def test_or_does_not_drop_the_right_predicate():
    with pytest.raises(TypeError, match=r"\|"):
        _frame().filter(col("a") > 1 or col("b") < 5)


def test_chained_comparison_does_not_drop_the_lower_bound():
    with pytest.raises(TypeError, match="between"):
        _frame().filter(1 < col("a") < 10)


def test_not_does_not_evaluate_to_false():
    with pytest.raises(TypeError, match="~"):
        _ = not col("a").is_null()


def test_in_does_not_evaluate_to_true():
    with pytest.raises(TypeError, match="in_"):
        _ = col("a") in [1, 2]


def test_if_does_not_take_a_comparison_as_true():
    with pytest.raises(TypeError):
        if col("a") == 1:
            pass


def test_operators_keep_both_predicates():
    predicate = (col("a") > 1) & ~(col("b") < 5) | col("c").between(1, 10)
    assert (
        _frame().filter(predicate).to_sql()
        == 'SELECT * FROM (SELECT * FROM t) WHERE ((("a" > 1) AND (NOT ("b" < 5)))'
        ' OR ("c" BETWEEN 1 AND 10))'
    )
