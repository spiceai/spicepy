"""A parameterized query's ADBC statement is released with its reader."""

from __future__ import annotations

import gc
from unittest.mock import MagicMock

import pyarrow as pa
from pyarrow import flight
import pytest

from spicepy._client import ADBC_AVAILABLE, _ADBCClient, _stream_until_closed

pytestmark = pytest.mark.unit

TABLE = pa.table({"a": [1, 2, 3]})


class _Server(flight.FlightServerBase):
    def get_flight_info(self, context, descriptor):
        if b"CommandGetSqlInfo" in descriptor.command:
            raise NotImplementedError("no SQL info")
        endpoint = flight.FlightEndpoint(b"ticket", [])
        return flight.FlightInfo(TABLE.schema, descriptor, [endpoint], -1, -1)

    def do_get(self, context, ticket):
        return flight.RecordBatchStream(TABLE)


def test_statement_is_released_when_reader_is_dropped_unread() -> None:
    stmt = MagicMock()
    reader = _stream_until_closed(TABLE.to_reader(), stmt)

    assert reader.schema == TABLE.schema
    del reader
    gc.collect()

    stmt.close.assert_called_once()


def test_statement_is_released_once_after_the_stream_is_drained() -> None:
    stmt = MagicMock()
    reader = _stream_until_closed(TABLE.to_reader(), stmt)

    assert reader.read_all() == TABLE
    del reader
    gc.collect()

    stmt.close.assert_called_once()


@pytest.mark.skipif(not ADBC_AVAILABLE, reason="ADBC not installed")
def test_connection_closes_after_a_reader_is_dropped_unread() -> None:
    with _Server("grpc://127.0.0.1:0") as server:
        adbc = _ADBCClient(f"grpc://127.0.0.1:{server.port}")
        reader = adbc.query_with_params("SELECT a FROM t", [])

        assert reader.schema == TABLE.schema
        del reader
        gc.collect()

        adbc.close()
