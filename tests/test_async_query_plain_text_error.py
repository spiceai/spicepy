"""The async-query endpoints answer an unreadable request in bare text.

`POST /v1/queries` with a number JSON cannot hold is answered
``400 Failed to parse the request body as JSON: ...`` as text/plain. The caller
used to see only ``HTTP 400``.
"""

from unittest.mock import MagicMock

import pytest
from requests import Response

from spicepy import Client
from spicepy._async_query import QueryJob
from spicepy.error import SpiceAIError


def _text_response(status_code: int, text: str) -> Response:
    response = Response()
    response.status_code = status_code
    response._content = text.encode("utf-8")  # pylint: disable=protected-access
    response.headers["Content-Type"] = "text/plain; charset=utf-8"
    return response


def _json_response(status_code: int, text: str) -> Response:
    response = _text_response(status_code, text)
    response.headers["Content-Type"] = "application/json"
    return response


def _client(response: Response) -> Client:
    client = object.__new__(Client)
    client.http = MagicMock()
    client.http.send_request_raw.return_value = response
    return client


PARSE_ERROR = (
    "Failed to parse the request body as JSON: parameters[0]: number out of "
    "range at line 1 column 37"
)


class TestPlainTextErrorBody:
    def test_submit_keeps_the_runtime_text(self) -> None:
        client = _client(_text_response(400, PARSE_ERROR))

        with pytest.raises(SpiceAIError) as excinfo:
            client.query_with_params("SELECT $1", [10**400])

        assert f"Failed to submit async query: HTTP 400: {PARSE_ERROR}" in str(
            excinfo.value
        )

    def test_status_keeps_the_runtime_text(self) -> None:
        job = QueryJob(_client(_text_response(502, "Bad Gateway")), "job-1", "RUNNING")

        with pytest.raises(SpiceAIError, match="HTTP 502: Bad Gateway"):
            job.status()

    def test_cancel_keeps_the_runtime_text(self) -> None:
        job = QueryJob(_client(_text_response(401, "Unauthorized")), "job-1", "RUNNING")

        with pytest.raises(SpiceAIError, match="HTTP 401: Unauthorized"):
            job.cancel()

    def test_list_keeps_the_runtime_text(self) -> None:
        client = _client(_text_response(401, "Unauthorized\n"))

        with pytest.raises(SpiceAIError) as excinfo:
            client.list_queries()

        assert str(excinfo.value).endswith(
            "Failed to list async queries: HTTP 401: Unauthorized"
        )

    def test_line_breaks_become_spaces(self) -> None:
        client = _client(
            _text_response(502, "<html>\r\n  <h1>Bad Gateway</h1>\n</html>")
        )

        with pytest.raises(SpiceAIError) as excinfo:
            client.query("SELECT 1")

        assert str(excinfo.value).endswith(
            "HTTP 502: <html> <h1>Bad Gateway</h1> </html>"
        )

    def test_long_text_is_cut(self) -> None:
        client = _client(_text_response(502, "x" * 5000))

        with pytest.raises(SpiceAIError) as excinfo:
            client.query("SELECT 1")

        assert str(excinfo.value).endswith("HTTP 502: " + "x" * 500 + "...")


class TestOtherBodiesAreUnchanged:
    def test_json_error_is_shown_alone(self) -> None:
        client = _client(_json_response(503, '{"error": "cluster mode required"}'))

        with pytest.raises(SpiceAIError) as excinfo:
            client.query("SELECT 1")

        assert str(excinfo.value).endswith(
            "Failed to submit async query: cluster mode required"
        )

    def test_empty_body_is_the_status(self) -> None:
        client = _client(_text_response(404, ""))

        with pytest.raises(SpiceAIError) as excinfo:
            client.query("SELECT 1")

        assert str(excinfo.value).endswith("Failed to submit async query: HTTP 404")

    def test_json_without_an_error_text_is_the_status(self) -> None:
        client = _client(_json_response(500, '{"error": {"code": 1}}'))

        with pytest.raises(SpiceAIError) as excinfo:
            client.query("SELECT 1")

        assert str(excinfo.value).endswith("Failed to submit async query: HTTP 500")

    def test_control_characters_are_dropped(self) -> None:
        body = "bad\x1b[31m gateway\x00\x07\u202e here"
        client = _client(_text_response(502, body))

        with pytest.raises(SpiceAIError) as excinfo:
            client.query("SELECT 1")

        assert str(excinfo.value).endswith("HTTP 502: bad [31m gateway here")
