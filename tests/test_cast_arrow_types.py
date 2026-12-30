"""Arrow cast targets render as SQL type names the runtime's planner accepts."""

import pyarrow as pa
import pytest

from spicepy import col

# DataFusion's SQL planner (convert_simple_data_type) reads these names as the
# Arrow type on the left; it refuses pyarrow's own spellings (DECIMAL128(10, 2),
# UINT8, BINARY, TIME64[US]) as unsupported SQL types.
CASES = [
    (pa.decimal128(10, 2), "DECIMAL(10, 2)"),
    (pa.decimal128(38, 0), "DECIMAL(38, 0)"),
    (pa.decimal256(50, 10), "DECIMAL(50, 10)"),
    (pa.uint8(), "TINYINT UNSIGNED"),
    (pa.uint16(), "SMALLINT UNSIGNED"),
    (pa.uint32(), "INT UNSIGNED"),
    (pa.uint64(), "BIGINT UNSIGNED"),
    (pa.binary(), "BYTEA"),
    (pa.large_binary(), "BYTEA"),
    (pa.time64("ns"), "TIME"),
    (pa.timestamp("ns"), "TIMESTAMP"),
    (pa.timestamp("us"), "TIMESTAMP(6)"),
    (pa.timestamp("ms"), "TIMESTAMP(3)"),
    (pa.timestamp("s"), "TIMESTAMP(0)"),
]

# No SQL type name spells these, so they go through arrow_cast, which takes the
# Arrow type by name:
# https://datafusion.apache.org/user-guide/sql/scalar_functions.html#arrow-cast
ARROW_CAST_CASES = [
    (pa.timestamp("us", "UTC"), 'Timestamp(Microsecond, Some("UTC"))'),
    (
        pa.timestamp("ms", "America/New_York"),
        'Timestamp(Millisecond, Some("America/New_York"))',
    ),
    (pa.timestamp("ns", "+02:00"), 'Timestamp(Nanosecond, Some("+02:00"))'),
    (pa.timestamp("s", "UTC"), 'Timestamp(Second, Some("UTC"))'),
    (pa.time32("s"), "Time32(Second)"),
    (pa.time32("ms"), "Time32(Millisecond)"),
    (pa.time64("us"), "Time64(Microsecond)"),
    (pa.duration("s"), "Duration(Second)"),
    (pa.duration("ns"), "Duration(Nanosecond)"),
    (pa.float16(), "Float16"),
    (pa.list_(pa.int32()), "List(Int32)"),
    (pa.large_list(pa.string()), "LargeList(Utf8)"),
    (pa.list_(pa.float64(), 3), "FixedSizeList(3 x Float64)"),
    (pa.list_view(pa.int64()), "ListView(Int64)"),
    (pa.large_list_view(pa.int64()), "LargeListView(Int64)"),
    (pa.list_(pa.list_(pa.uint8())), "List(List(UInt8))"),
    (pa.list_(pa.timestamp("ms")), "List(Timestamp(Millisecond, None))"),
    (pa.list_(pa.time64("ns")), "List(Time64(Nanosecond))"),
    (pa.list_(pa.decimal128(10, 2)), "List(Decimal128(10, 2))"),
    (pa.list_(pa.decimal256(50, 1)), "List(Decimal256(50, 1))"),
    (
        pa.list_(pa.field("item", pa.int32(), nullable=False)),
        "List(non-null Int32)",
    ),
    (
        pa.struct([("a", pa.int32()), ("b c", pa.large_string())]),
        'Struct("a": Int32, "b c": LargeUtf8)',
    ),
    (
        pa.struct([pa.field("a", pa.list_(pa.date32()), nullable=False)]),
        'Struct("a": non-null List(Date32))',
    ),
    (
        pa.map_(pa.string(), pa.float64()),
        'Map("entries": non-null Struct("key": non-null Utf8, "value": Float64),'
        " unsorted)",
    ),
    (
        pa.map_(pa.int64(), pa.bool_(), keys_sorted=True),
        'Map("entries": non-null Struct("key": non-null Int64, "value": Boolean),'
        " sorted)",
    ),
    (pa.dictionary(pa.int32(), pa.string()), "Dictionary(Int32, Utf8)"),
    (pa.binary(4), "FixedSizeBinary(4)"),
    (pa.list_(pa.binary(4)), "List(FixedSizeBinary(4))"),
    (pa.month_day_nano_interval(), "Interval(MonthDayNano)"),
    (pa.list_(pa.duration("us")), "List(Duration(Microsecond))"),
    (pa.string_view(), "Utf8View"),
    (pa.binary_view(), "BinaryView"),
]


@pytest.mark.parametrize(("arrow_type", "sql_type"), CASES, ids=str)
def test_cast_renders_a_sql_type_name(arrow_type: pa.DataType, sql_type: str) -> None:
    assert col("x").cast(arrow_type).to_sql() == f'CAST("x" AS {sql_type})'


@pytest.mark.parametrize(("arrow_type", "sql_type"), CASES, ids=str)
def test_try_cast_renders_a_sql_type_name(
    arrow_type: pa.DataType, sql_type: str
) -> None:
    assert col("x").try_cast(arrow_type).to_sql() == f'TRY_CAST("x" AS {sql_type})'


@pytest.mark.parametrize(("arrow_type", "arrow_name"), ARROW_CAST_CASES, ids=str)
def test_cast_keeps_what_no_sql_type_name_spells(
    arrow_type: pa.DataType, arrow_name: str
) -> None:
    assert col("x").cast(arrow_type).to_sql() == f"ARROW_CAST(\"x\", '{arrow_name}')"


@pytest.mark.parametrize(("arrow_type", "arrow_name"), ARROW_CAST_CASES, ids=str)
def test_try_cast_keeps_what_no_sql_type_name_spells(
    arrow_type: pa.DataType, arrow_name: str
) -> None:
    sql = col("x").try_cast(arrow_type).to_sql()
    assert sql == f"ARROW_TRY_CAST(\"x\", '{arrow_name}')"


def test_cast_of_an_aliased_column_drops_the_alias() -> None:
    sql = col("x").alias("y").cast(pa.timestamp("us", "UTC")).to_sql()
    assert sql == """ARROW_CAST("x", 'Timestamp(Microsecond, Some("UTC"))')"""


@pytest.mark.parametrize("zone", ['UTC")) --', "UTC\\", "UTC\n) --"])
def test_cast_refuses_a_time_zone_that_would_end_the_type_name(zone: str) -> None:
    with pytest.raises(ValueError, match="Unsupported time zone"):
        col("x").cast(pa.timestamp("us", zone))


def test_cast_escapes_a_quote_in_the_time_zone() -> None:
    sql = col("x").cast(pa.timestamp("us", "it's")).to_sql()
    assert sql == """ARROW_CAST("x", 'Timestamp(Microsecond, Some("it''s"))')"""


def test_cast_keeps_the_time_zone_of_a_nested_timestamp() -> None:
    sql = col("x").cast(pa.list_(pa.timestamp("us", "UTC"))).to_sql()
    assert sql == """ARROW_CAST("x", 'List(Timestamp(Microsecond, Some("UTC")))')"""


def test_cast_escapes_a_quote_in_a_struct_field_name() -> None:
    sql = col("x").cast(pa.struct([("it's", pa.int32())])).to_sql()
    assert sql == """ARROW_CAST("x", 'Struct("it''s": Int32)')"""


@pytest.mark.parametrize("name", ['a": Int32) --', "a\\", "a\nb"])
def test_cast_refuses_a_field_name_that_would_end_the_type_name(name: str) -> None:
    with pytest.raises(ValueError, match="Unsupported field name"):
        col("x").cast(pa.struct([(name, pa.int32())]))


def test_cast_refuses_a_time_zone_that_would_end_a_nested_type_name() -> None:
    with pytest.raises(ValueError, match="Unsupported time zone"):
        col("x").cast(pa.list_(pa.timestamp("us", 'UTC")) --')))


@pytest.mark.parametrize(
    "arrow_type",
    [pa.list_(pa.null()), pa.dense_union([pa.field("a", pa.int32())])],
    ids=str,
)
def test_cast_refuses_a_type_arrow_cast_cannot_name(arrow_type: pa.DataType) -> None:
    with pytest.raises(TypeError, match="Unsupported cast target"):
        col("x").cast(arrow_type)
