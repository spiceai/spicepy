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
    (pa.time32("ms"), "TIME"),
    (pa.time64("us"), "TIME"),
]


@pytest.mark.parametrize(("arrow_type", "sql_type"), CASES, ids=str)
def test_cast_renders_a_sql_type_name(arrow_type: pa.DataType, sql_type: str) -> None:
    assert col("x").cast(arrow_type).to_sql() == f'CAST("x" AS {sql_type})'


@pytest.mark.parametrize(("arrow_type", "sql_type"), CASES, ids=str)
def test_try_cast_renders_a_sql_type_name(
    arrow_type: pa.DataType, sql_type: str
) -> None:
    assert col("x").try_cast(arrow_type).to_sql() == f'TRY_CAST("x" AS {sql_type})'
