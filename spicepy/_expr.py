"""Expression DSL that compiles to SQL fragments.

The DataFrame layer (``spicepy._dataframe``) and the public ``spicepy.functions``
module both build trees of :class:`Expr` nodes. Calling :meth:`Expr.to_sql`
produces a SQL fragment safe to embed in a SELECT.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ._sql import quote_ident, quote_literal

if TYPE_CHECKING:
    from collections.abc import Iterator


class Expr:
    """Base class for column expressions.

    All operator overloads (``+ - * / % == != < <= > >= & | ~``) return a new
    :class:`Expr`, which means expressions compose without evaluating until the
    enclosing DataFrame is materialized.

    Note: ``__eq__`` and the other comparison operators are intentionally
    overridden to build SQL expression trees rather than to return ``bool``.
    This is the standard DataFrame DSL pattern (SQLAlchemy, pandas, polars,
    Ibis, datafusion-python all do the same). ``col("x") == 5`` returns an
    :class:`Expr` that compiles to ``"x" = 5``, not the Python ``bool`` ``False``.
    Subclasses therefore *must not* override ``__eq__`` to compare attributes —
    doing so would silently break filtering and joins. Static analyzers that
    flag subclasses for "missing ``__eq__``" are misapplying a rule that
    assumes value-semantics ``__eq__``; here ``__eq__`` is the DSL builder.
    """

    def to_sql(self) -> str:
        raise NotImplementedError

    # --- naming ---

    def alias(self, name: str) -> Expr:
        return _Alias(self, name)

    # --- type coercion ---

    def cast(self, arrow_type: Any) -> Expr:
        return _cast(self, arrow_type)

    def try_cast(self, arrow_type: Any) -> Expr:
        """Like :meth:`cast` but yields NULL instead of erroring on failure."""
        return _cast(self, arrow_type, is_try=True)

    # --- comparison (DSL: returns Expr, not bool — see class docstring) ---

    def __eq__(self, other: object) -> Expr:  # type: ignore[override]
        return _BinOp(self, "=", _coerce(other))

    def __ne__(self, other: object) -> Expr:  # type: ignore[override]
        return _BinOp(self, "<>", _coerce(other))

    def __lt__(self, other: object) -> Expr:
        return _BinOp(self, "<", _coerce(other))

    def __le__(self, other: object) -> Expr:
        return _BinOp(self, "<=", _coerce(other))

    def __gt__(self, other: object) -> Expr:
        return _BinOp(self, ">", _coerce(other))

    def __ge__(self, other: object) -> Expr:
        return _BinOp(self, ">=", _coerce(other))

    # --- arithmetic ---

    def __add__(self, other: object) -> Expr:
        return _BinOp(self, "+", _coerce(other))

    def __radd__(self, other: object) -> Expr:
        return _BinOp(_coerce(other), "+", self)

    def __sub__(self, other: object) -> Expr:
        return _BinOp(self, "-", _coerce(other))

    def __rsub__(self, other: object) -> Expr:
        return _BinOp(_coerce(other), "-", self)

    def __mul__(self, other: object) -> Expr:
        return _BinOp(self, "*", _coerce(other))

    def __rmul__(self, other: object) -> Expr:
        return _BinOp(_coerce(other), "*", self)

    def __truediv__(self, other: object) -> Expr:
        return _BinOp(self, "/", _coerce(other))

    def __rtruediv__(self, other: object) -> Expr:
        return _BinOp(_coerce(other), "/", self)

    def __mod__(self, other: object) -> Expr:
        return _BinOp(self, "%", _coerce(other))

    def __rmod__(self, other: object) -> Expr:
        return _BinOp(_coerce(other), "%", self)

    def __neg__(self) -> Expr:
        return _UnaryOp("-", self)

    # --- logical ---

    def __and__(self, other: object) -> Expr:
        return _BinOp(self, "AND", _coerce(other))

    def __rand__(self, other: object) -> Expr:
        return _BinOp(_coerce(other), "AND", self)

    def __or__(self, other: object) -> Expr:
        return _BinOp(self, "OR", _coerce(other))

    def __ror__(self, other: object) -> Expr:
        return _BinOp(_coerce(other), "OR", self)

    def __invert__(self) -> Expr:
        return _UnaryOp("NOT", self)

    # --- null checks ---

    def is_null(self) -> Expr:
        return _Postfix(self, "IS NULL")

    def is_not_null(self) -> Expr:
        return _Postfix(self, "IS NOT NULL")

    # --- set membership ---

    def in_(self, values: list[Any]) -> Expr:
        """Whether this expression equals any of ``values``.

        Each value is a Python literal or an :class:`Expr`, such as a column,
        a function call or ``lit(...)``.
        """
        if not values:
            return _Raw("FALSE")
        return _In(self, [_coerce(v) for v in values])

    def between(self, lo: Any, hi: Any) -> Expr:
        return _Between(self, _coerce(lo), _coerce(hi))

    # --- pattern matching ---

    def like(self, pattern: Any) -> Expr:
        return _BinOp(self, "LIKE", _coerce(pattern))

    def ilike(self, pattern: Any) -> Expr:
        return _BinOp(self, "ILIKE", _coerce(pattern))

    def not_like(self, pattern: Any) -> Expr:
        return _BinOp(self, "NOT LIKE", _coerce(pattern))

    def not_ilike(self, pattern: Any) -> Expr:
        return _BinOp(self, "NOT ILIKE", _coerce(pattern))

    # --- element / field access ---

    def __getitem__(self, key: Any) -> Expr:
        """Access an array element (0-indexed ``int``) or struct field (``str``).

        Array indexing follows Python's 0-based convention and compiles to
        DataFusion's 1-based ``array_element`` — so ``col("a")[0]`` is the first
        element. Negative indices are rejected (the 0-based → 1-based mapping
        cannot express from-the-end access); use
        :func:`spicepy.functions.array_element` with an explicit SQL index if you
        need it. Struct fields compile to ``get_field``. For slicing, use
        :func:`spicepy.functions.array_slice`.
        """
        if isinstance(key, bool):
            raise TypeError("index must be int or str, not bool")
        if isinstance(key, int):
            if key < 0:
                raise IndexError(
                    "negative array indices are not supported; use a non-negative "
                    "0-based index, or F.array_element() with an explicit SQL index"
                )
            return _Func("ARRAY_ELEMENT", [self, _Literal(key + 1)])
        if isinstance(key, str):
            return _Func("GET_FIELD", [self, _Literal(key)])
        raise TypeError(
            "index must be int (array element) or str (struct field), "
            f"got {type(key).__name__}"
        )

    def __iter__(self) -> Iterator[Expr]:
        raise TypeError(
            "An Expr is not iterable: expr[i] builds SQL for any index, so it "
            "has no end. Pass a single expression where one is expected, and "
            "wrap it in a list where a list is expected."
        )

    # --- sort qualifier (used inside sort()/order_by) ---

    def asc(self, nulls_first: bool = False) -> _SortExpr:
        return _SortExpr(self, ascending=True, nulls_first=nulls_first)

    def desc(self, nulls_first: bool = True) -> _SortExpr:
        return _SortExpr(self, ascending=False, nulls_first=nulls_first)

    def __repr__(self) -> str:
        return f"Expr<{self.to_sql()}>"

    def __hash__(self) -> int:
        return id(self)

    def __bool__(self) -> bool:
        raise TypeError(
            "An Expr has no truth value, so `and`, `or`, `not`, `in`, `if` and "
            "chained comparisons (`1 < x < 10`) cannot build SQL. Use `&`, `|` "
            "and `~` with each comparison in parentheses, and in_() or between()."
        )


def _unalias(expr: Expr) -> Expr:
    """The expression an alias names.

    ``AS`` is valid only where a projection lists the expression, so every
    other position renders what the alias wraps.
    """
    while isinstance(expr, _Alias):
        expr = expr.inner
    return expr


def _coerce(value: object) -> Expr:
    if isinstance(value, Expr):
        return value
    return _Literal(value)


# pyarrow.types predicates and the SQL type name the runtime's planner reads
# for each: https://datafusion.apache.org/user-guide/sql/data_types.html
_ARROW_SQL_TYPES = (
    ("is_int8", "TINYINT"),
    ("is_int16", "SMALLINT"),
    ("is_int32", "INT"),
    ("is_int64", "BIGINT"),
    ("is_uint8", "TINYINT UNSIGNED"),
    ("is_uint16", "SMALLINT UNSIGNED"),
    ("is_uint32", "INT UNSIGNED"),
    ("is_uint64", "BIGINT UNSIGNED"),
    ("is_float32", "FLOAT"),
    ("is_float64", "DOUBLE"),
    ("is_boolean", "BOOLEAN"),
    ("is_string", "VARCHAR"),
    ("is_large_string", "VARCHAR"),
    ("is_binary", "BYTEA"),
    ("is_large_binary", "BYTEA"),
    ("is_date32", "DATE"),
    ("is_date64", "DATE"),
    ("is_time", "TIME"),
    ("is_timestamp", "TIMESTAMP"),
)
_TIMESTAMP_PRECISION = {"s": 0, "ms": 3, "us": 6}
_ARROW_UNITS = {
    "s": "Second",
    "ms": "Millisecond",
    "us": "Microsecond",
    "ns": "Nanosecond",
}


def _arrow_type_to_sql(arrow_type: Any) -> str:
    import pyarrow as pa  # local import to keep base module light

    if isinstance(arrow_type, str):
        return arrow_type
    if not isinstance(arrow_type, pa.DataType):
        raise TypeError(f"Unsupported cast target: {arrow_type!r}")
    if pa.types.is_decimal(arrow_type):
        return f"DECIMAL({arrow_type.precision}, {arrow_type.scale})"
    if pa.types.is_timestamp(arrow_type) and arrow_type.unit != "ns":
        return f"TIMESTAMP({_TIMESTAMP_PRECISION[arrow_type.unit]})"
    for predicate, sql_type in _ARROW_SQL_TYPES:
        if getattr(pa.types, predicate)(arrow_type):
            return sql_type
    return str(arrow_type).upper()


_ARROW_TYPE_NAMES = (
    ("is_boolean", "Boolean"),
    ("is_int8", "Int8"),
    ("is_int16", "Int16"),
    ("is_int32", "Int32"),
    ("is_int64", "Int64"),
    ("is_uint8", "UInt8"),
    ("is_uint16", "UInt16"),
    ("is_uint32", "UInt32"),
    ("is_uint64", "UInt64"),
    ("is_float16", "Float16"),
    ("is_float32", "Float32"),
    ("is_float64", "Float64"),
    ("is_string", "Utf8"),
    ("is_large_string", "LargeUtf8"),
    ("is_string_view", "Utf8View"),
    ("is_binary", "Binary"),
    ("is_large_binary", "LargeBinary"),
    ("is_binary_view", "BinaryView"),
    ("is_date32", "Date32"),
    ("is_date64", "Date64"),
)
_ARROW_LIST_NAMES = (
    ("is_list", "List"),
    ("is_large_list", "LargeList"),
    ("is_list_view", "ListView"),
    ("is_large_list_view", "LargeListView"),
)
_ARROW_INTERVAL_NAMES = {
    "month_interval": "YearMonth",
    "day_time_interval": "DayTime",
    "month_day_nano_interval": "MonthDayNano",
}


def _arrow_field_name(field: Any) -> str:
    # arrow_cast reads a quoted name as written, with no escape sequences.
    name = field.name
    if '"' in name or "\\" in name or not name.isprintable():
        raise ValueError(f"Unsupported field name in a cast target: {name!r}")
    return f'"{name}"'


def _arrow_field_type(field: Any) -> str:
    name = _arrow_type_name(field.type)
    return name if field.nullable else f"non-null {name}"


def _arrow_nested_type_name(arrow_type: Any) -> str | None:
    import pyarrow as pa  # local import to keep base module light

    for predicate, name in _ARROW_LIST_NAMES:
        if getattr(pa.types, predicate)(arrow_type):
            return f"{name}({_arrow_field_type(arrow_type.value_field)})"
    if pa.types.is_fixed_size_list(arrow_type):
        item = _arrow_field_type(arrow_type.value_field)
        return f"FixedSizeList({arrow_type.list_size} x {item})"
    if pa.types.is_struct(arrow_type):
        fields = ", ".join(
            f"{_arrow_field_name(field)}: {_arrow_field_type(field)}"
            for field in arrow_type
        )
        return f"Struct({fields})"
    if pa.types.is_map(arrow_type):
        key = _arrow_type_name(arrow_type.key_type)
        value = _arrow_field_type(arrow_type.item_field)
        order = "sorted" if arrow_type.keys_sorted else "unsorted"
        entries = f'Struct("key": non-null {key}, "value": {value})'
        return f'Map("entries": non-null {entries}, {order})'
    if pa.types.is_dictionary(arrow_type):
        index = _arrow_type_name(arrow_type.index_type)
        return f"Dictionary({index}, {_arrow_type_name(arrow_type.value_type)})"
    return None


def _arrow_type_name(arrow_type: Any) -> str:
    """The name ``arrow_cast`` reads as ``arrow_type``.

    https://datafusion.apache.org/user-guide/sql/scalar_functions.html#arrow-cast
    """
    import pyarrow as pa  # local import to keep base module light

    for predicate, name in _ARROW_TYPE_NAMES:
        if getattr(pa.types, predicate)(arrow_type):
            return name
    if pa.types.is_timestamp(arrow_type):
        unit = _ARROW_UNITS[arrow_type.unit]
        if arrow_type.tz is None:
            return f"Timestamp({unit}, None)"
        zone = arrow_type.tz
        if '"' in zone or "\\" in zone or not zone.isprintable():
            raise ValueError(f"Unsupported time zone: {arrow_type.tz!r}")
        return f'Timestamp({unit}, Some("{arrow_type.tz}"))'
    if pa.types.is_time(arrow_type):
        return f"Time{arrow_type.bit_width}({_ARROW_UNITS[arrow_type.unit]})"
    if pa.types.is_duration(arrow_type):
        return f"Duration({_ARROW_UNITS[arrow_type.unit]})"
    if pa.types.is_interval(arrow_type):
        return f"Interval({_ARROW_INTERVAL_NAMES[str(arrow_type)]})"
    if pa.types.is_decimal(arrow_type):
        bits = arrow_type.bit_width
        return f"Decimal{bits}({arrow_type.precision}, {arrow_type.scale})"
    if pa.types.is_fixed_size_binary(arrow_type):
        return f"FixedSizeBinary({arrow_type.byte_width})"
    nested = _arrow_nested_type_name(arrow_type)
    if nested is None:
        raise TypeError(f"Unsupported cast target: {arrow_type!r}")
    return nested


def _arrow_cast_type(arrow_type: Any) -> str | None:
    """The ``arrow_cast`` name of a type no SQL type name spells, else ``None``."""
    import pyarrow as pa  # local import to keep base module light

    if not isinstance(arrow_type, pa.DataType):
        return None
    types = pa.types
    by_name = (
        (types.is_timestamp(arrow_type) and arrow_type.tz is not None)
        or (types.is_time(arrow_type) and arrow_type.unit != "ns")
        or types.is_duration(arrow_type)
        or types.is_interval(arrow_type)
        or types.is_float16(arrow_type)
        or types.is_string_view(arrow_type)
        or types.is_binary_view(arrow_type)
        or (types.is_fixed_size_binary(arrow_type) and not types.is_decimal(arrow_type))
        or types.is_nested(arrow_type)
        or types.is_dictionary(arrow_type)
    )
    return _arrow_type_name(arrow_type) if by_name else None


def _cast(inner: Expr, arrow_type: Any, is_try: bool = False) -> Expr:
    arrow_name = _arrow_cast_type(arrow_type)
    if arrow_name is None:
        return _Cast(inner, _arrow_type_to_sql(arrow_type), is_try)
    func = "ARROW_TRY_CAST" if is_try else "ARROW_CAST"
    return _Func(func, [inner, _Literal(arrow_name)])


class _Col(Expr):
    __slots__ = ("name", "qualifier")

    def __init__(self, name: str, qualifier: str | None = None) -> None:
        self.name = name
        self.qualifier = qualifier

    def to_sql(self) -> str:
        if self.qualifier is None:
            return quote_ident(self.name)
        return f"{quote_ident(self.qualifier)}.{quote_ident(self.name)}"


class _Literal(Expr):
    __slots__ = ("value",)

    def __init__(self, value: Any) -> None:
        self.value = value

    def to_sql(self) -> str:
        return quote_literal(self.value)


class _Raw(Expr):
    """Escape hatch: a SQL fragment the user has vouched for."""

    __slots__ = ("sql",)

    def __init__(self, sql: str) -> None:
        self.sql = sql

    def to_sql(self) -> str:
        return self.sql


class _BinOp(Expr):
    __slots__ = ("left", "op", "right")

    def __init__(self, left: Expr, op: str, right: Expr) -> None:
        self.left = left
        self.op = op
        self.right = right

    def to_sql(self) -> str:
        left = _unalias(self.left).to_sql()
        return f"({left} {self.op} {_unalias(self.right).to_sql()})"


class _UnaryOp(Expr):
    __slots__ = ("inner", "op")

    def __init__(self, op: str, inner: Expr) -> None:
        self.op = op
        self.inner = inner

    def to_sql(self) -> str:
        return f"({self.op} {_unalias(self.inner).to_sql()})"


class _Postfix(Expr):
    __slots__ = ("inner", "suffix")

    def __init__(self, inner: Expr, suffix: str) -> None:
        self.inner = inner
        self.suffix = suffix

    def to_sql(self) -> str:
        return f"({_unalias(self.inner).to_sql()} {self.suffix})"


class _In(Expr):
    __slots__ = ("inner", "values")

    def __init__(self, inner: Expr, values: list[Expr]) -> None:
        self.inner = inner
        self.values = values

    def to_sql(self) -> str:
        rendered = ", ".join(_unalias(value).to_sql() for value in self.values)
        return f"({_unalias(self.inner).to_sql()} IN ({rendered}))"


class _Between(Expr):
    __slots__ = ("hi", "inner", "lo")

    def __init__(self, inner: Expr, lo: Expr, hi: Expr) -> None:
        self.inner = inner
        self.lo = lo
        self.hi = hi

    def to_sql(self) -> str:
        lo, hi = _unalias(self.lo).to_sql(), _unalias(self.hi).to_sql()
        return f"({_unalias(self.inner).to_sql()} BETWEEN {lo} AND {hi})"


class _Alias(Expr):
    __slots__ = ("inner", "name")

    def __init__(self, inner: Expr, name: str) -> None:
        self.inner = inner
        self.name = name

    def to_sql(self) -> str:
        return f"{_unalias(self.inner).to_sql()} AS {quote_ident(self.name)}"


class _Cast(Expr):
    __slots__ = ("inner", "is_try", "type_sql")

    def __init__(self, inner: Expr, type_sql: str, is_try: bool = False) -> None:
        self.inner = inner
        self.type_sql = type_sql
        self.is_try = is_try

    def to_sql(self) -> str:
        func = "TRY_CAST" if self.is_try else "CAST"
        return f"{func}({_unalias(self.inner).to_sql()} AS {self.type_sql})"


class _Func(Expr):
    """A scalar/aggregate function call: ``name(arg, arg, ...)``."""

    __slots__ = ("args", "distinct", "filter_pred", "name")

    def __init__(
        self,
        name: str,
        args: list[Expr],
        distinct: bool = False,
        filter_pred: Expr | None = None,
    ) -> None:
        self.name = name
        self.args = args
        self.distinct = distinct
        self.filter_pred = filter_pred

    def to_sql(self) -> str:
        prefix = "DISTINCT " if self.distinct else ""
        if not self.args:
            call = f"{self.name}()"
        else:
            rendered = ", ".join(_unalias(a).to_sql() for a in self.args)
            call = f"{self.name}({prefix}{rendered})"
        if self.filter_pred is not None:
            call = f"{call} FILTER (WHERE {_unalias(self.filter_pred).to_sql()})"
        return call

    def filter(self, predicate: Expr) -> _Func:
        """Attach a ``FILTER (WHERE ...)`` clause to this aggregate call.

        Example: ``F.sum(col("amt")).filter(col("status") == "paid")``.
        """
        return _Func(self.name, self.args, self.distinct, filter_pred=predicate)

    def over(
        self,
        partition_by: Expr | list[Expr] | None = None,
        order_by: Expr | _SortExpr | list[Expr | _SortExpr] | None = None,
        frame: WindowFrame | None = None,
    ) -> Expr:
        # A bare Expr must be boxed here: an Expr is not iterable.
        if isinstance(partition_by, Expr):
            partition_by = [partition_by]
        if isinstance(order_by, (Expr, _SortExpr)):
            order_by = [order_by]
        return _Window(self, partition_by or [], order_by or [], frame)


class _Case(Expr):
    """CASE WHEN ... THEN ... [WHEN ... THEN ...] [ELSE ...] END."""

    __slots__ = ("branches", "else_value")

    def __init__(self) -> None:
        self.branches: list[tuple[Expr, Expr]] = []
        self.else_value: Expr | None = None

    def when(self, predicate: Expr, value: Any) -> _Case:
        self.branches.append((predicate, _coerce(value)))
        return self

    def otherwise(self, value: Any) -> _Case:
        self.else_value = _coerce(value)
        return self

    def to_sql(self) -> str:
        if not self.branches:
            raise ValueError("CASE expression has no WHEN clauses")
        parts = ["CASE"]
        for pred, val in self.branches:
            parts.append(
                f"WHEN {_unalias(pred).to_sql()} THEN {_unalias(val).to_sql()}"
            )
        if self.else_value is not None:
            parts.append(f"ELSE {_unalias(self.else_value).to_sql()}")
        parts.append("END")
        return "(" + " ".join(parts) + ")"


class _Window(Expr):
    __slots__ = ("frame", "func", "order_by", "partition_by")

    def __init__(
        self,
        func: _Func,
        partition_by: list[Expr],
        order_by: list[Expr | _SortExpr],
        frame: WindowFrame | None = None,
    ) -> None:
        self.func = func
        self.partition_by = partition_by
        self.order_by = order_by
        self.frame = frame

    def to_sql(self) -> str:
        parts = []
        if self.partition_by:
            parts.append(
                "PARTITION BY "
                + ", ".join(_unalias(e).to_sql() for e in self.partition_by)
            )
        if self.order_by:
            parts.append("ORDER BY " + ", ".join(_sort_sql(e) for e in self.order_by))
        if self.frame is not None:
            parts.append(self.frame.to_sql())
        return f"{self.func.to_sql()} OVER ({' '.join(parts)})"


class WindowFrame:
    """A window frame: ``ROWS|RANGE|GROUPS BETWEEN <start> AND <end>``.

    Passed to :meth:`Expr.over` to bound a window function (running totals,
    moving averages). Bounds follow the datafusion-python convention:

    * ``None`` — unbounded (``UNBOUNDED PRECEDING`` at the start,
      ``UNBOUNDED FOLLOWING`` at the end).
    * ``0`` — ``CURRENT ROW``.
    * ``n > 0`` — ``n PRECEDING`` at the start, ``n FOLLOWING`` at the end.

    Example — a trailing 7-row moving average::

        F.avg(col("v")).over(
            order_by=[col("ts")],
            frame=WindowFrame("rows", 6, 0),
        )
    """

    __slots__ = ("end_bound", "start_bound", "units")

    _UNITS = ("rows", "range", "groups")

    def __init__(
        self,
        units: str,
        start_bound: int | None = None,
        end_bound: int | None = None,
    ) -> None:
        normalized = units.lower()
        if normalized not in self._UNITS:
            raise ValueError(
                f"Unknown window frame units {units!r}; "
                f"expected one of {list(self._UNITS)}"
            )
        if start_bound is not None and start_bound < 0:
            raise ValueError("start_bound must be None or a non-negative integer")
        if end_bound is not None and end_bound < 0:
            raise ValueError("end_bound must be None or a non-negative integer")
        self.units = normalized
        self.start_bound = start_bound
        self.end_bound = end_bound

    def to_sql(self) -> str:
        return (
            f"{self.units.upper()} BETWEEN "
            f"{self._bound_sql(self.start_bound, 'PRECEDING')} AND "
            f"{self._bound_sql(self.end_bound, 'FOLLOWING')}"
        )

    @staticmethod
    def _bound_sql(bound: int | None, direction: str) -> str:
        if bound is None:
            return f"UNBOUNDED {direction}"
        if bound == 0:
            return "CURRENT ROW"
        return f"{bound} {direction}"

    def __repr__(self) -> str:
        return f"WindowFrame({self.to_sql()})"


class _SortExpr:
    """An Expr together with ASC/DESC and NULLS FIRST/LAST modifiers.

    Returned by ``Expr.asc()`` / ``Expr.desc()`` and accepted by
    ``SpiceDataFrame.sort`` / window ``order_by``.
    """

    __slots__ = ("ascending", "expr", "nulls_first")

    def __init__(self, expr: Expr, ascending: bool, nulls_first: bool) -> None:
        self.expr = expr
        self.ascending = ascending
        self.nulls_first = nulls_first

    def to_sql(self) -> str:
        direction = "ASC" if self.ascending else "DESC"
        nulls = "NULLS FIRST" if self.nulls_first else "NULLS LAST"
        return f"{_unalias(self.expr).to_sql()} {direction} {nulls}"


_AGGREGATES = frozenset(
    {
        "APPROX_DISTINCT",
        "APPROX_MEDIAN",
        "APPROX_PERCENTILE_CONT",
        "ARRAY_AGG",
        "AVG",
        "BIT_AND",
        "BIT_OR",
        "BIT_XOR",
        "BOOL_AND",
        "BOOL_OR",
        "CORR",
        "COUNT",
        "COVAR_POP",
        "COVAR_SAMP",
        "MAX",
        "MEDIAN",
        "MIN",
        "STDDEV",
        "STDDEV_POP",
        "STDDEV_SAMP",
        "STRING_AGG",
        "SUM",
        "VAR",
        "VAR_POP",
        "VAR_SAMP",
    }
)


def _has_aggregate(expr: Expr) -> bool:
    """Whether an expression calls an aggregate function outside a window."""
    # An explicit stack: a long chain of operators nests deeper than the
    # interpreter's recursion limit allows a second walk beside to_sql().
    pending: list[object] = [expr]
    while pending:
        node = pending.pop()
        if isinstance(node, (list, tuple)):
            pending.extend(node)
        elif isinstance(node, Expr) and not isinstance(node, _Window):
            if isinstance(node, _Func) and node.name.upper() in _AGGREGATES:
                return True
            pending.extend(
                getattr(node, slot) for slot in getattr(type(node), "__slots__", ())
            )
    return False


def _sort_sql(item: Expr | _SortExpr) -> str:
    if isinstance(item, _SortExpr):
        return item.to_sql()
    return _unalias(item).to_sql()


# --- public builders ---


def col(name: str, qualifier: str | None = None) -> Expr:
    """Reference a column by name. ``col("city")`` -> ``"city"``."""
    return _Col(name, qualifier)


def lit(value: Any) -> Expr:
    """Wrap a Python value as a SQL literal expression."""
    return _Literal(value)


def case() -> _Case:
    """Start a CASE expression: ``case().when(pred, v).when(pred, v).otherwise(v)``."""
    return _Case()
