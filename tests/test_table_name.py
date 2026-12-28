"""Client.table() and Client.describe() with schema- and catalog-qualified names."""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pyarrow as pa
import pytest

from spicepy import Client


@pytest.fixture(name="flight")
def _flight() -> Iterator[MagicMock]:
    with (
        patch("spicepy._client._SpiceFlight") as flight_class,
        patch("spicepy._client._Cert") as cert_class,
    ):
        cert_class.return_value.tls_root_certs = b"cert"
        reader = MagicMock()
        reader.read_all.return_value = pa.table({"column_name": ["a"]})
        flight_class.return_value.query.return_value = reader
        yield flight_class.return_value


@pytest.mark.parametrize(
    ("name", "rendered"),
    [
        ("taxi_trips", '"taxi_trips"'),
        ("eth.recent_blocks", '"eth"."recent_blocks"'),
        ("spice.public.taxi_trips", '"spice"."public"."taxi_trips"'),
        ("Sales.Orders", '"Sales"."Orders"'),
        ('"my.table"', '"my.table"'),
        ('eth."recent.blocks"', '"eth"."recent.blocks"'),
        ('"a""b".t', '"a""b"."t"'),
    ],
)
def test_table_qualifies_each_part_of_the_name(
    flight: MagicMock, name: str, rendered: str
) -> None:
    del flight
    assert Client().table(name).to_sql() == f"SELECT * FROM {rendered}"


@pytest.mark.parametrize(
    "name",
    ["a.b.c.d", "a..b", ".a", "a.", 'a"b', '"a', '"a"b', '""', ""],
)
def test_table_keeps_a_name_that_is_not_a_qualified_name_as_one_identifier(
    flight: MagicMock, name: str
) -> None:
    del flight
    escaped = name.replace('"', '""')
    assert Client().table(name).to_sql() == f'SELECT * FROM "{escaped}"'


def test_describe_qualifies_each_part_of_the_name(flight: MagicMock) -> None:
    Client().describe("eth.recent_blocks")
    assert flight.query.call_args[0][0] == 'DESCRIBE "eth"."recent_blocks"'
