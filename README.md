# spicepy

[![Build](https://github.com/spiceai/spicepy/actions/workflows/build.yml/badge.svg)](https://github.com/spiceai/spicepy/actions/workflows/build.yml)
[![Lint](https://github.com/spiceai/spicepy/actions/workflows/lint.yml/badge.svg)](https://github.com/spiceai/spicepy/actions/workflows/lint.yml)
[![Test](https://github.com/spiceai/spicepy/actions/workflows/test.yml/badge.svg)](https://github.com/spiceai/spicepy/actions/workflows/test.yml)
[![codecov](https://codecov.io/gh/spiceai/spicepy/branch/trunk/graph/badge.svg)](https://codecov.io/gh/spiceai/spicepy)
[![PyPI version](https://badge.fury.io/py/spicepy.svg)](https://badge.fury.io/py/spicepy)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)

Spice.ai client library for Python.

## Requirements

- Python 3.11+

## Installation

`spicepy` is not published on PyPI under that name; install directly from GitHub:

```bash
pip install git+https://github.com/spiceai/spicepy@v4.0.1
```

Optional extras:

```bash
# Parameterized queries (ADBC FlightSQL driver)
pip install "spicepy[params] @ git+https://github.com/spiceai/spicepy@v4.0.1"

# Polars output support
pip install "spicepy[polars] @ git+https://github.com/spiceai/spicepy@v4.0.1"
```

## Connecting

Querying data goes through a `Client`, which connects to a Spice endpoint over Arrow Flight (gRPC) and the HTTP control plane.

```python
from spicepy import Client

# Local spice runtime (defaults: grpc://localhost:50051, http://localhost:8090).
# Follow the quickstart guide: https://github.com/spiceai/spiceai
client = Client()

# Spice.ai Cloud — endpoints are region-specific. Substitute your app's region
# (e.g. us-east-1, us-west-2, eu-west-1).
client = Client(
    api_key="API_KEY",
    flight_url="grpc+tls://us-east-1-prod-aws-flight.spiceai.io",
    http_url="https://us-east-1-prod-aws-data.spiceai.io",
)
```

`Client` accepts:

- **api_key** (str, optional): API key for authenticated endpoints. Falls back to the `SPICE_API_KEY` environment variable.
- **flight_url** (str, optional): Arrow Flight endpoint. Defaults to `grpc://localhost:50051`. For Spice.ai Cloud, use the region-specific hostname `grpc+tls://<region>-prod-aws-flight.spiceai.io`. White space around the address is ignored.
- **http_url** (str, optional): HTTP endpoint for control-plane operations (e.g. `refresh_dataset`). Defaults to `http://localhost:8090`. For Spice.ai Cloud, use `https://<region>-prod-aws-data.spiceai.io`. A trailing slash is ignored, and so is white space around the address, such as the line break a value read from a file ends with.
- **tls_root_cert** (Path or str, optional): Path to a PEM CA certificate that signed the runtime's certificate. Used to verify the server on every transport: Flight queries, parameterized (ADBC) queries, and HTTP calls such as `refresh_dataset`, `is_ready`, `runtime_status`, and `search`. Omit to use the default trust store (`certifi` for HTTP, the system roots for Flight).
- **tls_client_certificate** (Path or str, optional): Path to a PEM-encoded client certificate for mTLS. Must be provided together with `tls_client_key`.
- **tls_client_key** (Path or str, optional): Path to a PEM-encoded client private key for mTLS. Must be provided together with `tls_client_certificate`.
- **user_agent** (str, optional): Custom `User-Agent` prefix. Build a default with `spicepy.config.get_user_agent()`.

### Local runtime secured with an API key

A Spice OSS runtime with [API key auth](https://spiceai.org/docs/api/auth) enabled (`runtime.auth.api-key`) accepts any key it is configured with:

```python
import os

client = Client(
    api_key=os.environ["SPICE_API_KEY"],  # e.g. "my-key"
    flight_url="grpc://localhost:50051",
    http_url="http://localhost:8090",
)
client.query_arrow("SELECT * FROM orders WHERE status = $1", params=["paid"])
```

The client sends `Authorization: Bearer <key>` on Flight and parameterized (ADBC) queries, and `X-API-Key` on HTTP calls. Only a Spice Cloud key (`<appId>|<secret>`) sent to a Spice Cloud address (a `*.spiceai.io` host) uses the Basic handshake.

## Usage

### Run a SQL query

The low-level `sql()` method returns a `pyarrow.flight.FlightStreamReader` you can stream or materialize.

```python
data = client.sql(
    "SELECT trip_distance, total_amount FROM taxi_trips "
    "ORDER BY trip_distance DESC LIMIT 10",
    timeout=5 * 60,
)
df = data.read_pandas()
```

If no `timeout` is given, queries default to a 10-minute timeout before raising `TimeoutError`.

### One-shot output helpers

For common cases use the typed helpers, which materialize the result in your preferred shape:

```python
table   = client.query_arrow("SELECT * FROM taxi_trips LIMIT 1000")
pdf     = client.query_pandas("SELECT * FROM taxi_trips LIMIT 1000")
pldf    = client.query_polars("SELECT * FROM taxi_trips LIMIT 1000")   # needs spicepy[polars]
rows    = client.query_pylist("SELECT * FROM taxi_trips LIMIT 1000")
columns = client.query_pydict("SELECT * FROM taxi_trips LIMIT 1000")
```

Stream results as Arrow `RecordBatch`es without materializing the whole table:

```python
for batch in client.query_batches("SELECT * FROM huge_table"):
    process(batch)
```

All helpers (except `query_batches`) accept `timeout=` and `params=` — see below.

### Parameterized queries (recommended for user input)

Parameterized queries prevent SQL injection and let the engine reuse plans. Use positional placeholders (`$1`, `$2`, …) and pass values via `params=` or `sql_with_params()`.

```python
# Inferred types via the typed helpers
table = client.query_arrow(
    "SELECT trip_distance, fare_amount FROM taxi_trips WHERE trip_distance > $1 LIMIT 10",
    params=[5.0],
)

# Multiple parameters, streaming reader
reader = client.sql_with_params(
    "SELECT * FROM taxi_trips WHERE trip_distance > $1 AND fare_amount > $2 LIMIT 10",
    [5.0, 20.0],
)
for batch in reader:
    print(batch.to_pandas())

# Query without parameters (pass an empty list)
reader = client.sql_with_params("SELECT * FROM taxi_trips LIMIT 10", [])
```

Python's `int`, `float`, `bool`, `str`, `bytes`, `Decimal`, `datetime`, `date`, `time` and `timedelta` infer their Arrow type, and so do the numpy and pandas scalars a DataFrame hands back. That means a value read out of one query's result can be bound straight into the next. A numpy integer keeps its width, and a `pd.Timestamp` keeps its nanoseconds:

```python
trips = client.query_pandas("SELECT VendorID, tpep_pickup_datetime FROM taxi_trips LIMIT 1")
first = trips.iloc[0]  # numpy.int64 and pandas.Timestamp, not int and datetime

reader = client.sql_with_params(
    "SELECT COUNT(*) FROM taxi_trips WHERE VendorID = $1 AND tpep_pickup_datetime >= $2",
    [first["VendorID"], first["tpep_pickup_datetime"]],
)
```

To pick the type yourself, pass a `(value, pyarrow.DataType)` tuple in place of the value.

Requires the `params` extra (`pip install "spicepy[params] @ git+https://github.com/spiceai/spicepy@v4.0.1"`).

The reader returned by `sql_with_params` streams: batches arrive as you consume
them, so the full result is never held in memory at once. Iterate it (as above)
rather than calling `read_all()` when the result is large.

#### Explicit Arrow types

For precise control, pass `(value, pyarrow.DataType)` tuples instead of plain values:

```python
import pyarrow as pa

reader = client.sql_with_params(
    "SELECT * FROM t WHERE id = $1 AND amount = $2",
    [(123, pa.int32()), (99.99, pa.float64())],
)
```

Common PyArrow types: `pa.int8/16/32/64()`, `pa.uint8/16/32/64()`, `pa.float16/32/64()`, `pa.string()`, `pa.large_string()`, `pa.binary()`, `pa.large_binary()`, `pa.bool_()`, `pa.date32()`, `pa.date64()`, `pa.time32()`, `pa.time64()`, `pa.timestamp()`, `pa.duration()`, `pa.decimal128()`, `pa.decimal256()`, `pa.null()`. See the [PyArrow type reference](https://arrow.apache.org/docs/python/api/datatypes.html).

### Asynchronous Queries

`query()` and `query_with_params()` submit a query as a background job over the runtime's
`/v1/queries` REST API and return a `QueryJob` immediately, instead of streaming results
over Flight. Use these for long-running queries you want to poll, wait on, or cancel
independently of the connection that submitted them.

```python
from spicepy import Client

client = Client()

job = client.query("SELECT * FROM taxi_trips WHERE trip_distance > 50")
print(job.query_id, job.status())

result = job.results()  # waits for completion, then fetches and concatenates all pages
print(result.row_count)
for row in result:
    print(row)
```

`query_with_params()` takes JSON-encodable parameter values (unlike `sql_with_params()`,
it does not support `(value, pyarrow.DataType)` tuples, since the job is submitted as
JSON rather than over Flight):

```python
job = client.query_with_params(
    "SELECT * FROM taxi_trips WHERE trip_distance > $1", [50]
)
```

A parameter JSON cannot carry, such as `float("nan")`, `float("inf")`, a `Decimal`, a
`datetime` or `bytes`, raises a `ValueError` or `TypeError` that names its position
before the query is submitted. Bind those with `sql_with_params()`.

`QueryJob` exposes:

- **query_id** (str): The runtime-assigned job id.
- **status()**: Fetches the current `QueryStatus` — `PENDING`, `RUNNING`, `SUCCEEDED`, `FAILED`, `CANCELLED` or `CLOSED`. A status added by a future runtime is preserved as a plain string rather than raising.
- **wait(poll_interval=0.5, timeout=None)**: Polls until the job reaches a terminal status, raising `SpiceAIError` if `timeout` (seconds) elapses first.
- **results()**: Waits for completion, then fetches and concatenates every result page into a `QueryResult`. Raises `SpiceAIError` (with the runtime's error code and message) if the job did not succeed.
- **cancel()**: Best-effort cancellation; requires an API key with write access. Cancelling a job already in a terminal state is not an error.

`QueryResult` holds `row_count` and `data` (a list of dicts, decoded from JSON). Iterating
the result yields the rows directly.

`client.list_queries(status=None, limit=None)` lists async jobs — a separate set from the
synchronous queries reported by `list_active_queries()`. It returns a `ListQueriesResult`
of `QuerySummary` (`query_id`, `status`, `sql_preview`, `created_at`).

### DataFrame API

`SpiceDataFrame` is a lazy SQL builder. Each operation returns a new DataFrame holding a SQL fragment; terminal operations (`collect`, `to_pandas`, `to_polars`, `to_arrow`, `count`, `show`) ship the compiled SQL to the runtime over the existing Flight transport. There is no client-side execution.

```python
from spicepy import Client, col
from spicepy import functions as F

client = Client()

trips = client.table("taxi_trips")

result = (
    trips
    .filter(col("trip_distance") > 1.0)
    .group_by(col("payment_type"))
    .aggregate(
        F.count().alias("n"),
        F.sum(col("total_amount")).alias("revenue"),
        F.avg(col("trip_distance")).alias("avg_distance"),
    )
    .sort(col("revenue").desc())
    .limit(10)
    .to_pandas()
)
```

Entry points on `Client`:

| Method                     | Description                                           |
| -------------------------- | ----------------------------------------------------- |
| `client.table(name)`       | DataFrame over an existing table                      |
| `client.from_sql(query)`   | DataFrame wrapping an arbitrary SQL query             |
| `client.from_arrow(table)` | DataFrame from a PyArrow `Table` (inline VALUES)      |
| `client.from_pandas(df)`   | DataFrame from a pandas DataFrame (inline VALUES)     |
| `client.from_pydict(data)` | DataFrame from a column-oriented dict (inline VALUES) |

`client.table(name)` and `client.describe(name)` accept a schema- or catalog-qualified name, such as `client.table("eth.recent_blocks")`. Write a part that itself contains a dot in double quotes: `client.table('"my.table"')`.

DataFrame operations include `select`, `with_column(s)`, `drop`, `rename`, `cast`, `filter`/`where`, `limit`, `head`, `sort`/`order_by`, `distinct`, `union`, `intersect`, `except_`, `join`, `cross_join`, `group_by(...).aggregate(...)`, `schema`, `explain`, `to_sql`, and the materializers `collect`/`to_arrow`/`to_pandas`/`to_polars`/`to_pylist`/`to_pydict`/`count`/`show`.

`cast` and `Expr.cast`/`try_cast` take a SQL type name (`"BIGINT"`) or a pyarrow type, such as `pa.decimal128(10, 2)`, `pa.uint32()`, `pa.binary()` or `pa.time64("us")`. A pyarrow timestamp, time or duration keeps its unit and time zone: `col("ts").cast(pa.timestamp("ms", "UTC"))` returns a `timestamp[ms, tz=UTC]` column. A list, struct, map, dictionary, fixed-size binary or interval type works too: `col("tags").cast(pa.list_(pa.string()))` returns a `list<item: string>` column.

A sorted frame keeps its order through `limit`, `filter`, `select`, `with_column(s)`, `drop`, `rename` and `cast`, so `df.sort(col("revenue").desc()).select("city").limit(10)` returns the ten highest-revenue rows. Other operations, such as `distinct`, joins and aggregates (`group_by(...).aggregate(...)`, or a `select` of aggregate functions such as `F.max`), return rows in no set order: sort after them.

#### Expressions

`Expr` is the expression type. Build one with `col(name)`, `lit(value)`, or any of the functions in `spicepy.functions`. Operators (`+ - * / % == != < <= > >= & | ~`) return new `Expr`s, so expressions compose without evaluating. Python's `and`, `or`, `not`, `in` and chained comparisons (`1 < col("x") < 10`) cannot be overloaded, so using an `Expr` with one raises a `TypeError`: write `&`, `|`, `~`, `in_()` and `between()` instead.

```python
from spicepy import col, lit, case
from spicepy import functions as F

predicate = (col("trip_distance") > 1.0) & col("fare_amount").is_not_null()

amount_bucket = (
    case()
    .when(col("total_amount") < 10, lit("small"))
    .when(col("total_amount") < 50, lit("medium"))
    .otherwise(lit("large"))
    .alias("bucket")
)
```

`spicepy.functions` exposes common DataFusion functions: aggregates (`sum`, `avg`, `count`, `count_distinct`, `min`, `max`, `stddev`, `variance`, `median`, `approx_distinct`, `array_agg`), math (`abs`, `round`, `ceil`, `floor`, `sqrt`, `power`, `ln`, `log`, `exp`), strings (`lower`, `upper`, `length`, `trim`, `concat`, `substr`, `replace`, `regexp_match`, `starts_with`, `ends_with`), date/time (`now`, `current_date`, `current_timestamp`, `date_trunc`, `date_part`, `extract`), null/control flow (`coalesce`, `nullif`, `ifnull`, `case`), and window functions (`row_number`, `rank`, `dense_rank`, `percent_rank`, `cume_dist`, `lag`, `lead`, `first_value`, `last_value`, `nth_value`).

Anything not covered by the DSL is reachable by writing SQL directly via `client.sql(...)` or `client.from_sql(...)`.

### Catalog introspection

```python
client.catalogs()                # list[str]
client.schemas()                 # list[str]
client.schemas(catalog="spice")  # list[str]
client.tables()                  # list[str]
client.tables(schema="public")   # list[str]
client.describe("taxi_trips")    # pandas.DataFrame of column metadata
client.get_schema("SELECT * FROM taxi_trips")  # pyarrow.Schema, no rows fetched
client.explain("SELECT * FROM taxi_trips", analyze=False, verbose=False)  # str
client.show("SELECT * FROM taxi_trips", n=20)  # pretty-print to stdout
```

### Writers

Stream query results directly to a file:

```python
client.write_parquet("SELECT * FROM taxi_trips", "trips.parquet")
client.write_csv("SELECT * FROM taxi_trips", "trips.csv")
client.write_json("SELECT * FROM taxi_trips", "trips.ndjson")   # newline-delimited JSON
```

### Dataset refresh

Trigger a refresh of an accelerated dataset:

```python
from spicepy import RefreshOpts

client.refresh_dataset(
    "taxi_trips",
    RefreshOpts(refresh_sql="SELECT * FROM taxi_trips LIMIT 10"),
)
```

A dataset the runtime cannot refresh — unknown, or not accelerated — raises
`SpiceAIError` carrying the runtime's own explanation:

```python
from spicepy.error import SpiceAIError

try:
    client.refresh_dataset("taxi_trips")
except SpiceAIError as err:
    print(err)
    # Spice AI error: /v1/datasets/taxi_trips/acceleration/refresh failed with
    # status 400: Dataset taxi_trips does not have acceleration enabled
```

### TLS and mTLS

> **Note:** mTLS (client certificate authentication) is an [Enterprise](https://docs.spice.ai/docs/enterprise) feature of the Spice.ai runtime.

The client accepts PEM certificate file paths for custom server verification and mutual TLS:

```python
from spicepy import Client

client = Client(
    flight_url="grpc+tls://my-spice-host:50051",
    tls_root_cert="./certs/ca.pem",  # custom CA for server verification (optional)
    tls_client_certificate="./certs/client.pem",  # ┐ provide both to enable mTLS
    tls_client_key="./certs/client.key",  #          ┘
)
```

`tls_root_cert` applies to every call the client makes, so there is no need to also set `REQUESTS_CA_BUNDLE`. If the runtime's certificate can't be verified, HTTP calls raise `spicepy.error.SpiceTLSError` straight away (no retries); it names the URL and the certificate problem, and is also a `requests.exceptions.SSLError`.

`tls_client_certificate` and `tls_client_key` must be provided together; the client certificate is presented during the TLS handshake. The Spice runtime must be configured with `client_auth_mode: request` or `required`. See the [mTLS cookbook recipe](https://github.com/spiceai/cookbook/tree/trunk/mtls) for a complete walkthrough.

### Search

Search datasets for documents similar to a piece of text. This requires datasets with an embedding column and a loaded embedding model — see [Search & Retrieval](https://docs.spice.ai/features/search-and-retrieval) for how to configure them.

```python
from spicepy import Client

client = Client()

result = client.search(
    'tokyo plane tickets',
    datasets=['app_messages'],
    limit=3,
    additional_columns=['timestamp'],
)

print(f'{len(result)} matches in {result.duration_ms}ms')
for match in result:
    print(match.score, match.dataset, match.matches, match.data)
```

`search()` takes the search text plus the following keyword arguments:

- **datasets** (list of string, optional): Datasets to search. Omit to search every searchable dataset.
- **limit** (int, optional): Maximum matches to return per dataset.
- **where** (string, optional): A SQL predicate filtering candidate rows, without the leading `WHERE` — for example `'user_id = 42'`.
- **additional_columns** (list of string, optional): Extra columns to return with each match. Primary key columns are returned under `primary_key`, the rest under `data`.
- **keywords** (list of string, optional): Keeps only rows whose searched column contains every keyword (a case-insensitive `ILIKE '%keyword%'` match, so `%` and `_` in a keyword act as SQL wildcards). Keywords filter candidates before ranking and add no scoring signal of their own, so a row missing a keyword is dropped however similar it is.

It returns a `SearchResult` holding `duration_ms` and a list of `SearchMatch`. Iterating the result yields the matches directly. Each `SearchMatch` has:

- **dataset** (string): The dataset the match was found in.
- **score** (float): The match's similarity to the query. Higher is more similar.
- **matches** (dict): The matched values, keyed by source column. Each value is a list, because one column may contribute several chunks to a single match.
- **primary_key** (dict): The primary key columns identifying the matched row. Empty when the dataset declares no primary key.
- **data** (dict): Any `additional_columns` that were requested.
- **metadata** (dict): Extra per-match metadata the runtime attached.

### Text-to-SQL (NSQL)

`nsql()` answers a question in natural language: the configured LLM generates SQL, the runtime runs it read-only, and both the rows and the generated query come back. It requires an LLM model in the Spicepod — see [Text to SQL](https://docs.spice.ai/features/text-to-sql) for how to configure one.

```python
from spicepy import Client

client = Client()

result = client.nsql('top 5 customers by revenue', datasets=['sales'])

print('generated SQL:', result.sql)
for row in result:
    print(row)
```

`nsql()` takes the question plus the following keyword arguments:

- **model** (string, optional): The LLM used to generate SQL. Omit when the Spicepod configures exactly one compatible model.
- **datasets** (list of string, optional): Datasets to sample when building the model's context. This is a sampling hint — it does not restrict which tables the generated query may reference.
- **sample_data_enabled** (bool, optional): Include sample rows in the model's context. Improves generation on ambiguous schemas, at the cost of sending data values to the model.
- **prompt_cache_key** (string, optional): A stable key forwarded to the model provider for prompt caching.

It returns an `NsqlResult` holding `sql`, `row_count`, `schema` (a list of `NsqlField`), and `data`. Iterating the result yields the rows directly.

Values in `data` are decoded from JSON, so they carry JSON's types rather than the Arrow types named in `schema`. When Arrow types matter, generate the query and run it yourself — which is also how to inspect or edit a generated query before it runs:

```python
sql = client.nsql_generate_sql('top 5 customers by revenue')
print(sql)

table = client.sql(sql).read_all()
```

### Runtime Health and Status

`is_ready()` reports whether the runtime is ready to serve queries — useful for waiting
on a runtime to come up before querying it:

```python
from spicepy import Client

client = Client(http_url="http://127.0.0.1:8090")

if not client.is_ready():
    print("runtime is not ready yet")
```

A runtime that isn't listening yet can't answer at all, so every HTTP method, `is_ready()`
included, raises `spicepy.error.SpiceConnectionError` (a `SpiceAIError`, and also a
`requests.exceptions.ConnectionError`) naming the URL it tried. A connection attempt that
times out raises its subclass `spicepy.error.SpiceConnectTimeoutError`, which is also a
`requests.exceptions.ConnectTimeout`:

```python
import time

from spicepy.error import SpiceConnectionError

while True:
    try:
        if client.is_ready():
            break
    except SpiceConnectionError as err:
        print(err)
        # Spice AI error: could not reach the Spice runtime at
        # http://127.0.0.1:8090/v1/ready: Connection refused; check that the runtime
        # is running and that http_url (http://127.0.0.1:8090) is its HTTP address
    time.sleep(1)
```

When you need to know *which* component is not ready, `runtime_status()` reports each
runtime connection separately:

```python
for component in client.runtime_status():
    print(f"{component.name} ({component.endpoint}): {component.status}")

# http (127.0.0.1:8090): Ready
# flight (127.0.0.1:50051): Ready
# metrics (N/A): Disabled
# opentelemetry (127.0.0.1:50051): Ready
```

Each `ConnectionDetails` carries the component `name` (`http`, `flight`, `metrics` or
`opentelemetry`), its `endpoint`, and its `status` — a `ComponentStatus` of
`Initializing`, `Ready`, `Disabled`, `Error`, `Refreshing`, `ShuttingDown` or
`NotLoaded`. `component.is_ready` is shorthand for a `Ready` status. A status added by
a future runtime is preserved as a plain string rather than raising.

### Listing and Cancelling Running Queries

`list_active_queries()` reports the synchronous queries running in the caller's scope —
those started by `sql()`, `sql_with_params()`, FlightSQL, NSQL and search — and
`cancel_active_query()` stops one by id.

The runtime does not hand a query's id back to the client that submitted it, so the two
are used together: list to find the query, then cancel it.

Two boundaries apply, and a query is reachable only inside both.

**One runtime instance.** The runtime holds active synchronous queries in memory, per
process, and these endpoints report only what the instance answering them knows. Behind
a load balancer, `http_url` may resolve to an instance that never received the query —
it will not be listed, and its id reports as not found.

**One authenticated principal**, not a `Client` instance. The principal is whatever
credential the runtime authenticates — an API key or a client certificate — so every
client presenting the same credential lists and cancels the same queries. Only requests
for which the runtime establishes no principal at all share the `public` scope. A query
outside the caller's scope is reported as if it did not exist.

> **Runtime version.** Principal scoping on these two endpoints landed in
> [spiceai/spiceai#12841](https://github.com/spiceai/spiceai/pull/12841) and is in no
> runtime release up to and including `v2.1.5`. Against an earlier runtime both calls
> operate on every active query the instance holds, for any caller with write access.
> Check your runtime version before relying on the scope described above.

```python
from spicepy import Client

client = Client(http_url="http://127.0.0.1:8090")

for query in client.list_active_queries():
    print(f"{query.query_id} [{query.protocol}] {query.sql_preview}")
    print(f"  started at {query.started_at.isoformat()}")

# Cancel a long-running query by id.
queries = client.list_active_queries()
if queries:
    client.cancel_active_query(queries[0].query_id)
```

`cancel_active_query()` returns `None` on success and raises `SpiceAIError` otherwise —
including when the id falls outside the caller's scope, which the runtime reports as not
found rather than cancelling.

## Documentation

Check out our [Documentation](https://docs.spice.ai/sdks/python-sdk) to learn more about how to use the Python SDK.
