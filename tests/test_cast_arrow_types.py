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


@pytest.mark.parametrize("zone", ['UTC")) --', "UTC\\"])
def test_cast_refuses_a_time_zone_that_would_end_the_type_name(zone: str) -> None:
    with pytest.raises(ValueError, match="Unsupported time zone"):
        col("x").cast(pa.timestamp("us", zone))


def test_cast_escapes_a_quote_in_the_time_zone() -> None:
    sql = col("x").cast(pa.timestamp("us", "it's")).to_sql()
    assert sql == """ARROW_CAST("x", 'Timestamp(Microsecond, Some("it''s"))')"""
