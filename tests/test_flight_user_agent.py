"""The user agent a Flight server receives from the client."""

from __future__ import annotations

import pyarrow as pa
from pyarrow import flight
import pytest

from spicepy import Client, config

pytestmark = pytest.mark.unit


class _RecordUserAgent(flight.ServerMiddlewareFactory):
    def __init__(self) -> None:
        self.seen: list[tuple[str, str]] = []

    def start_call(self, info, headers):
        for value in headers.get("user-agent", [""]):
            self.seen.append((info.method.name, value))


class _Server(flight.FlightServerBase):
    def get_flight_info(self, context, descriptor):
        endpoint = flight.FlightEndpoint(b"ticket", [])
        return flight.FlightInfo(
            pa.schema([("x", pa.int64())]), descriptor, [endpoint], 1, -1
        )

    def do_get(self, context, ticket):
        return flight.RecordBatchStream(pa.table({"x": [1]}))


@pytest.mark.parametrize(
    ("user_agent", "expected"),
    [
        (None, config.SPICE_USER_AGENT),
        ("my-app/1.0", f"my-app/1.0 {config.SPICE_USER_AGENT}"),
    ],
)
def test_sql_sends_user_agent(user_agent: str | None, expected: str) -> None:
    recorder = _RecordUserAgent()
    with _Server("grpc://127.0.0.1:0", middleware={"record": recorder}) as server:
        client = Client(
            flight_url=f"grpc://127.0.0.1:{server.port}",
            http_url="http://127.0.0.1:1",
            user_agent=user_agent,
        )
        assert client.sql("SELECT 1").read_all().to_pydict() == {"x": [1]}

    assert [method for method, _ in recorder.seen] == ["GET_FLIGHT_INFO", "DO_GET"]
    for method, value in recorder.seen:
        assert expected in value, f"{method}: user-agent = {value!r}"
