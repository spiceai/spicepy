from collections.abc import Iterator
import json
import math
import os
from pathlib import Path
import platform
import threading
import time
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote, urlsplit
import uuid

import certifi
import pyarrow as pa

if TYPE_CHECKING:
    import pandas as pd
    import polars as pl

    from ._async_query import ListQueriesResult, QueryJob
    from ._dataframe import SpiceDataFrame

# pylint: disable=E0611
from pyarrow._flight import (
    FlightCallOptions,
    FlightClient,
    Ticket,
)

from . import config
from ._active_query import ActiveQuery
from ._http import HttpRequests, RefreshOpts
from ._nsql import (
    NSQL_JSON_MEDIA_TYPE,
    NSQL_PATH,
    NSQL_SQL_MEDIA_TYPE,
    NsqlResult,
    build_nsql_body,
)
from ._search import SEARCH_PATH, SearchResult, build_search_body
from ._status import ConnectionDetails
from .error import SpiceAIError
from .params import param_array


def is_macos_arm64() -> bool:
    return (
        platform.platform().lower().startswith("macos")
        and platform.machine() == "arm64"
    )


try:
    from pyarrow import flight
except (ImportError, ModuleNotFoundError) as error:
    if is_macos_arm64():
        raise ImportError(
            "Failed to import pyarrow. Detected Apple M1 system."
            " Installation of pyarrow on Apple M1 systems requires additional steps."
            " See https://docs.spice.ai/sdks/python-sdk#m1-macs."
        ) from error
    raise error from error

try:
    import adbc_driver_flightsql.dbapi
    import adbc_driver_manager

    ADBC_AVAILABLE = True
except (ImportError, ModuleNotFoundError):
    adbc_driver_flightsql = None  # type: ignore
    adbc_driver_manager = None  # type: ignore
    ADBC_AVAILABLE = False

DEFAULT_QUERY_TIMEOUT_SECS = 10 * 60

# FlightSQL ADBC driver option that sends a fixed ``authorization`` header on
# every call instead of doing a Basic-auth handshake.
_ADBC_AUTHORIZATION_HEADER = "adbc.flight.sql.authorization_header"
_ADBC_TLS_ROOT_CERTS = "adbc.flight.sql.client_option.tls_root_certs"
_ADBC_MTLS_CERT_CHAIN = "adbc.flight.sql.client_option.mtls_cert_chain"
_ADBC_MTLS_PRIVATE_KEY = "adbc.flight.sql.client_option.mtls_private_key"


def _cloud_app_id(api_key: str | None) -> str | None:
    """Return the app ID of a Spice Cloud key (``<appId>|<secret>``), else None.

    Only a well-formed key with exactly one ``|`` and non-empty parts on both
    sides counts as a Cloud key. Anything else is a plain key, as configured on
    a Spice OSS runtime with ``runtime.auth.api-key``.
    """
    if not api_key:
        return None
    app_id, sep, secret = api_key.partition("|")
    if not sep or not app_id or not secret or "|" in secret:
        return None
    return app_id


def _is_cloud_address(url: str | None) -> bool:
    """Report whether a Flight URL points at Spice Cloud (a ``spiceai.io`` host).

    Only the host decides. ``SPICE_FLIGHT_URL`` is a general endpoint override
    that may point at an OSS runtime, so matching it would send that runtime
    the Basic handshake it rejects.
    """
    if not url:
        return False
    try:
        host = urlsplit(url if "://" in url else f"//{url}").hostname or ""
    except ValueError:
        return False
    host = host.lower().rstrip(".")
    return host == "spiceai.io" or host.endswith(".spiceai.io")


def _use_bearer_auth(api_key: str | None, url: str | None) -> bool:
    """Report whether ``api_key`` is sent as ``Authorization: Bearer <key>``.

    Spice OSS runtimes secured with an API key accept only the Bearer form and
    reject the Flight Basic-auth handshake with "Invalid handshake request".
    Only a Cloud key (``<appId>|<secret>``) sent to a Spice Cloud address keeps
    the Basic handshake. This matches gospice, spice-java, and spice-dotnet.
    """
    if not api_key:
        return False
    return _cloud_app_id(api_key) is None or not _is_cloud_address(url)


class _StatementBatches:
    """Iterate an ADBC result stream, closing its statement afterwards.

    The statement is closed once: when the stream is exhausted or fails, or
    when this iterator is garbage collected, read from or not.
    """

    def __init__(self, reader: pa.RecordBatchReader, stmt: Any) -> None:
        self._reader: pa.RecordBatchReader | None = reader
        self._stmt = stmt
        self._batches = iter(reader)

    def __iter__(self) -> "_StatementBatches":
        return self

    def __next__(self) -> pa.RecordBatch:
        try:
            return next(self._batches)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        reader, stmt = self._reader, self._stmt
        self._reader = self._stmt = None
        if reader is None:
            return
        try:
            reader.close()
        finally:
            stmt.close()

    def __del__(self) -> None:
        self.close()


def _stream_until_closed(
    reader: pa.RecordBatchReader,
    stmt: Any,
) -> pa.RecordBatchReader:
    """Return a reader that streams ``reader`` and closes ``stmt`` when done.

    The ADBC statement owns the result stream, so it must stay open for as long
    as the caller is reading. It is released when the stream is exhausted, or
    when the returned reader is garbage collected.
    """
    return pa.RecordBatchReader.from_batches(
        reader.schema, _StatementBatches(reader, stmt)
    )


class _ADBCClient:
    """ADBC client for parameterized queries using FlightSQL."""

    def __init__(
        self,
        uri: str,
        api_key: str | None = None,
        user_agent: str | None = None,
        tls_root_certs: bytes | None = None,
        tls_client_certificate: str | Path | None = None,
        tls_client_key: str | Path | None = None,
    ):  # pylint: disable=too-many-arguments,too-many-positional-arguments
        if not ADBC_AVAILABLE:
            raise ImportError(
                "ADBC driver is not available. Install it with: pip install adbc-driver-flightsql adbc-driver-manager"
            )

        self._uri = uri
        self._api_key = api_key
        self._user_agent = user_agent
        self._tls_root_certs = tls_root_certs
        self._tls_client_certificate = tls_client_certificate
        self._tls_client_key = tls_client_key
        self._db: Any = None
        self._conn: Any = None
        self._init_connection()

    def _init_connection(self):
        """Initialize the ADBC connection."""
        # Build user agent string
        ua_string = config.SPICE_USER_AGENT
        if self._user_agent:
            ua_string = f"{self._user_agent} {ua_string}"

        # ADBC database options (passed to db_kwargs)
        db_kwargs: dict[str, str] = {}

        # Add user agent header
        db_kwargs["adbc.flight.sql.rpc.call_header.user-agent"] = ua_string

        # Add authentication if API key provided. OSS runtimes accept only a
        # Bearer header; the Basic handshake is kept for Cloud keys to Cloud.
        if _use_bearer_auth(self._api_key, self._uri):
            db_kwargs[_ADBC_AUTHORIZATION_HEADER] = f"Bearer {self._api_key}"
        elif self._api_key:
            db_kwargs[adbc_driver_manager.DatabaseOptions.USERNAME.value] = ""
            db_kwargs[adbc_driver_manager.DatabaseOptions.PASSWORD.value] = (
                self._api_key
            )

        # The same CA and client certificate as the Flight and HTTP paths. With
        # no CA given, the Go driver keeps verifying against the system roots.
        if self._tls_root_certs is not None:
            db_kwargs[_ADBC_TLS_ROOT_CERTS] = self._tls_root_certs.decode()
        if (
            self._tls_client_certificate is not None
            and self._tls_client_key is not None
        ):
            db_kwargs[_ADBC_MTLS_CERT_CHAIN] = Path(
                self._tls_client_certificate
            ).read_text(encoding="utf-8")
            db_kwargs[_ADBC_MTLS_PRIVATE_KEY] = Path(self._tls_client_key).read_text(
                encoding="utf-8"
            )

        # Create low-level database and connection (avoids dbapi autocommit warning)
        self._db = adbc_driver_flightsql.connect(self._uri, db_kwargs=db_kwargs)
        self._conn = adbc_driver_manager.AdbcConnection(self._db)

    def _create_param_batch(
        self,
        params: list[Any],
    ) -> pa.RecordBatch:
        """Create a parameter record batch for binding to a prepared statement.

        Args:
            params: List of parameter values. Each can be:
                - A plain Python value (int, str, float, etc.) - type will be inferred
                - A tuple of (value, pyarrow.DataType) for explicit type control

        Returns:
            Arrow RecordBatch containing the parameter values
        """
        param_arrays = []
        for param in params:
            # Check if param is a tuple of (value, arrow_type)
            if (
                isinstance(param, tuple)
                and len(param) == 2
                and isinstance(param[1], pa.DataType)
            ):
                value, arrow_type = param
                param_arrays.append(pa.array([value], type=arrow_type))
            else:
                param_arrays.append(param_array(param))

        # Create parameter schema with positional field names ($1, $2, etc.)
        param_fields = [
            pa.field(f"${i + 1}", array.type) for i, array in enumerate(param_arrays)
        ]
        param_schema = pa.schema(param_fields)

        return pa.record_batch(param_arrays, schema=param_schema)

    def query_with_params(
        self,
        sql: str,
        params: list[Any],
    ) -> pa.RecordBatchReader:
        """Execute a parameterized SQL query using prepared statements.

        Args:
            sql: SQL query with positional placeholders ($1, $2, etc.)
            params: List of parameter values. Each can be:
                - A plain Python value (int, str, float, etc.) - type will be inferred
                - A tuple of (value, pyarrow.DataType) for explicit type control

        Returns:
            Arrow RecordBatchReader that streams query results. Batches are
            fetched from the server as they are consumed, so the full result
            is never held in memory unless the caller materializes it.
        """
        # Create a new statement
        stmt = adbc_driver_manager.AdbcStatement(self._conn)

        try:
            # Set the SQL query
            stmt.set_sql_query(sql)

            if params:
                # Prepare the statement for parameterized execution
                stmt.prepare()

                # Create parameter batch and bind
                param_batch = self._create_param_batch(params)

                # Bind parameters
                stmt.bind(param_batch)

            # Execute and get results
            handle, _ = stmt.execute_query()
            reader = pa.RecordBatchReader.from_stream(handle)
        except BaseException:
            stmt.close()
            raise

        # The statement has to outlive the result stream, so it is closed once
        # the stream is drained (or when the caller closes/abandons the reader)
        # instead of here. Closing it up front would force the whole result to
        # be buffered before this call could return.
        return _stream_until_closed(reader, stmt)

    def close(self):
        """Close the ADBC connection."""
        if self._conn:
            self._conn.close()
            self._conn = None
        if self._db:
            self._db.close()
            self._db = None


class _Cert:
    def __init__(
        self,
        tls_root_cert,
    ):
        if tls_root_cert is not None:
            tls_root_cert = (
                tls_root_cert
                if isinstance(tls_root_cert, Path)
                else Path(tls_root_cert)
            )
        else:
            tls_root_cert = Path(certifi.where())

        self.tls_root_certs = self.read_cert(tls_root_cert)

    def read_cert(self, tls_root_cert):
        with open(tls_root_cert, "rb") as cert_file:
            return cert_file.read()


class _SpiceFlight:
    @staticmethod
    def _user_agent(custom_user_agent=None):
        # headers kwargs claim to support Tuple[str, str], but it's actually Tuple[bytes, bytes]
        # Open issue in Arrow: https://github.com/apache/arrow/issues/35288

        # Prepend the custom user agent (if provided) to the default user agent
        if custom_user_agent:
            return (
                str.encode("user-agent"),
                str.encode(f"{custom_user_agent} {config.SPICE_USER_AGENT}"),
            )
        return (str.encode("user-agent"), str.encode(config.SPICE_USER_AGENT))

    def __init__(
        self,
        grpc: str,
        api_key: str,
        tls_root_certs,
        user_agent=None,
        tls_client_certificate: str | Path | None = None,
        tls_client_key: str | Path | None = None,
    ):
        connect_kwargs = {"tls_root_certs": tls_root_certs}
        if tls_client_certificate is not None and tls_client_key is not None:
            cert_path = (
                tls_client_certificate
                if isinstance(tls_client_certificate, Path)
                else Path(tls_client_certificate)
            )
            key_path = (
                tls_client_key
                if isinstance(tls_client_key, Path)
                else Path(tls_client_key)
            )
            with open(cert_path, "rb") as f:
                connect_kwargs["cert_chain"] = f.read()
            with open(key_path, "rb") as f:
                connect_kwargs["private_key"] = f.read()
        # Kept so re-authentication doesn't drop the caller's user agent.
        self._user_agent_header = _SpiceFlight._user_agent(user_agent)
        # gRPC drops a user-agent call header and sends its own, so the user
        # agent reaches the server only as a channel option.
        connect_kwargs["generic_options"] = [
            ("grpc.primary_user_agent", self._user_agent_header[1].decode())
        ]
        self._flight_client = flight.connect(grpc, **connect_kwargs)
        self._api_key = api_key
        self._bearer_auth = _use_bearer_auth(api_key, grpc)
        self.headers = [self._user_agent_header]
        self._flight_options = flight.FlightCallOptions(
            headers=self.headers, timeout=DEFAULT_QUERY_TIMEOUT_SECS
        )
        self._authenticate()

    def _authenticate(self, timeout: float = DEFAULT_QUERY_TIMEOUT_SECS):
        if self._api_key and self._bearer_auth:
            # The key itself is the credential: no handshake, no session.
            self.headers = [
                (b"authorization", f"Bearer {self._api_key}".encode()),
                self._user_agent_header,
            ]
        elif self._api_key:
            # Bound the handshake, so renewing a session mid-query can't
            # outlast that query's timeout.
            handshake_options = flight.FlightCallOptions(
                headers=[self._user_agent_header], timeout=timeout
            )
            self.headers = [
                self._flight_client.authenticate_basic_token(
                    "", self._api_key, handshake_options
                ),
                self._user_agent_header,
            ]
        else:
            self.headers = [self._user_agent_header]
        self._flight_options = flight.FlightCallOptions(
            headers=self.headers, timeout=DEFAULT_QUERY_TIMEOUT_SECS
        )

    def _call_options(self, timeout: float) -> flight.FlightCallOptions:
        """Build call options for one query.

        A per-call ``timeout`` must not leak into later queries, so it is never
        stored on the client.
        """
        if timeout == DEFAULT_QUERY_TIMEOUT_SECS:
            return self._flight_options
        return flight.FlightCallOptions(headers=self.headers, timeout=timeout)

    def _can_reauthenticate(self) -> bool:
        # Only a Basic-handshake session token can expire and be renewed. A
        # rejected Bearer key would just be resent unchanged, so it's final.
        return bool(self._api_key) and not self._bearer_auth

    def _with_reauth(self, call, timeout: int, deadline: float):
        """Run a Flight call, renewing an expired Basic session once.

        ``call`` takes the seconds left before ``deadline`` and builds its call
        options from them, so a retry uses the new session token and the
        renewal and retry together stay within the query's timeout.
        """

        def remaining() -> float:
            left = deadline - time.monotonic()
            if left <= 0:
                raise flight.FlightTimedOutError("Query deadline exceeded")
            return left

        try:
            try:
                return call(remaining())
            except flight.FlightUnauthenticatedError:
                if not self._can_reauthenticate():
                    raise
                self._authenticate(remaining())
                return call(remaining())
        except flight.FlightTimedOutError as exc:
            raise TimeoutError(
                f"Query timed out and was canceled after {timeout} seconds."
            ) from exc

    def query(self, query: str, **kwargs) -> flight.FlightStreamReader:
        timeout = kwargs.get("timeout")

        if timeout is not None and (
            not isinstance(timeout, int) or isinstance(timeout, bool) or timeout <= 0
        ):
            raise ValueError("Timeout must be a positive integer")
        effective_timeout = DEFAULT_QUERY_TIMEOUT_SECS if timeout is None else timeout

        deadline = time.monotonic() + effective_timeout
        descriptor = flight.FlightDescriptor.for_command(query)
        flight_info = self._with_reauth(
            lambda left: self._flight_client.get_flight_info(
                descriptor, self._call_options(left)
            ),
            effective_timeout,
            deadline,
        )

        # A well-behaved server always returns at least one endpoint to read
        # results from. Check rather than index blindly, so a server that
        # returns none produces a SpiceAIError instead of a bare IndexError.
        if not flight_info.endpoints:
            raise SpiceAIError(
                "The query returned no Flight endpoint to read results from."
            )
        ticket = flight_info.endpoints[0].ticket

        # The whole query, including any session renewal and retry, stays
        # within the caller's timeout.
        reader = self._with_reauth(
            lambda left: self._threaded_flight_do_get(ticket, self._call_options(left)),
            effective_timeout,
            deadline,
        )
        return reader

    def _threaded_flight_do_get(
        self, ticket: Ticket, flight_options: FlightCallOptions | None = None
    ):
        thread = _ArrowFlightCallThread(
            ticket=ticket,
            flight_options=(
                self._flight_options if flight_options is None else flight_options
            ),
            flight_client=self._flight_client,
        )
        thread.start()
        while thread.is_alive():
            thread.join(1)

        return thread.reader


class Client:
    # pylint: disable=R0917
    def __init__(
        self,
        api_key: str | None = None,
        flight_url: str = config.DEFAULT_LOCAL_FLIGHT_URL,
        http_url: str = config.DEFAULT_LOCAL_HTTP_URL,
        tls_root_cert: str | Path | None = None,
        user_agent: str | None = None,
        tls_client_certificate: str | Path | None = None,
        tls_client_key: str | Path | None = None,
    ):  # pylint: disable=R0913
        # Validate that client cert and key are either both set or both unset
        has_cert = tls_client_certificate is not None
        has_key = tls_client_key is not None
        if has_cert != has_key:
            missing = "tls_client_key" if has_cert else "tls_client_certificate"
            raise ValueError(
                f"Both tls_client_certificate and tls_client_key must be "
                f"provided together for mTLS. {missing} is missing."
            )

        self.api_key = api_key
        flight_url = flight_url.strip()
        tls_root_certs = _Cert(tls_root_cert).tls_root_certs
        # Only a CA the caller chose is forwarded to ADBC and HTTP; without one
        # they keep their own defaults (system roots, certifi/REQUESTS_CA_BUNDLE).
        self._tls_root_certs = tls_root_certs if tls_root_cert is not None else None
        self._tls_client_certificate = tls_client_certificate
        self._tls_client_key = tls_client_key
        # Same key resolution (argument, then SPICE_API_KEY) as the ADBC and
        # HTTP paths, so plain Flight queries don't go out unauthenticated.
        self._flight = _SpiceFlight(
            flight_url,
            self._api_key(),
            tls_root_certs,
            user_agent,
            tls_client_certificate=tls_client_certificate,
            tls_client_key=tls_client_key,
        )

        self._flight_url = flight_url
        self._user_agent = user_agent
        self._adbc_client: _ADBCClient | None = None
        self.http = HttpRequests(
            http_url,
            self._headers(user_agent),
            tls_client_certificate=tls_client_certificate,
            tls_client_key=tls_client_key,
            tls_root_cert=tls_root_cert,
        )

    def _headers(self, user_agent=None) -> dict[str, str]:
        headers = {
            "X-API-Key": self._api_key(),
            "Accept": "application/json",
        }
        if user_agent is not None:
            headers["user-agent"] = user_agent
        else:
            headers["user-agent"] = config.SPICE_USER_AGENT
        return headers

    def _api_key(self) -> str:
        key = self.api_key
        if key is None:
            key = os.environ.get("SPICE_API_KEY")
        return key or ""

    def _get_adbc_uri(self) -> str:
        """Convert the Flight URL to an ADBC-compatible URI."""
        # ADBC FlightSQL driver uses the same URI format as Arrow Flight
        return self._flight_url

    def _ensure_adbc_client(self) -> _ADBCClient:
        """Lazily initialize the ADBC client."""
        if self._adbc_client is None:
            self._adbc_client = _ADBCClient(
                uri=self._get_adbc_uri(),
                api_key=self._api_key(),
                user_agent=self._user_agent,
                tls_root_certs=self._tls_root_certs,
                tls_client_certificate=self._tls_client_certificate,
                tls_client_key=self._tls_client_key,
            )
        return self._adbc_client

    def sql(self, query: str, **kwargs) -> flight.FlightStreamReader:
        """Execute a SQL query against Spice, synchronously.

        Args:
            query: SQL query string
            **kwargs: Additional options including:
                - timeout: Query timeout in seconds

        Returns:
            FlightStreamReader with query results
        """
        return self._flight.query(query, **kwargs)

    def sql_with_params(
        self,
        sql: str,
        params: list[Any],
    ) -> pa.RecordBatchReader:
        """Execute a parameterized SQL query using ADBC, synchronously.

        This method is recommended for queries with user input to prevent SQL injection.
        Parameters should use positional placeholders ($1, $2, etc.) in the SQL query.

        Parameters can be:
        - Simple Python values (int, str, float, bool, etc.) - type will be inferred
        - Tuples of (value, pyarrow.DataType) for explicit type control

        Example:
            # With automatic type inference
            reader = client.sql_with_params(
                "SELECT * FROM table WHERE id = $1 AND name = $2",
                [123, "test"]
            )

            # With explicit PyArrow types
            import pyarrow as pa
            reader = client.sql_with_params(
                "SELECT * FROM table WHERE id = $1 AND amount = $2",
                [(123, pa.int32()), (99.99, pa.float64())]
            )

        Args:
            sql: SQL query with positional placeholders ($1, $2, etc.)
            params: List of parameter values (plain values or (value, pa.DataType) tuples)

        Returns:
            Arrow RecordBatchReader with query results

        Raises:
            ImportError: If ADBC driver is not installed
            TypeError: If a parameter type is not supported
            ValueError: If params is None
        """
        if params is None:
            raise ValueError(
                "params must be a list, not None. Use [] for queries without parameters."
            )
        adbc = self._ensure_adbc_client()
        return adbc.query_with_params(sql, params)

    def query(self, query: str, **kwargs: Any) -> "QueryJob":
        """Submit a SQL query for asynchronous execution.

        Unlike :meth:`sql`, this does not stream results back directly. Instead
        the runtime queues the query and returns immediately with a
        :class:`~spicepy._async_query.QueryJob` handle used to poll status and
        fetch results once it completes. Requires the runtime to be running in
        distributed/scheduler mode (``spiced --role scheduler`` with
        ``runtime.scheduler.state_location`` configured), and requires
        ``http_url`` to be configured on this client.

        Use :meth:`sql` for the synchronous, streaming behavior this method had
        before v4.0.0.

        Example:
            job = client.query("SELECT * FROM large_table")
            job.wait()
            result = job.results()
            for row in result:
                print(row)

        Args:
            query: SQL query string.
            **kwargs: Reserved for future use.

        Returns:
            A :class:`~spicepy._async_query.QueryJob` handle.

        Raises:
            ValueError: If ``query`` is empty.
            SpiceAIError: If the runtime rejects the request or is unreachable.
        """
        del kwargs
        from ._async_query import submit_query

        return submit_query(self, query, parameters=None)

    def query_with_params(
        self,
        sql: str,
        params: list[Any],
    ) -> "QueryJob":
        """Submit a parameterized SQL query for asynchronous execution.

        See :meth:`query` for the async job lifecycle. Use :meth:`sql_with_params`
        for the synchronous, streaming behavior this method had before v4.0.0.

        Args:
            sql: SQL query with positional placeholders ($1, $2, etc.)
            params: List of parameter values. Unlike :meth:`sql_with_params`, these
                must be JSON-encodable values (str, int, float, bool, None, or
                nested lists/dicts of those) — the ``(value, pa.DataType)`` tuple
                form is not supported here, since the runtime binds these over
                HTTP as plain JSON, not Arrow.

        Returns:
            A :class:`~spicepy._async_query.QueryJob` handle.

        Raises:
            ValueError: If ``params`` is ``None``.
            SpiceAIError: If the runtime rejects the request or is unreachable.
        """
        if params is None:
            raise ValueError(
                "params must be a list, not None. Use [] for queries without parameters."
            )
        from ._async_query import submit_query

        return submit_query(self, sql, parameters=params)

    def _read_table(
        self,
        sql: str,
        params: list[Any] | None,
        timeout: int | None,
    ) -> pa.Table:
        if params is not None:
            return self.sql_with_params(sql, params).read_all()
        kwargs: dict[str, Any] = {}
        if timeout is not None:
            kwargs["timeout"] = timeout
        return self.sql(sql, **kwargs).read_all()

    def query_arrow(
        self,
        sql: str,
        *,
        params: list[Any] | None = None,
        timeout: int | None = None,
    ) -> pa.Table:
        """Execute a SQL query and return results as a PyArrow Table.

        Args:
            sql: SQL query string. Use $1, $2, ... placeholders if passing params.
            params: Optional list of parameter values. When provided, the query is
                executed via ADBC FlightSQL with prepared statements. See
                :meth:`sql_with_params` for parameter format.
            timeout: Optional query timeout in seconds (ignored when params is set).

        Returns:
            Arrow Table with all query results materialized in memory.
        """
        return self._read_table(sql, params, timeout)

    def query_pandas(
        self,
        sql: str,
        *,
        params: list[Any] | None = None,
        timeout: int | None = None,
    ) -> "pd.DataFrame":
        """Execute a SQL query and return results as a pandas DataFrame.

        See :meth:`query_arrow` for argument semantics.
        """
        return cast("pd.DataFrame", self._read_table(sql, params, timeout).to_pandas())

    def query_polars(
        self,
        sql: str,
        *,
        params: list[Any] | None = None,
        timeout: int | None = None,
    ) -> "pl.DataFrame":
        """Execute a SQL query and return results as a polars DataFrame.

        Requires the optional ``polars`` dependency:
        ``pip install spicepy[polars]``.

        See :meth:`query_arrow` for argument semantics.
        """
        try:
            import polars as pl
        except ImportError as exc:
            raise ImportError(
                "polars is not installed. Install it with: pip install spicepy[polars]"
            ) from exc
        return cast(
            "pl.DataFrame", pl.from_arrow(self._read_table(sql, params, timeout))
        )

    def query_pylist(
        self,
        sql: str,
        *,
        params: list[Any] | None = None,
        timeout: int | None = None,
    ) -> list[dict[str, Any]]:
        """Execute a SQL query and return results as a list of row dicts.

        See :meth:`query_arrow` for argument semantics.
        """
        return cast(
            "list[dict[str, Any]]",
            self._read_table(sql, params, timeout).to_pylist(),
        )

    def query_pydict(
        self,
        sql: str,
        *,
        params: list[Any] | None = None,
        timeout: int | None = None,
    ) -> dict[str, list[Any]]:
        """Execute a SQL query and return results as a column-oriented dict."""
        return cast(
            "dict[str, list[Any]]",
            self._read_table(sql, params, timeout).to_pydict(),
        )

    def query_batches(
        self,
        sql: str,
        *,
        params: list[Any] | None = None,
        timeout: int | None = None,
    ) -> Iterator[pa.RecordBatch]:
        """Execute a SQL query and yield Arrow RecordBatches as they stream in.

        Unlike :meth:`query_arrow`, this does not materialize the full result
        in memory before returning, which makes it the right choice for result
        sets too large to hold in memory.

        See :meth:`query_arrow` for argument semantics.
        """
        if params is not None:
            yield from self.sql_with_params(sql, params)
            return
        kwargs: dict[str, Any] = {}
        if timeout is not None:
            kwargs["timeout"] = timeout
        reader = self.sql(sql, **kwargs)
        for chunk in reader:
            # FlightStreamReader yields FlightStreamChunk; pa.RecordBatchReader yields RecordBatch.
            batch = getattr(chunk, "data", chunk)
            if batch is not None:
                yield batch

    # ------------------------------------------------------------------
    # Catalog introspection
    # ------------------------------------------------------------------

    def catalogs(self) -> list[str]:
        """List catalog names visible to this connection."""
        rows = self.query_pylist(
            "SELECT DISTINCT catalog_name FROM information_schema.schemata "
            "ORDER BY catalog_name"
        )
        return [r["catalog_name"] for r in rows]

    def schemas(self, catalog: str | None = None) -> list[str]:
        """List schema names, optionally restricted to a catalog."""
        if catalog is None:
            rows = self.query_pylist(
                "SELECT schema_name FROM information_schema.schemata "
                "ORDER BY schema_name"
            )
        else:
            from ._sql import quote_literal

            rows = self.query_pylist(
                "SELECT schema_name FROM information_schema.schemata "
                f"WHERE catalog_name = {quote_literal(catalog)} "
                "ORDER BY schema_name"
            )
        return [r["schema_name"] for r in rows]

    def tables(self, schema: str | None = None) -> list[str]:
        """List table names, optionally restricted to a schema."""
        if schema is None:
            rows = self.query_pylist(
                "SELECT table_name FROM information_schema.tables "
                "ORDER BY table_schema, table_name"
            )
        else:
            from ._sql import quote_literal

            rows = self.query_pylist(
                "SELECT table_name FROM information_schema.tables "
                f"WHERE table_schema = {quote_literal(schema)} "
                "ORDER BY table_name"
            )
        return [r["table_name"] for r in rows]

    def describe(self, table: str) -> "pd.DataFrame":
        """Return column metadata (name, type, nullability) for a table.

        ``table`` is read as :meth:`table` reads its name.
        """
        from ._sql import quote_table

        return self.query_pandas(f"DESCRIBE {quote_table(table)}")

    def get_schema(self, sql: str) -> pa.Schema:
        """Return the Arrow schema of a query without materializing rows."""
        return self.sql(f"SELECT * FROM ({sql}) LIMIT 0").read_all().schema

    def explain(
        self,
        sql: str,
        *,
        analyze: bool = False,
        verbose: bool = False,
    ) -> str:
        """Run EXPLAIN against ``sql`` and return the textual plan."""
        prefix = "EXPLAIN"
        if analyze:
            prefix += " ANALYZE"
        if verbose:
            prefix += " VERBOSE"
        rows = self.query_pylist(f"{prefix} {sql}")
        return "\n".join((r.get("plan") or r.get("plan_type") or str(r)) for r in rows)

    def show(self, sql: str, n: int = 20) -> None:
        """Pretty-print the first ``n`` rows of ``sql``."""
        df = self.query_pandas(f"SELECT * FROM ({sql}) LIMIT {int(n)}")
        print(df.to_string(index=False))  # noqa: T201

    # ------------------------------------------------------------------
    # Writers
    # ------------------------------------------------------------------

    def write_parquet(self, sql: str, path: str, **kwargs: Any) -> None:
        """Stream the result of ``sql`` to a Parquet file at ``path``."""
        import pyarrow.parquet as pq

        reader = self.sql(sql)
        with pq.ParquetWriter(path, reader.schema, **kwargs) as writer:
            for chunk in reader:
                batch = getattr(chunk, "data", chunk)
                if batch is not None:
                    writer.write_batch(batch)

    def write_csv(self, sql: str, path: str, **kwargs: Any) -> None:
        """Stream the result of ``sql`` to a CSV file at ``path``."""
        import pyarrow.csv as pa_csv

        reader = self.sql(sql)
        with pa_csv.CSVWriter(path, reader.schema, **kwargs) as writer:
            for chunk in reader:
                batch = getattr(chunk, "data", chunk)
                if batch is not None:
                    writer.write_batch(batch)

    def write_json(self, sql: str, path: str) -> None:
        """Write the result of ``sql`` to ``path`` as newline-delimited JSON.

        A NaN or infinite float is written as ``null``, as in the runtime's own
        JSON results: JSON has no number for either.
        """
        table = self.query_arrow(sql)
        with open(path, "w", encoding="utf-8") as fh:
            for row in table.to_pylist():
                fh.write(_json_line(row))
                fh.write("\n")

    # ------------------------------------------------------------------
    # DataFrame entry points
    # ------------------------------------------------------------------

    def table(self, name: str) -> "SpiceDataFrame":
        """Return a lazy DataFrame referencing ``name`` as a table.

        ``name`` may carry a schema and catalog (``"eth.recent_blocks"``,
        ``"spice.public.taxi_trips"``). Write a part that itself contains a
        dot in double quotes: ``'"my.table"'``.
        """
        from ._dataframe import SpiceDataFrame
        from ._sql import quote_table

        return SpiceDataFrame(self, f"SELECT * FROM {quote_table(name)}")

    def from_sql(self, query: str) -> "SpiceDataFrame":
        """Return a lazy DataFrame wrapping an arbitrary SQL query."""
        from ._dataframe import SpiceDataFrame

        return SpiceDataFrame(self, query)

    def from_arrow(self, table: pa.Table) -> "SpiceDataFrame":
        """Return a lazy DataFrame backed by an inline VALUES clause.

        Intended for small literal tables; large data should be loaded
        server-side as a dataset.
        """
        from ._dataframe import values_dataframe

        return values_dataframe(self, table.to_pylist())

    def from_pandas(self, df: "pd.DataFrame") -> "SpiceDataFrame":
        """Return a lazy DataFrame from a pandas DataFrame via inline VALUES."""
        import pyarrow as pa

        return self.from_arrow(pa.Table.from_pandas(df))

    def from_pydict(self, data: dict[str, list[Any]]) -> "SpiceDataFrame":
        """Return a lazy DataFrame from a column-oriented dict via inline VALUES."""
        import pyarrow as pa

        return self.from_arrow(pa.Table.from_pydict(data))

    def runtime_status(self) -> list[ConnectionDetails]:
        """Return the status of each runtime connection.

        Backed by ``GET /v1/status``. Where :meth:`is_ready` reports a single boolean
        for the whole runtime, this reports ``http``, ``flight``, ``metrics`` and
        ``opentelemetry`` individually, so it can say *which* component is not ready.
        """
        response = self.http.send_request("GET", "/v1/status")

        if not isinstance(response, list):
            raise SpiceAIError(
                f"Unexpected response from /v1/status: expected a list of "
                f"components, got {type(response).__name__}."
            )

        for index, item in enumerate(response):
            if not isinstance(item, dict):
                raise SpiceAIError(
                    f"Unexpected response from /v1/status: expected component "
                    f"{index} to be an object, got {type(item).__name__}."
                )

        return [ConnectionDetails.from_dict(item) for item in response]

    def is_ready(self) -> bool:
        """Return whether the runtime is ready to serve queries.

        Backed by ``GET /v1/ready``, which answers ``200`` when ready and ``503``
        when not. Any other status raises :class:`SpiceAIError`, so "not ready" and
        "could not ask" stay distinguishable.
        """
        response = self.http.send_request_raw("GET", "/v1/ready")

        if response.status_code == 200:
            return True
        if response.status_code == 503:
            return False

        raise SpiceAIError(
            f"Unexpected response from /v1/ready: HTTP {response.status_code}."
        )

    def list_active_queries(self) -> list[ActiveQuery]:
        """Return the synchronous queries running in the caller's scope.

        Backed by ``GET /v1/sql/active``. Synchronous queries are the ones started by
        :meth:`sql`, :meth:`sql_with_params`, FlightSQL, NSQL and search — not
        async query jobs, which the runtime only serves in cluster mode. Async query
        jobs (started by :meth:`query`/:meth:`query_with_params`) are listed separately.

        The runtime does not return a query's id to the client that submitted it, so
        this is how to find the id that :meth:`cancel_active_query` needs.

        Results are scoped to the authenticated principal — an API key or a client
        certificate — not to this :class:`Client`: every client presenting the same
        credential lists the same queries, and requests for which the runtime
        establishes no principal share its ``public`` scope.

        Results also cover one runtime instance. The runtime holds active queries in
        memory per process, so behind a load balancer ``http_url`` may resolve to an
        instance that never received the query.

        Runtime releases up to and including ``v2.1.5`` do not scope these two
        endpoints at all; see the note in README.md.
        """
        response = self.http.send_request_raw("GET", "/v1/sql/active")

        if response.status_code == 403:
            raise SpiceAIError(
                "The configured API key does not allow listing queries. Use a key "
                "with write access."
            )
        if response.status_code != 200:
            raise SpiceAIError(
                f"Unexpected response from /v1/sql/active: HTTP {response.status_code}."
            )

        payload = response.json()
        if not isinstance(payload, dict):
            raise SpiceAIError(
                f"Unexpected response from /v1/sql/active: expected an object, got "
                f"{type(payload).__name__}."
            )

        queries = payload.get("queries", [])
        if not isinstance(queries, list):
            raise SpiceAIError(
                f"Unexpected response from /v1/sql/active: expected 'queries' to be a "
                f"list, got {type(queries).__name__}."
            )

        for index, item in enumerate(queries):
            if not isinstance(item, dict):
                raise SpiceAIError(
                    f"Unexpected response from /v1/sql/active: expected query {index} "
                    f"to be an object, got {type(item).__name__}."
                )

        return [ActiveQuery.from_dict(item) for item in queries]

    def cancel_active_query(self, query_id: str) -> None:
        """Cancel a running synchronous query by id.

        Backed by ``POST /v1/sql/{query_id}/cancel``. ``query_id`` comes from
        :meth:`list_active_queries`. Cancellation is scoped to the authenticated
        principal, not to this :class:`Client`: any client presenting the same
        credential can cancel the query, while an id outside that scope is reported as
        not found. Like :meth:`list_active_queries` it reaches one runtime instance and
        carries the same runtime-version caveat.

        Returns ``None`` on success and raises :class:`SpiceAIError` otherwise.
        """
        if not query_id:
            raise SpiceAIError(
                "query_id is required. Use list_active_queries() to find one."
            )

        # query_id is caller input and reaches the runtime as a path segment.
        # Reject anything that is not a UUID here rather than building a path
        # from it: "." and ".." are unreserved, so quoting leaves them intact
        # and requests then resolves them away — ".." would send this POST to
        # /v1/cancel, a route the caller never named.
        try:
            uuid.UUID(query_id)
        except ValueError as exc:
            raise SpiceAIError(
                f"Query id {query_id!r} is not a valid UUID. Use the query_id from "
                f"list_active_queries()."
            ) from exc

        quoted_query_id = quote(query_id, safe="")
        response = self.http.send_request_raw(
            "POST", f"/v1/sql/{quoted_query_id}/cancel"
        )

        if response.status_code == 200:
            return
        if response.status_code == 400:
            raise SpiceAIError(
                f"Query id {query_id!r} is not a valid UUID. Use the query_id from "
                f"list_active_queries()."
            )
        if response.status_code == 403:
            raise SpiceAIError(
                "The configured API key does not allow cancelling queries. Use a key "
                "with write access."
            )
        if response.status_code == 404:
            raise SpiceAIError(
                f"No active query {query_id!r} found. It may have already finished, "
                f"or it was submitted under a different API key."
            )

        raise SpiceAIError(
            f"Unexpected response from /v1/sql/{quoted_query_id}/cancel: "
            f"HTTP {response.status_code}."
        )

    def refresh_dataset(
        self, dataset: str, refresh_opts: RefreshOpts | None = None
    ) -> Any:
        r"""Refresh an accelerated dataset.

        Backed by ``POST /v1/datasets/{dataset}/acceleration/refresh``. The name
        is sent as one encoded path segment, so it always names the dataset it
        spells. A name the runtime could never match, or one a decoding proxy
        could split into another route (empty, ``.``, ``..``, or containing
        ``/``, ``\`` or ``%``), raises :class:`SpiceAIError` before any request
        is sent.
        """
        response = self.http.send_request(
            "POST",
            f"/v1/datasets/{_dataset_path_segment(dataset)}/acceleration/refresh",
            body=(
                json.dumps(refresh_opts.to_dict())
                if refresh_opts is not None
                else json.dumps({})
            ),
            headers={"Content-Type": "application/json"},
        )

        return response

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------

    # pylint: disable=R0913
    # pylint: disable=R0917
    def search(
        self,
        text: str,
        *,
        datasets: list[str] | None = None,
        limit: int | None = None,
        where: str | None = None,
        additional_columns: list[str] | None = None,
        keywords: list[str] | None = None,
    ) -> SearchResult:
        """Search datasets for documents similar to ``text``.

        Runs against datasets that have an embedding column and a loaded
        embedding model. ``keywords`` narrow the candidates rather than adding
        to the ranking: a row is ranked only if the searched column contains
        every keyword.

        Example:
            result = client.search(
                "tokyo plane tickets",
                datasets=["app_messages"],
                limit=3,
                additional_columns=["timestamp"],
            )
            for match in result:
                print(match.dataset, match.score, match.matches)

        Args:
            text: The text to find similar documents for.
            datasets: Datasets to search. Omit to search every searchable dataset.
            limit: Maximum matches to return per dataset.
            where: A SQL predicate to filter candidate rows, without the
                leading ``WHERE`` — for example ``"user_id = 42"``.
            additional_columns: Extra columns to return alongside each match.
                A primary key column is returned under ``primary_key``, the
                rest under ``data``.
            keywords: Keywords every candidate must contain. Each becomes a
                case-insensitive ``ILIKE '%keyword%'`` on the searched column
                (so ``%`` and ``_`` act as SQL wildcards), ANDed
                with the others and with ``where`` before ranking. They add no
                scoring signal and don't boost rows: a row missing any keyword
                is dropped.

        Returns:
            A :class:`~spicepy.SearchResult` holding the matches and the
            runtime's reported duration.

        Raises:
            ValueError: If ``text`` is empty, ``datasets`` is an empty list, or
                ``limit`` is less than 1.
            SpiceAIError: If the runtime rejects the search or is unreachable.
        """
        body = build_search_body(
            text,
            datasets=datasets,
            limit=limit,
            where=where,
            additional_columns=additional_columns,
            keywords=keywords,
        )
        return SearchResult.from_json(self.http.post_json(SEARCH_PATH, body))

    # ------------------------------------------------------------------
    # Text-to-SQL (NSQL)
    # ------------------------------------------------------------------

    def nsql(
        self,
        query: str,
        *,
        model: str | None = None,
        datasets: list[str] | None = None,
        sample_data_enabled: bool | None = None,
        prompt_cache_key: str | None = None,
    ) -> NsqlResult:
        """Answer ``query`` by generating SQL and running it.

        Backed by ``POST /v1/nsql``: the configured LLM translates the question,
        the runtime executes the result read-only, and both the rows and the
        generated SQL come back. Requires an LLM model in the Spicepod — see
        https://docs.spice.ai/features/text-to-sql for how to configure one.

        Example:
            result = client.nsql(
                "top 5 customers by revenue",
                datasets=["sales"],
            )
            print(result.sql)
            for row in result:
                print(row)

        Args:
            query: The question to answer, in natural language.
            model: The LLM used to generate SQL. Omit when the Spicepod
                configures exactly one compatible model.
            datasets: Datasets to sample when building the model's context.
                This is a sampling hint — it does not restrict which tables the
                generated query may reference. Omit to use all of them.
            sample_data_enabled: Include sample rows in the model's context.
                Improves generation on ambiguous schemas, at the cost of
                sending data values to the model.
            prompt_cache_key: A stable key forwarded to the model provider for
                prompt caching.

        Returns:
            An :class:`~spicepy.NsqlResult` holding the generated SQL, the
            rows, and their schema.

        Raises:
            ValueError: If ``query`` is empty or ``datasets`` is an empty list.
            SpiceAIError: If the runtime rejects the request or is unreachable.
                A missing or ambiguous model reports here.
        """
        body = build_nsql_body(
            query,
            model=model,
            datasets=datasets,
            sample_data_enabled=sample_data_enabled,
            prompt_cache_key=prompt_cache_key,
        )
        return NsqlResult.from_json(
            self.http.post_json(NSQL_PATH, body, NSQL_JSON_MEDIA_TYPE)
        )

    def nsql_generate_sql(
        self,
        query: str,
        *,
        model: str | None = None,
        datasets: list[str] | None = None,
        sample_data_enabled: bool | None = None,
        prompt_cache_key: str | None = None,
    ) -> str:
        """Translate ``query`` into SQL without running it.

        Use it to inspect or edit the query before running it, or to run it
        through :meth:`sql` so results arrive as Arrow rather than decoded
        JSON.

        Takes the same arguments as :meth:`nsql` and raises the same errors.

        Returns:
            The generated SQL.
        """
        body = build_nsql_body(
            query,
            model=model,
            datasets=datasets,
            sample_data_enabled=sample_data_enabled,
            prompt_cache_key=prompt_cache_key,
        )
        return self.http.post_text(NSQL_PATH, body, NSQL_SQL_MEDIA_TYPE)

    # ------------------------------------------------------------------
    # Async query jobs
    # ------------------------------------------------------------------

    def list_queries(
        self, status: str | None = None, limit: int | None = None
    ) -> "ListQueriesResult":
        """Return a summary of async query jobs known to the runtime.

        Backed by ``GET /v1/queries``. Distinct from :meth:`list_active_queries`,
        which lists synchronous queries.

        Args:
            status: Filter by status (``PENDING``, ``RUNNING``, ``SUCCEEDED``,
                ``FAILED``, ``CANCELLED``, ``CLOSED``).
            limit: Maximum number of results.
        """
        from ._async_query import list_queries as _list_queries

        return _list_queries(self, status=status, limit=limit)


class _ArrowFlightCallThread(threading.Thread):
    def __init__(
        self,
        flight_client: FlightClient,
        ticket: Ticket,
        flight_options: FlightCallOptions,
    ):
        super().__init__()
        self._exc = None
        self._flight_client = flight_client
        self._ticket = ticket
        self._flight_options = flight_options
        self.reader = None

    def run(self):
        try:
            self.reader = self._flight_client.do_get(self._ticket, self._flight_options)
        except BaseException as exc:  # pylint: disable=W0718
            self._exc = exc

    def join(self, timeout=None):
        super().join(timeout)
        if self._exc:
            raise self._exc


def _json_line(row: dict[str, Any]) -> str:
    """Encode one result row as a line of JSON."""
    try:
        return json.dumps(row, default=str, allow_nan=False)
    except ValueError:
        return json.dumps(_finite(row), default=str, allow_nan=False)


def _finite(value: Any) -> Any:
    """``value`` with each NaN or infinite float replaced by ``None``.

    https://www.rfc-editor.org/rfc/rfc8259#section-6
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: _finite(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(item) for item in value]
    return value


def _dataset_path_segment(dataset: str) -> str:
    r"""Encode a dataset name as a single URL path segment.

    The name is caller input that reaches the runtime inside the request path.
    Spliced in as-is, ``/``, ``?`` and ``#`` change the route and ``..`` is
    resolved away, so ``"orders/acceleration/refresh#"`` refreshed ``orders``
    and reported success. ``/`` and ``\`` are rejected rather than encoded
    because a proxy that decodes the path before routing turns ``%2F`` back into
    a separator, and ``%`` is rejected so a second decode cannot produce one.
    """
    if not isinstance(dataset, str) or not dataset:
        raise SpiceAIError("dataset is required: pass the dataset's name.")
    if dataset in (".", "..") or any(c in dataset for c in "/\\%"):
        raise SpiceAIError(
            f"Dataset name {dataset!r} cannot be sent in a request path: it is "
            f"'.' or '..', or contains '/', '\\' or '%'."
        )
    try:
        return quote(dataset, safe="")
    except UnicodeEncodeError as exc:
        raise SpiceAIError(
            f"Dataset name {dataset!r} is not valid Unicode text."
        ) from exc
