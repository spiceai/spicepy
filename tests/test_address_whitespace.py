"""White space around the Flight and HTTP addresses is ignored."""

from __future__ import annotations

from collections.abc import Iterator
import threading

import pyarrow as pa
from pyarrow import flight
import pytest

from spicepy import Client


class _OneRowServer(flight.FlightServerBase):
    def get_flight_info(self, context, descriptor):
        endpoint = flight.FlightEndpoint(b"ticket", [])
        return flight.FlightInfo(
            pa.schema([("x", pa.int64())]), descriptor, [endpoint], 1, -1
        )

    def do_get(self, context, ticket):
        return flight.RecordBatchStream(pa.table({"x": [1]}))


@pytest.fixture(name="flight_address")
def _flight_address() -> Iterator[str]:
    server = _OneRowServer("grpc://127.0.0.1:0")
    thread = threading.Thread(target=server.serve, daemon=True)
    thread.start()
    try:
        yield f"grpc://127.0.0.1:{server.port}"
    finally:
        server.shutdown()
        thread.join(timeout=5)


@pytest.mark.parametrize("around", ["{}\n", "{}\r\n", "{} ", "{}\t", " {}", "\n{} \n"])
def test_flight_query_runs_with_white_space_around_the_flight_url(
    flight_address: str, around: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SPICE_API_KEY", raising=False)
    client = Client(
        flight_url=around.format(flight_address), http_url="http://127.0.0.1:1\n"
    )

    assert client.sql("SELECT 1").read_all().to_pydict() == {"x": [1]}
    assert client._flight_url == flight_address  # pylint: disable=protected-access
    assert client.http.base_url == "http://127.0.0.1:1"
