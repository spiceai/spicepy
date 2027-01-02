"""An Expr is not iterable: ``expr[i]`` builds SQL for every index and never
raises IndexError, so the sequence iteration protocol would never end.

https://docs.python.org/3/reference/datamodel.html#object.__getitem__
https://docs.python.org/3/library/functions.html#iter
"""

import itertools

import pytest

from spicepy import col
from spicepy import functions as F
from spicepy._dataframe import SpiceDataFrame
from spicepy._expr import _Col

_BOUND = 8


class _BoundedCol(_Col):
    """A column that fails, instead of running forever, when it is iterated."""

    __slots__ = ()

    def __getitem__(self, key):
        if isinstance(key, int) and key >= _BOUND:
            raise AssertionError("the Expr was iterated as an endless sequence")
        return super().__getitem__(key)


def _frame() -> SpiceDataFrame:
    return SpiceDataFrame(None, "SELECT * FROM t")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "expr",
    [col("a"), col("a") + 1, F.upper(col("a")), col("a").alias("b"), col("a")[0]],
)
def test_iter_raises_type_error(expr):
    with pytest.raises(TypeError, match="not iterable"):
        list(itertools.islice(iter(expr), _BOUND))


def test_unpacking_into_select_raises_type_error():
    with pytest.raises(TypeError, match="not iterable"):
        _frame().select(*_BoundedCol("a"))


def test_join_keys_given_as_expr_raise_type_error():
    with pytest.raises(TypeError, match="not iterable"):
        _frame().join(
            _frame(), left_on=_BoundedCol("id"), right_on=_BoundedCol("user_id")
        )


def test_indexing_still_builds_sql():
    assert col("a")[0].to_sql() == 'ARRAY_ELEMENT("a", 1)'
    assert col("a")["f"].to_sql() == "GET_FIELD(\"a\", 'f')"
