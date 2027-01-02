"""Client.write_json() writes lines that any JSON parser reads."""

from __future__ import annotations

from collections.abc import Iterator
import datetime
from decimal import Decimal
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pyarrow as pa
import pytest

from spicepy import Client

NAN = float("nan")
INF = float("inf")


@pytest.fixture(name="flight")
def _flight() -> Iterator[MagicMock]:
    with (
        patch("spicepy._client._SpiceFlight") as flight_class,
        patch("spicepy._client._Cert") as cert_class,
    ):
        cert_class.return_value.tls_root_certs = b"cert"
        yield flight_class.return_value


def _reject_constant(token: str) -> Any:
    # https://www.rfc-editor.org/rfc/rfc8259#section-6
    raise ValueError(f"{token} is not JSON")


def _write(flight: MagicMock, table: pa.Table, path: Path) -> list[Any]:
    flight.query.return_value.read_all.return_value = table
    Client().write_json("SELECT * FROM t", str(path))
    lines = path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line, parse_constant=_reject_constant) for line in lines]


@pytest.mark.parametrize(
    ("column", "written"),
    [
        (pa.array([NAN, 1.5]), [None, 1.5]),
        (pa.array([INF, -INF]), [None, None]),
        (pa.array([NAN, 0.5], pa.float32()), [None, 0.5]),
        (pa.array([NAN, INF], pa.float16()), [None, None]),
        (pa.array([[NAN, 2.0], [-INF]]), [[None, 2.0], [None]]),
        (
            pa.array([{"x": NAN, "y": 1}, {"x": 2.5, "y": 2}]),
            [{"x": None, "y": 1}, {"x": 2.5, "y": 2}],
        ),
        (pa.array([[{"x": [INF]}]]), [[{"x": [None]}]]),
        (
            pa.array([[("k", NAN)]], pa.map_(pa.string(), pa.float64())),
            [[["k", None]]],
        ),
    ],
)
def test_write_json_writes_a_non_finite_float_as_null(
    flight: MagicMock, tmp_path: Path, column: pa.Array, written: list[Any]
) -> None:
    rows = _write(flight, pa.table({"v": column}), tmp_path / "out.ndjson")
    assert rows == [{"v": value} for value in written]


def test_write_json_keeps_every_other_value_as_it_was(
    flight: MagicMock, tmp_path: Path
) -> None:
    table = pa.table(
        {
            "i": [1, None],
            "f": [1.5, -0.0],
            "s": ["é", "NaN"],
            "d": [datetime.date(2024, 2, 29), None],
            "n": [Decimal("1.50"), Decimal("-2.25")],
            "l": [[1.0, None], []],
        }
    )
    rows = _write(flight, table, tmp_path / "out.ndjson")
    assert rows == [
        {"i": 1, "f": 1.5, "s": "é", "d": "2024-02-29", "n": "1.50", "l": [1.0, None]},
        {"i": None, "f": -0.0, "s": "NaN", "d": None, "n": "-2.25", "l": []},
    ]
