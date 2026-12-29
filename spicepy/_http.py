from collections.abc import Callable, Iterator
from dataclasses import dataclass
import datetime
import json
from pathlib import Path
import ssl
from typing import Any, Literal

from requests import Response, Session
from requests.adapters import HTTPAdapter, Retry
import requests.exceptions
from urllib3.exceptions import ConnectTimeoutError as Urllib3ConnectTimeoutError
from urllib3.exceptions import MaxRetryError
from urllib3.exceptions import SSLError as Urllib3SSLError

from .config import SPICE_USER_AGENT
from .error import (
    SpiceAIError,
    SpiceConnectionError,
    SpiceConnectTimeoutError,
    SpiceTLSError,
)


@dataclass
class RefreshOpts:
    refresh_sql: str | None = None
    refresh_mode: str | None = None
    refresh_jitter_max: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "refresh_sql": self.refresh_sql,
            "refresh_mode": self.refresh_mode,
            "refresh_jitter_max": self.refresh_jitter_max,
        }


def _causes(exc: BaseException) -> Iterator[BaseException]:
    """Yield ``exc`` and every exception wrapped under it by requests and urllib3
    (in ``args``, ``reason`` and ``__cause__``), each once.

    ``__context__`` is not followed: it holds whatever exception was being
    handled when this one was raised, which can be unrelated to this failure.
    """
    seen: set[int] = set()
    pending: list[BaseException] = [exc]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        pending.extend(arg for arg in current.args if isinstance(arg, BaseException))
        reason = getattr(current, "reason", None)
        if isinstance(reason, BaseException):
            pending.append(reason)
        if current.__cause__ is not None:
            pending.append(current.__cause__)


def _certificate_error(exc: BaseException) -> ssl.SSLCertVerificationError | None:
    """Find the certificate verification failure under the wrappers requests and
    urllib3 add, or None when the TLS error is something else (e.g. the peer
    closing the connection mid-handshake).
    """
    for current in _causes(exc):
        if isinstance(current, ssl.SSLCertVerificationError):
            return current
    return None


def _without_userinfo(url: str) -> str:
    """The URL with any ``user:password@`` removed, safe to put in an error.

    Splits on characters alone rather than with ``urlsplit``, which rejects
    some credentials that requests accepts (such as ``pa[ss]``).
    """
    scheme, sep, rest = url.partition("://")
    if not sep:
        return url
    end = min((i for i in map(rest.find, "/?#") if i >= 0), default=len(rest))
    authority = rest[:end]
    if "@" not in authority:
        return url
    return f"{scheme}://{authority.rpartition('@')[2]}{rest[end:]}"


def _failed_to_connect(exc: requests.exceptions.ConnectionError) -> bool:
    """Whether the connection itself failed (refused, unknown host, connect
    timeout), so no request reached the runtime. A connection dropped after the
    request was sent is not this: the runtime may have acted on it.

    Reads only what requests itself wraps (the urllib3 ``MaxRetryError`` and
    its ``reason``), never ``__context__``, which can hold an earlier attempt.
    """
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return True
    return any(
        isinstance(arg, MaxRetryError)
        and isinstance(arg.reason, Urllib3ConnectTimeoutError)
        for arg in exc.args
    )


def _connection_failure_reason(exc: BaseException) -> str:
    """Return the operating system's reason a connection failed ("Connection
    refused", a DNS lookup failure), or the exception's own text when no OS
    error is wrapped under it.
    """
    for current in _causes(exc):
        if isinstance(current, OSError) and current.strerror:
            return current.strerror
    return str(exc)


class _Retry(Retry):
    """Retry transient failures, but not a certificate verification failure.

    urllib3 counts an SSL error against ``total`` like any other error, so an
    untrusted certificate was retried with backoff for about a minute before
    the caller heard about it. Certificate verification is deterministic: the
    next attempt fails the same way. Other TLS errors, such as an abrupt close
    by a load balancer, can be transient and keep the normal retries.
    """

    def increment(  # type: ignore[override]  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        method=None,
        url=None,
        response=None,
        error=None,
        _pool=None,
        _stacktrace=None,
    ):
        if isinstance(error, Urllib3SSLError) and _certificate_error(error):
            raise MaxRetryError(_pool, url, error) from error
        return super().increment(method, url, response, error, _pool, _stacktrace)


READY_PATH = "/v1/ready"

# https://support.cloudflare.com/hc/en-us/articles/115003011431-Troubleshooting-Cloudflare-5XX-errors
_RETRY_STATUSES = frozenset(
    {429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 526, 527}
)


def _retry(statuses: frozenset[int], respect_retry_after: bool = True) -> _Retry:
    return _Retry(
        total=5,
        backoff_factor=2,
        # Only retry 500s on GET so we don't unintentionally mutate data
        allowed_methods=["GET"],
        status_forcelist=statuses,
        respect_retry_after_header=respect_retry_after,
    )


HttpMethod = Literal["GET", "POST", "PUT", "HEAD", "DELETE"]


def runtime_error_detail(response: Response) -> str:
    """Return the runtime's own explanation for a failed response, if it gave one.

    The runtime answers `/v1/*` errors with a JSON object carrying a
    ``message`` — ``{"message": "Dataset taxi_trips not found"}`` — or an
    ``error`` — ``{"error": "No data sources provided"}`` — and some with a bare
    text body. Each says what the caller got wrong, so each is worth keeping;
    ``requests.Response.raise_for_status`` keeps none.
    """
    try:
        payload = response.json()
    except ValueError:
        payload = None

    if isinstance(payload, dict):
        for key in ("message", "error"):
            detail = payload.get(key)
            if isinstance(detail, str) and detail.strip():
                return detail.strip()

    return (response.text or "").strip()


def raise_for_runtime_error(response: Response, path: str) -> None:
    """Raise `SpiceAIError` for a non-2xx response, carrying what the runtime said.

    Raised in place of `requests.HTTPError` so callers catch one exception type
    from this package rather than one from its HTTP dependency.
    """
    if response.ok:
        return

    detail = runtime_error_detail(response)
    raise SpiceAIError(
        f"{path} failed with status {response.status_code}"
        + (f": {detail}" if detail else "")
    )


class HttpRequests:
    def __init__(
        self,
        base_url: str,
        headers: dict[str, str],
        tls_client_certificate: str | Path | None = None,
        tls_client_key: str | Path | None = None,
        tls_root_cert: str | Path | None = None,
    ) -> None:
        base_url = base_url.strip()
        self.session = self._create_session(headers, base_url)

        # Verify the runtime against the caller's CA when one is given, else
        # against the default bundle (certifi, or REQUESTS_CA_BUNDLE). Passed on
        # each request rather than set as session.verify, which requests lets
        # REQUESTS_CA_BUNDLE override.
        self.verify: str | bool = (
            str(tls_root_cert) if tls_root_cert is not None else True
        )

        # set the user-agent header
        if "user-agent" not in self.session.headers:
            self.session.headers["user-agent"] = SPICE_USER_AGENT

        # Configure client certificate for mTLS on HTTP requests
        if tls_client_certificate is not None and tls_client_key is not None:
            self.session.cert = (str(tls_client_certificate), str(tls_client_key))

        self.base_url = base_url.rstrip("/")

    # pylint: disable=R0913
    # pylint: disable=R0917
    def send_request(
        self,
        method: HttpMethod,
        path: str,
        param: dict[str, Any] | None = None,
        headers: dict[str, Any] | None = None,
        body: str | None = None,
    ) -> Any:
        if headers is None:
            headers = {}

        headers.update(self.session.headers)

        response: Response = self._call(
            self._operation(method),
            url=f"{self.base_url}{path}",
            data=body,
            params=self.prepare_param(param.copy()) if param is not None else None,
            headers=headers,
        )
        raise_for_runtime_error(response, path)

        try:
            return response.json()
        except ValueError as exc:
            raise SpiceAIError(
                f"{path} returned a response that was not valid JSON"
            ) from exc

    def post_json(
        self, path: str, payload: dict[str, Any], accept: str | None = None
    ) -> Any:
        """POST a JSON payload and decode the JSON response.

        A failed request raises `SpiceAIError` carrying the runtime's own
        explanation.

        `accept` selects a response representation where an endpoint offers
        more than one.
        """
        response = self.post_raw(path, payload, accept)

        try:
            return response.json()
        except ValueError as exc:
            raise SpiceAIError(
                f"{path} returned a response that was not valid JSON"
            ) from exc

    def post_text(
        self, path: str, payload: dict[str, Any], accept: str | None = None
    ) -> str:
        """POST a JSON payload and return the response body as text.

        For endpoints that answer some media types with something other than
        JSON — ``/v1/nsql`` returns bare SQL for ``application/sql``.
        """
        return self.post_raw(path, payload, accept).text.strip()

    def post_raw(
        self, path: str, payload: dict[str, Any], accept: str | None = None
    ) -> Response:
        """POST a JSON payload, raising `SpiceAIError` on a non-2xx status."""
        headers = dict(self.session.headers)
        headers["Content-Type"] = "application/json"
        if accept is not None:
            headers["Accept"] = accept

        response: Response = self._call(
            self.session.post,
            url=f"{self.base_url}{path}",
            data=json.dumps(payload),
            headers=headers,
        )

        raise_for_runtime_error(response, path)

        return response

    # pylint: disable=R0913
    # pylint: disable=R0917
    def send_request_raw(
        self,
        method: HttpMethod,
        path: str,
        param: dict[str, Any] | None = None,
        headers: dict[str, Any] | None = None,
        body: str | None = None,
    ) -> Response:
        """Send a request and return the raw ``Response``.

        Unlike :meth:`send_request`, this neither raises on a non-2xx status nor
        decodes JSON. Needed for endpoints whose status code carries the meaning
        (``/v1/ready`` answers ``503`` for "not ready") or whose body is not JSON.
        """
        merged_headers = dict(headers) if headers is not None else {}
        merged_headers.update(self.session.headers)

        return self._call(
            self._operation(method),
            url=f"{self.base_url}{path}",
            data=body,
            params=self.prepare_param(param.copy()) if param is not None else None,
            headers=merged_headers,
        )

    def _call(self, operation: Callable[..., Response], url: str, **kwargs) -> Response:
        """Send one request, verifying TLS against the configured CA.

        A certificate verification failure raises `SpiceTLSError` naming the URL
        and the reason, rather than a raw ``requests`` exception. Other TLS
        errors are retried as before and re-raised unchanged. A runtime that
        cannot be reached (connection refused, unknown host, connect timeout)
        raises `SpiceConnectionError` once the retries are spent. A connection
        that drops after the request was sent, and a failure to reach a
        configured proxy, are re-raised unchanged. Error messages never
        include the ``user:password@`` part of a URL.
        """
        try:
            return operation(url=url, verify=self.verify, **kwargs)
        except requests.exceptions.SSLError as exc:
            cert_error = _certificate_error(exc)
            if cert_error is None:
                raise
            hint = (
                f"check that tls_root_cert ({self.verify}) is the CA that signed "
                "the runtime's certificate"
                if isinstance(self.verify, str)
                else "pass tls_root_cert=<path to the CA that signed the "
                "runtime's certificate>"
            )
            raise SpiceTLSError(
                f"TLS certificate verification failed for {_without_userinfo(url)}: "
                f"certificate verify failed: {cert_error.verify_message or cert_error}; "
                f"{hint}"
            ) from exc
        except requests.exceptions.ProxyError:
            raise
        except requests.exceptions.ConnectionError as exc:
            if not _failed_to_connect(exc):
                raise
            error_type = (
                SpiceConnectTimeoutError
                if isinstance(exc, requests.exceptions.ConnectTimeout)
                else SpiceConnectionError
            )
            error = error_type(
                f"could not reach the Spice runtime at {_without_userinfo(url)}: "
                f"{_connection_failure_reason(exc)}; check that the runtime is "
                f"running and that http_url ({_without_userinfo(self.base_url)}) is its "
                "HTTP address"
            )
            error.request = exc.request
            error.response = exc.response
            raise error from exc

    def prepare_param(self, params: dict[str, Any]) -> dict[str, Any]:
        for k, val in params.items():
            if isinstance(val, datetime.timedelta):
                params[k] = timedelta_to_duration_str(val)
            elif isinstance(val, datetime.datetime):
                params[k] = int(val.timestamp())
        return params

    def _operation(self, method: HttpMethod) -> Callable[..., Response]:
        if method == "GET":
            _call = self.session.get
        elif method == "POST":
            _call = self.session.post
        elif method == "PUT":
            _call = self.session.put
        elif method == "HEAD":
            _call = self.session.head
        elif method == "DELETE":
            _call = self.session.delete
        else:
            raise SpiceAIError(f"{method} is not a valid HTTP operation")
        return _call

    def _create_session(self, headers: dict[str, str], base_url: str) -> Session:
        sess = Session()
        sess.headers = headers  # type: ignore[assignment]
        sess.mount("https://", HTTPAdapter(max_retries=_retry(_RETRY_STATUSES)))
        if base_url.lower().startswith("https://"):
            # 503 from /v1/ready is the answer "not ready", not a failure to retry.
            sess.mount(
                f"{base_url.rstrip('/')}{READY_PATH}",
                HTTPAdapter(
                    max_retries=_retry(
                        _RETRY_STATUSES - {503}, respect_retry_after=False
                    )
                ),
            )
        return sess


def timedelta_to_duration_str(delta: datetime.timedelta) -> str:
    total_seconds = delta.total_seconds()

    days = delta.days
    hours, remainder = divmod(total_seconds, 3600)
    hours %= 24
    minutes, seconds = divmod(remainder, 60)

    # Build the Go-like duration string
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{int(hours)}h")
    if minutes:
        parts.append(f"{int(minutes)}m")
    if seconds:
        parts.append(f"{int(seconds)}s")

    return "".join(parts) if parts else "0s"
