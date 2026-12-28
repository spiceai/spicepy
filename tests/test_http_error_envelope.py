"""A failed HTTP call reports the runtime's explanation, not its JSON envelope.

The runtime answers a rejected ``/v1/search`` with ``{"error": "..."}`` and a
rejected dataset refresh with ``{"message": "..."}``:
https://github.com/spiceai/spiceai/blob/trunk/crates/runtime-http/src/v1/search.rs
https://github.com/spiceai/spiceai/blob/trunk/crates/runtime-http/src/v1/datasets.rs
"""

from __future__ import annotations

import pytest

from spicepy import Client
from spicepy.error import SpiceAIError

NO_SEARCHABLE_TABLES = (
    "Vector search failed: No tables with embeddings or full text search indexes "
    "are available. Ensure embeddings or full text search indexes are configured "
    "and try again."
)


@pytest.fixture(autouse=True)
def _no_env_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


def _client(httpserver) -> Client:
    return Client(http_url=httpserver.url_for("").rstrip("/"))


def test_search_error_carries_the_runtime_error_text(httpserver) -> None:
    httpserver.expect_request("/v1/search", method="POST").respond_with_json(
        {"error": NO_SEARCHABLE_TABLES}, status=400
    )

    with pytest.raises(SpiceAIError) as excinfo:
        _client(httpserver).search("tokyo")

    assert excinfo.value.message == (
        f"/v1/search failed with status 400: {NO_SEARCHABLE_TABLES}"
    )


def test_refresh_error_still_carries_the_runtime_message(httpserver) -> None:
    httpserver.expect_request(
        "/v1/datasets/taxi_trips/acceleration/refresh", method="POST"
    ).respond_with_json({"message": "Dataset taxi_trips not found"}, status=404)

    with pytest.raises(SpiceAIError) as excinfo:
        _client(httpserver).refresh_dataset("taxi_trips")

    assert excinfo.value.message == (
        "/v1/datasets/taxi_trips/acceleration/refresh failed with status 404: "
        "Dataset taxi_trips not found"
    )


def test_an_error_that_is_not_text_falls_back_to_the_body(httpserver) -> None:
    body = '{"error":{"code":"model_not_found"}}'
    httpserver.expect_request("/v1/search", method="POST").respond_with_data(
        body, status=400, content_type="application/json"
    )

    with pytest.raises(SpiceAIError) as excinfo:
        _client(httpserver).search("tokyo")

    assert excinfo.value.message == f"/v1/search failed with status 400: {body}"
