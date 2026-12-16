# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements. See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership. The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License. You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied. See the License for the
# specific language governing permissions and limitations
# under the License.
"""The samples run as their READMEs say and print what they show."""

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol

import anyio
import pytest

import dubbo
from dubbo.config import (
    ApplicationConfig,
    MetadataType,
    ProtocolConfig,
    ReferenceConfig,
    RegistryConfig,
    RegistryMode,
    ServiceConfig,
    ShutdownConfig,
)

# Samples show the API, whatever the platform; CI runs them on Linux.
pytestmark = pytest.mark.samples

SAMPLES = Path(__file__).parents[2] / "samples"

_TIMEOUT = 20


@contextmanager
def _serving(
    directory: Path,
    port: int,
    *args: str,
    env: dict[str, str] | None = None,
    executable: str = sys.executable,
    stopped_code: int = 0,
) -> Iterator[tuple[subprocess.Popen[str], list[str]]]:
    """Run a server of a sample once its port accepts, and stop it as Ctrl+C does.

    Yields the process, and the lines of its output that remain unread once it
    has stopped, with ``stopped_code``.
    """
    process = subprocess.Popen(
        [executable, *args],
        cwd=directory,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env={**os.environ, "PYTHONUNBUFFERED": "1", **(env or {})},
    )
    output: list[str] = []
    try:
        _wait_for_port(process, port)
        yield process, output
    finally:
        if sys.platform == "win32":
            process.terminate()
        else:
            process.send_signal(signal.SIGINT)
        out = _output(process)
        output.extend(out.splitlines())

    assert process.returncode == stopped_code or sys.platform == "win32", out


def _output(process: subprocess.Popen[str]) -> str:
    """Return the output of ``process`` once it ends, killing it if it runs past the timeout.

    Raises:
        subprocess.TimeoutExpired: The process ran past the timeout.
    """
    try:
        return process.communicate(timeout=_TIMEOUT)[0]
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        raise


def _wait_for_port(process: subprocess.Popen[str], port: int) -> None:
    deadline = time.monotonic() + _TIMEOUT
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise AssertionError(_output(process))
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
        except OSError:
            time.sleep(0.1)
        else:
            return
    raise AssertionError(f"nothing listens on port {port}")


def _run(directory: Path, *args: str, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        [sys.executable, *args],
        cwd=directory,
        capture_output=True,
        text=True,
        timeout=_TIMEOUT,
        env={**os.environ, **(env or {})},
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest.mark.parametrize(
    ("sample", "port", "server", "client", "printed"),
    [
        pytest.param(
            "basics/01_hello_world",
            20880,
            "server.py",
            "client.py",
            "Hello, Alice!\nHello, Bob!\n",
            id="hello-world",
        ),
        pytest.param("basics/02_protobuf", 50051, "server.py", "client.py", "Hello, Dubbo!\n", id="protobuf"),
        pytest.param(
            "basics/03_streaming",
            50051,
            "server.py",
            "client.py",
            "Server streaming:\n"
            "  Hello #1, Alice!\n"
            "  Hello #2, Alice!\n"
            "  Hello #3, Alice!\n"
            "Client streaming:\n"
            "  Hello, Alice, Bob, Carol!\n"
            "Bidirectional streaming:\n"
            "  Nice to meet you, Alice\n"
            "  Nice to meet you, Bob\n",
            id="streaming",
        ),
        pytest.param(
            "basics/08_errors_and_timeouts",
            50051,
            "server.py",
            "client.py",
            "User 1: Alice\n"
            "User 2: Bob\n"
            "No user 42\n"
            "Failed: INVALID_ARGUMENT: a user ID is not negative: -1\n"
            "Exported 2 users\n"
            "Gave up exporting after 1 second\n",
            id="errors-and-timeouts",
        ),
        pytest.param(
            "basics/14_filters",
            20880,
            "server.py",
            "client.py",
            "With the key: Hello, Alice!\nWithout: PERMISSION_DENIED: a valid API key is required\n",
            id="filters",
        ),
        pytest.param(
            "basics/17_generic",
            20880,
            "server.py",
            "client.py",
            "{'id': 1, 'name': 'Alice', 'email': 'alice@example.com'}\n['Alice']\nUNKNOWN: no user has ID 42\n",
            id="generic",
        ),
        pytest.param(
            "interop/grpc", 50051, "dubbo_server.py", "grpc_client.py", "Hello, gRPC, from Dubbo!\n", id="grpc-to-dubbo"
        ),
        pytest.param(
            "interop/grpc", 50052, "grpc_server.py", "dubbo_client.py", "Hello, Dubbo, from gRPC!\n", id="dubbo-to-grpc"
        ),
    ],
)
def test_the_client_of_a_sample_prints_the_replies_of_its_server(sample, port, server, client, printed):
    directory = SAMPLES / sample

    with _serving(directory, port, server):
        output = _run(directory, client)

    assert output == printed


def test_the_context_sample_passes_attachments_along_its_chain_of_services():
    directory = SAMPLES / "basics/09_context"

    with (
        _serving(directory, 20881, "inventory_server.py") as (_, inventory_output),
        _serving(directory, 20880, "order_server.py") as (_, order_output),
    ):
        output = _run(directory, "client.py")

    assert output == "Ordered 2 x book\nServed by order-server\n"
    assert order_output[-1].startswith("[trace 4bf92f35] Order from alice at 127.0.0.1:")
    assert inventory_output[-1] == "[trace 4bf92f35] Reserving 2 x book for alice"


def test_the_load_balancing_sample_spreads_and_fails_over_as_each_setting_says():
    directory = SAMPLES / "basics/11_load_balancing"

    with _serving(directory, 20882, "server.py"):
        output = _run(directory, "client.py").splitlines()

    leastactive = dict(item.split(" ") for item in output[1].removeprefix("leastactive: ").split(", "))
    assert [output[0], output[2], output[3]] == [
        "roundrobin: fast 3, slow 3",
        "failover: fast 6",
        "failfast: UNAVAILABLE 3, fast 3",
    ]
    assert int(leastactive["fast"]) > int(leastactive["slow"])


@pytest.mark.parametrize(
    "registry",
    [pytest.param("zookeeper", marks=pytest.mark.zookeeper), pytest.param("nacos", marks=pytest.mark.nacos)],
)
def test_the_registry_sample_finds_its_server_through_the_registry(registry, request):
    directory = SAMPLES / "basics/04_registry"
    env = {"DUBBO__REGISTRIES__DEFAULT__ADDRESS": f"{registry}://{request.getfixturevalue(registry)}"}

    second = {**env, "DUBBO__PROTOCOLS__DUBBO__PORT": "20881"}
    with _serving(directory, 20880, "server.py", env=env), _serving(directory, 20881, "server.py", env=second):
        output = _run(directory, "client.py", env=env)

    assert re.fullmatch(r"(Hello, \w+! \(from server \d+\)\n){4}", output), output


@pytest.mark.zookeeper
def test_the_configuration_sample_calls_with_the_settings_of_its_files(zookeeper):
    directory = SAMPLES / "basics/05_configuration"
    env = {"DUBBO__REGISTRIES__ZOOKEEPER__ADDRESS": f"zookeeper://{zookeeper}"}

    with _serving(directory, 20880, "server.py", env=env) as (_, server_output):
        output = _run(directory, "client.py", env=env)

    assert output == "Hello, Alice!\nHello... Bob!\n"
    assert [line.split(" OK ")[0] for line in server_output if "dubbo.accesslog" in line] == [
        "INFO dubbo.accesslog: org.apache.dubbo.samples.Greeter greet",
        "INFO dubbo.accesslog: org.apache.dubbo.samples.Greeter greet_slowly",
    ]


@pytest.mark.parametrize("args", [(), ("--structlog",)], ids=["json", "structlog"])
def test_the_logging_sample_logs_each_call_as_a_json_line_with_its_trace_id(args):
    if args:
        pytest.importorskip("structlog")
    directory = SAMPLES / "basics/06_logging"

    with _serving(directory, 20880, "server.py", *args) as (_, server_output):
        output = _run(directory, "client.py")

    assert output == "Hello, Alice!\nHello, Bob!\n"
    calls = [line for line in map(json.loads, server_output) if line["logger"] == "dubbo.accesslog"]
    assert [(line["method"], line["status"], line["trace_id"]) for line in calls] == [
        ("greet", "OK", "4bf92f35"),
        ("greet", "OK", "a3ce929d"),
    ]


@pytest.mark.zookeeper
def test_the_group_version_sample_calls_both_versions_from_one_client(zookeeper):
    directory = SAMPLES / "basics/10_group_version"
    env = {"DUBBO__REGISTRIES__DEFAULT__ADDRESS": f"zookeeper://{zookeeper}"}

    with _serving(directory, 20880, "server_v1.py", env=env), _serving(directory, 20881, "server_v2.py", env=env):
        output = _run(directory, "client.py", env=env)

    assert output == "Version 1.0.0: Hello, Alice!\nVersion 2.0.0: Good to see you, Alice!\n"


def test_the_rest_sample_answers_plain_http_and_triple_on_one_port():
    directory = SAMPLES / "basics/18_rest"

    def call(method: str, path: str, body: object = None, headers: dict[str, str] | None = None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(
            f"http://127.0.0.1:50051{path}",
            data=data,
            method=method,
            headers={"content-type": "application/json", **(headers or {})},
        )
        try:
            with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.headers, error.read()

    with _serving(directory, 50051, "server.py"):
        answers = [
            call("GET", "/todos/1")[::2],
            call("POST", "/todos", {"title": "Try curl"})[::2],
            call("GET", "/todos?done=false")[::2],
            call("GET", "/todos/9")[::2],
            call("GET", "/todos?limit=500")[0],
        ]
        preflight = call(
            "OPTIONS", "/todos/1", headers={"origin": "https://app.example", "access-control-request-method": "GET"}
        )
        status, _, document = call("GET", "/dubbo/openapi/openapi.json")
        output = _run(directory, "client.py")

    assert answers == [
        (200, b'{"id":1,"title":"Read the samples","done":true}'),
        (201, b'{"id":2,"title":"Try curl","done":false}'),
        (200, b'[{"id":2,"title":"Try curl","done":false}]'),
        (404, b'{"detail":"no todo 9"}'),
        422,
    ]
    assert (preflight[0], preflight[1]["access-control-allow-origin"]) == (204, "https://app.example")
    assert (status, json.loads(document)["info"]["title"]) == (200, "Todos")
    assert output.startswith("Added: Todo(id=3, title='Call over Triple', done=False)\nAll: [")


def test_the_rest_sample_serves_the_routes_its_proto_file_declares():
    pytest.importorskip("google.api.annotations_pb2")
    directory = SAMPLES / "basics/18_rest"

    def call(path: str, body: bytes | None = None) -> bytes:
        request = urllib.request.Request(
            f"http://127.0.0.1:50052{path}", data=body, headers={"content-type": "application/json"}
        )
        with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:
            return response.read()

    with _serving(directory, 50052, "greeter_server.py"):
        answers = [
            call("/v1/greetings/Ann?greeting=Hi"),
            call("/v1/greetings", b'{"name": "Bo"}'),
            call("/v0/hello/Cy"),
        ]
        document = json.loads(call("/dubbo/openapi/openapi.json"))

    assert answers == [b'{"message":"Hi, Ann!"}', b'{"message":"Hello, Bo!"}', b'{"message":"Hello, Cy!"}']
    assert document["paths"]["/v0/hello/{name}"]["get"]["deprecated"] is True


@pytest.mark.zookeeper
def test_the_config_center_sample_lets_a_rule_lengthen_the_timeout_of_running_calls(zookeeper):
    if zookeeper != "127.0.0.1:2181":
        pytest.skip("the sample uses the ZooKeeper at 127.0.0.1:2181")
    directory = SAMPLES / "basics/12_config_center"
    _run(directory, "publish.py", "config")

    try:
        with _serving(directory, 20880, "server.py"):
            client = subprocess.Popen(
                [sys.executable, "client.py"],
                cwd=directory,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                env={**os.environ, "PYTHONUNBUFFERED": "1"},
            )
            assert client.stdout.readline().startswith("DEADLINE_EXCEEDED: ")
            _run(directory, "publish.py", "rule")
            output = _output(client)
    finally:
        _run(directory, "publish.py", "clear")

    assert output.splitlines()[-3:] == ["Hello, Alice!"] * 3


@pytest.mark.zookeeper
def test_the_routing_sample_routes_by_tags_and_conditions_as_rules_change(zookeeper):
    if zookeeper != "127.0.0.1:2181":
        pytest.skip("the sample uses the ZooKeeper at 127.0.0.1:2181")
    directory = SAMPLES / "basics/13_routing"

    try:
        with _serving(directory, 20882, "server.py"):
            outputs = [_run(directory, "client.py")]
            for rule in ("condition", "tag"):
                _run(directory, "publish.py", rule)
                outputs.append(_run(directory, "client.py"))
    finally:
        _run(directory, "publish.py", "clear")

    assert [output.splitlines() for output in outputs] == [
        [
            "Bob: stable-1, stable-2",
            "Alice: stable-1, stable-2",
            "Bob, tagged gray: gray",
            "Bob, tagged canary: stable-1, stable-2",
        ],
        [
            "Bob: stable-1, stable-2",
            "Alice: stable-1",
            "Bob, tagged gray: gray",
            "Bob, tagged canary: stable-1, stable-2",
        ],
        ["Bob: stable-1", "Alice: stable-1", "Bob, tagged gray: gray", "Bob, tagged canary: stable-2"],
    ]


@pytest.mark.skipif(sys.platform == "win32", reason="Ctrl+C cannot be sent to one process on Windows")
def test_the_graceful_shutdown_sample_finishes_the_call_it_is_stopped_in():
    directory = SAMPLES / "basics/07_graceful_shutdown"

    with _serving(directory, 20880, "server.py") as (server, server_output):
        client = subprocess.Popen(
            [sys.executable, "client.py"], cwd=directory, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )
        # The call takes 5 seconds; the server is stopped once it has started.
        for line in server.stdout:
            if line == "Greeting Watson...\n":
                break
    client_output = _output(client)

    assert client_output.splitlines()[-1] == "Hello, Dr. Watson!"
    assert server_output == [
        "Stopping; running calls finish first",
        "Greeted Watson",
        "Database closed",
        "Stopped",
    ]


def test_the_extensions_sample_reads_its_configuration_with_the_installed_plugin():
    pytest.importorskip("dubbo_toml", reason="pip install -e samples/basics/15_extensions/dubbo-toml")
    directory = SAMPLES / "basics/15_extensions"

    with _serving(directory, 20880, "server.py") as (_, server_output):
        output = _run(directory, "client.py")

    assert output == "Hello, Alice!\nHello, Bob!\n"
    assert server_output[-1] == "extensions-server serving on port 20880; press Ctrl+C to stop"


def test_the_tls_sample_serves_only_clients_with_a_certificate():
    pytest.importorskip("trustme")
    directory = SAMPLES / "basics/16_tls"
    _run(directory, "make_certificates.py")

    with _serving(directory, 50051, "server.py"):
        output = _run(directory, "client.py")

    assert output == (
        "With a client certificate: Hello, Alice, over TLS!\nWithout: UNAVAILABLE: the HTTP/2 connection is closed\n"
    )


def test_the_http3_sample_moves_its_calls_to_http3_and_back_to_http2_after_the_idle_timeout():
    pytest.importorskip("trustme")
    pytest.importorskip("ngquic")
    _run(SAMPLES / "basics/16_tls", "make_certificates.py")
    directory = SAMPLES / "basics/19_http3"

    with _serving(directory, 50051, "server.py"):
        result = subprocess.run(
            [sys.executable, "client.py"],
            cwd=directory,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT,
            check=False,
        )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "Hello, Alice!\nHello, Bob!\nHello, Carol!\nHello, Dave!\n"
    assert result.stderr.splitlines() == [
        "INFO dubbo.application: Started the application",
        "INFO dubbo.protocol.triple.connection: Calls to localhost:50051 move to HTTP/3",
        "DEBUG dubbo.protocol.triple.connection: Calls to localhost:50051 move to HTTP/3",
        "INFO dubbo.application: Stopped the application",
    ]


@pytest.mark.zookeeper
def test_the_fastapi_sample_answers_each_order_with_the_status_of_its_calls(zookeeper):
    pytest.importorskip("fastapi")
    pytest.importorskip("uvicorn")
    directory = SAMPLES / "integrations/fastapi"
    env = {"DUBBO__REGISTRIES__ZOOKEEPER__ADDRESS": f"zookeeper://{zookeeper}"}

    def order(user_id: int, item: str, quantity: int) -> tuple[int, dict[str, object]]:
        body = json.dumps({"user_id": user_id, "item": item, "quantity": quantity}).encode()
        request = urllib.request.Request(
            "http://127.0.0.1:8000/orders", data=body, headers={"content-type": "application/json"}
        )
        try:
            with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.load(error)

    with (
        _serving(directory, 50051, "backend.py", env=env) as (_, backend_output),
        _serving(directory, 50052, "orders.py", env=env),
        _serving(directory, 8000, "-m", "uvicorn", "app:app", env=env),
    ):
        answers = [order(1, "book", 2), order(9, "book", 1), order(1, "lamp", 5), order(2, "piano", 1)]

    assert answers == [
        (200, {"id": 1, "user": "Alice", "item": "book", "quantity": 2, "total": 25.0}),
        (404, {"detail": "no user has ID 9"}),
        (409, {"detail": "only 2 lamp left"}),
        (504, {"detail": "get_item did not complete within 1.0 seconds"}),
    ]
    # The trace id of each order reaches the services that the orders service calls.
    traced = [line.split()[0] for line in backend_output if line.startswith("[")]
    assert len(traced) == 8
    assert len(set(traced)) == 4


@pytest.mark.parametrize(
    ("answer", "printed", "calls"),
    [
        ("y", "Drafted PO-0001", ["draft", "low_stock", "predict", "quotes"]),
        ("n", "Nothing drafted", ["low_stock", "predict", "quotes"]),
    ],
    ids=["agreed", "declined"],
)
def test_the_pydantic_ai_sample_plans_with_the_services_as_tools_and_drafts_only_once_agreed(answer, printed, calls):
    pytest.importorskip("pydantic_ai")
    directory = SAMPLES / "integrations/pydantic_ai"
    # The test model of Pydantic AI calls each tool once, with arguments it makes up, and needs no API key.
    env = {**os.environ, "MODEL": "test", "PYDANTIC_AI_NO_BANNER": "1"}

    with _serving(directory, 20880, "services.py") as (_, served):
        planned = subprocess.run(
            [sys.executable, "planner.py"],
            cwd=directory,
            input=f"{answer}\n",
            capture_output=True,
            text=True,
            timeout=_TIMEOUT,
            env=env,
            check=False,
        )

    assert planned.returncode == 0, planned.stderr
    assert printed in planned.stdout
    assert sorted(line.split("(")[0] for line in served if "(" in line) == calls


def _traced(output: list[str]) -> list[str]:
    """The lines of ``output`` that a server of an interoperability sample prints for each call, with its trace id."""
    return [line for line in output if re.match(r"\[[\w-]+\] \w+\(", line)]


_MAVEN = shutil.which("mvn")


@pytest.fixture(scope="module")
def java_sample(tmp_path_factory):
    assert _MAVEN is not None
    directory = SAMPLES / "interop/java"
    classpath = tmp_path_factory.mktemp("java") / "classpath"
    version = os.environ.get("DUBBO_TEST_JAVA_VERSION")
    options = [f"-Ddubbo.version={version}"] if version else []
    subprocess.run(
        [
            _MAVEN,
            "-q",
            "-f",
            "java/pom.xml",
            *options,
            "compile",
            "dependency:build-classpath",
            f"-Dmdep.outputFile={classpath}",
        ],
        cwd=directory,
        check=True,
        timeout=600,
    )
    paths = os.pathsep.join(["java/target/classes", classpath.read_text().strip()])
    return ["java", "-Dorg.slf4j.simpleLogger.defaultLogLevel=error", "-cp", paths]


@contextmanager
def _registered(directory, command, log, *, ready="Serving Greeter on "):
    """Wait for the sample to finish registration, which comes after listening."""
    output = []
    with (
        log.open("w") as stream,
        subprocess.Popen(
            command,
            cwd=directory,
            stdout=stream,
            stderr=subprocess.STDOUT,
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
        ) as process,
    ):
        try:
            deadline = time.monotonic() + 60
            while ready not in log.read_text():
                if process.poll() is not None or time.monotonic() >= deadline:
                    raise AssertionError(log.read_text())
                time.sleep(0.1)
            yield output
        finally:
            process.terminate()
            try:
                process.wait(timeout=_TIMEOUT)
            except subprocess.TimeoutExpired:
                process.kill()
                raise
            output.extend(log.read_text().splitlines())


_OVERLOADS = [
    "int 7",
    "long 7",
    "boxed null",
    "gogo",
    "user Alice",
    "map Alice",
    "list Alice,Bob",
    "array Alice,Bob",
    "WRITER",
    "long 8",
    "gogogo",
]
_JAVA_REPLIES = [
    "Hello, Alice, from Java!",
    "Hello #1, Bob, from Java!",
    "Hello #2, Bob, from Java!",
    "Hello #3, Bob, from Java!",
    "Hello Alice and Bob from Java",
    "Chat with Alice from Java",
    "Chat with Bob from Java",
    "User(id=1, name='Alice', email='alice@example.com')",
    "java.lang.IllegalArgumentException: no user has ID 42",
    *_OVERLOADS,
]


@pytest.mark.skipif(_MAVEN is None, reason="needs Maven and a JDK")
@pytest.mark.parametrize("mode", ["tls", "mtls"])
def test_the_python_client_calls_the_java_sample_over_tls(java_sample, mode, tmp_path):
    directory = SAMPLES / "interop/java"
    certs = Path(__file__).resolve().parents[1] / "certificates"
    cert = str(certs / "localhost-cert.pem")
    env = {"DUBBO__TLS__CAFILE": cert, "DUBBO__TLS__SERVER_HOSTNAME": "localhost"}
    if mode == "mtls":
        env.update(DUBBO__TLS__CERTFILE=cert, DUBBO__TLS__KEYFILE=str(certs / "localhost-key.pem"))
    server = [*java_sample, "org.apache.dubbo.samples.JavaServer", "direct", mode, str(certs)]

    with _registered(directory, server, tmp_path / "java.log"):
        result = _run(directory, "python_client.py", "direct", env=env)

    assert result.splitlines() == _JAVA_REPLIES


@pytest.mark.parametrize(
    ("registry", "metadata"),
    [
        pytest.param("direct", "local", id="direct"),
        pytest.param("zookeeper", "v1", marks=pytest.mark.zookeeper, id="zookeeper-v1-dubbo"),
        pytest.param("nacos", None, marks=pytest.mark.nacos, id="mixed"),
        pytest.param("nacos", "local", marks=pytest.mark.nacos),
        pytest.param("nacos", "remote", marks=pytest.mark.nacos),
        pytest.param("zookeeper", "local", marks=pytest.mark.zookeeper),
        pytest.param("zookeeper", "remote", marks=pytest.mark.zookeeper),
    ],
)
@pytest.mark.skipif(_MAVEN is None, reason="needs Maven and a JDK")
def test_the_java_sample_calls_java_from_python_and_python_from_java(
    request, java_sample, registry, metadata, tmp_path
):
    address = request.getfixturevalue(registry) if registry != "direct" else None
    if metadata is None and address != "127.0.0.1:8848":
        pytest.skip("the sample uses the Nacos at 127.0.0.1:8848")
    directory = SAMPLES / "interop/java"
    args = (
        [f"{registry}://{address}", "local" if metadata == "v1" else metadata, f"interop-{uuid.uuid4().hex}"]
        if metadata
        else []
    )
    if registry == "direct":
        args = ["direct"]
    server = [*java_sample, "org.apache.dubbo.samples.JavaServer", *args]
    if metadata == "v1":
        server.extend(["50052", "dubbo"])

    with _registered(directory, server, tmp_path / "java.log") as java_server:
        if metadata == "v1":
            from kazoo.client import KazooClient

            client = KazooClient(hosts=address)
            try:
                client.start(timeout=5)
                path = f"/{args[2]}/java-server"
                [node] = client.get_children(path)
                data, _ = client.get(f"{path}/{node}")
                registered = json.loads(data)["payload"]["metadata"]
                service = json.loads(registered["dubbo.metadata-service.url-params"])
                assert service["protocol"] == "dubbo"
                assert int(service["port"]) != 50052
            finally:
                client.stop()
                client.close()
        from_python = _run(directory, "python_client.py", *args)
    with _registered(directory, [sys.executable, "python_server.py", *args], tmp_path / "python.log") as python_server:
        java = subprocess.run(
            [*java_sample, "org.apache.dubbo.samples.JavaClient", *args],
            cwd=directory,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert java.returncode == 0, java.stderr
    if metadata:
        assert "Serving Greeter on tri:50052 and UserService on tri:50052" in java_server
        assert "Serving Greeter on tri:50051 and UserService on tri:50051" in python_server
    # Newer JDKs warn on the output about the libraries of the client.
    from_java = [line for line in java.stdout.splitlines() if not line.startswith("WARNING: ")]

    assert from_python.splitlines() == _JAVA_REPLIES
    assert from_java == [
        "Hello, Alice, from Python!",
        "Hello #1, Bob, from Python!",
        "Hello #2, Bob, from Python!",
        "Hello #3, Bob, from Python!",
        "Hello Alice and Bob from Python",
        "Chat with Alice from Python",
        "Chat with Bob from Python",
        "User(id=1, name=Alice, email=alice@example.com)",
        "java.lang.IllegalArgumentException: no user has ID 42",
        *_OVERLOADS,
    ]
    # Each server prints the trace id that the client of the other language attached.
    assert _traced(java_server) == [
        "[py-4bf9] sayHello(Alice)",
        "[py-4bf9] getUser(1)",
        "[py-4bf9] getUser(42)",
    ]
    assert _traced(python_server) == [
        "[java-7f3a] say_hello(Alice)",
        "[java-7f3a] get_user(1)",
        "[None] get_user(42)",
    ]


@dubbo.service("org.apache.dubbo.samples.UserService")
class _Picker(Protocol):
    @dubbo.method("pick")
    async def pick(self, value: int) -> str: ...


class _PythonPicker(_Picker):
    async def pick(self, value: int) -> str:
        return f"python {value}"


@pytest.mark.anyio
@pytest.mark.skipif(_MAVEN is None, reason="needs Maven and a JDK")
async def test_the_java_sample_direct_calls_preserve_integer_boundaries(java_sample, tmp_path):
    app = dubbo.Dubbo(application=ApplicationConfig(name="integer-client"))
    url = "tri://127.0.0.1:50052"
    config = ReferenceConfig(group="greetings", version="1.0.0", serialization="hessian2", retries=0, timeout=3)
    picker = app.refer(_Picker, url=url, config=config)
    generic = app.refer_generic("org.apache.dubbo.samples.UserService", name="generic", url=url, config=config)
    server = [*java_sample, "org.apache.dubbo.samples.JavaServer", "direct"]

    with _registered(SAMPLES / "interop/java", server, tmp_path / "java.log"):
        async with app:
            for value in (-(2**31), 2**31 - 1):
                assert await picker.pick(value) == f"int {value}"
            for value in (-(2**31) - 1, 2**31):
                with pytest.raises(dubbo.RpcError, match=r"int.*32-bit"):
                    await picker.pick(value)
                with pytest.raises(dubbo.RpcError, match=r"Integer.*32-bit"):
                    await generic.call("pick", value, types=["java.lang.Integer"])
                assert await generic.call("pick", value, types=["long"]) == f"long {value}"


@pytest.mark.anyio
@pytest.mark.zookeeper
@pytest.mark.skipif(_MAVEN is None, reason="needs Maven and a JDK")
async def test_the_java_sample_shares_an_application_with_a_python_replica(
    java_sample, zookeeper, tmp_path, zk, delete_tree
):
    address = f"zookeeper://{zookeeper}"
    group = f"interop-{uuid.uuid4().hex}"
    registry = RegistryConfig(address=address, group=group, mode=RegistryMode.INSTANCE, use_as_config_center=False)
    server = [*java_sample, "org.apache.dubbo.samples.JavaServer", address, "local", group]
    python = dubbo.Dubbo(
        application=ApplicationConfig(name="java-server", metadata_type=MetadataType.REMOTE),
        protocols={"tri": ProtocolConfig(host="127.0.0.1", port=0)},
        registries={"zk": registry},
        shutdown=ShutdownConfig(unregister_wait=0),
    )
    python.export(_PythonPicker(), config=ServiceConfig(group="greetings", version="1.0.0", serialization="hessian2"))
    consumer = dubbo.Dubbo(application=ApplicationConfig(name="mixed-client"), registries={"zk": registry})
    picker = consumer.refer(
        _Picker,
        config=ReferenceConfig(
            group="greetings",
            version="1.0.0",
            protocol="tri",
            serialization="hessian2",
            loadbalance="roundrobin",
            retries=0,
        ),
    )
    try:
        with _registered(SAMPLES / "interop/java", server, tmp_path / "java.log"):
            async with consumer:
                assert await picker.pick(7) == "int 7"
                async with python:
                    replies = set()
                    with anyio.fail_after(10):
                        while len(replies) < 2:
                            replies.add(await picker.pick(7))
                    assert replies == {"int 7", "python 7"}
    finally:
        async with zk(address) as client:
            await delete_tree(client, f"/{group}")


def _auth_settings(scheme):
    settings = {"auth": True, "authenticator": scheme, "group": "blue", "version": "1.2", "serialization": "hessian2"}
    if scheme == "basic":
        settings.update(username="alice", password="test-only")
    else:
        settings.update(access_key_id="sample", secret_access_key="test-only")
    return settings


@pytest.mark.anyio
@pytest.mark.parametrize("scheme", ["basic", "accesskey"])
@pytest.mark.skipif(_MAVEN is None, reason="needs Maven and a JDK")
async def test_the_java_sample_verifies_service_authentication_from_python(java_sample, scheme, tmp_path):
    directory = SAMPLES / "interop/java"
    command = [*java_sample, "org.apache.dubbo.samples.AuthProbe"]
    settings = _auth_settings(scheme)
    client = dubbo.Dubbo(application=ApplicationConfig(name="auth-python"))
    address = "tri://127.0.0.1:50052"
    good = client.refer(_Picker, url=address, config=ReferenceConfig(**settings, retries=0, timeout=3))
    unsigned = client.refer(
        _Picker,
        name="unsigned",
        url=address,
        config=ReferenceConfig(group="blue", version="1.2", serialization="hessian2", retries=0, timeout=3),
    )

    with _registered(
        directory, [*command, "server", scheme, "50052"], tmp_path / "auth.log", ready="Serving UserService with"
    ):
        async with client:
            assert await good.pick(7) == "int 7"
            with pytest.raises(dubbo.RpcError):
                await unsigned.pick(7)


@pytest.mark.anyio
@pytest.mark.parametrize("scheme", ["basic", "accesskey"])
@pytest.mark.skipif(_MAVEN is None, reason="needs Maven and a JDK")
async def test_the_java_sample_verifies_service_authentication_from_java(java_sample, scheme):
    directory = SAMPLES / "interop/java"
    command = [*java_sample, "org.apache.dubbo.samples.AuthProbe"]
    settings = _auth_settings(scheme)
    server = dubbo.Dubbo(protocols={"tri": ProtocolConfig(host="127.0.0.1", port=0)})
    server.export(_PythonPicker(), config=ServiceConfig(**settings))
    async with server:
        port = server.exported_urls[0].port
        with anyio.fail_after(60):
            result = await anyio.run_process([*command, "client", scheme, str(port)], cwd=directory, check=False)
        assert result.returncode == 0, result.stderr.decode()
        assert "python 7" in result.stdout.decode().splitlines()


_GO = shutil.which("go")


@pytest.mark.nacos
@pytest.mark.skipif(_GO is None, reason="needs Go")
def test_the_go_sample_calls_go_from_python_and_python_from_go_through_nacos(nacos, tmp_path):
    if nacos != "127.0.0.1:8848":
        pytest.skip("the sample uses the Nacos at 127.0.0.1:8848")
    assert _GO is not None
    directory = SAMPLES / "interop/go"
    # Built rather than run with go run, which leaves the server running when it is stopped alone.
    server = tmp_path / "server"
    subprocess.run([_GO, "-C", "go", "build", "-o", str(server), "./server"], cwd=directory, check=True, timeout=600)

    with _serving(directory, 50052, executable=str(server)) as (_, go_server):
        from_python = _run(directory, "python_client.py")
    with _serving(directory, 50051, "python_server.py") as (_, python_server):
        from_go = subprocess.run(
            [_GO, "-C", "go", "run", "./client"],
            cwd=directory,
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        ).stdout

    assert from_python.splitlines() == [
        "Hello, Alice, from Go!",
        "Hello #1, Bob, from Go!",
        "Hello #2, Bob, from Go!",
        "Hello #3, Bob, from Go!",
        "INVALID_ARGUMENT: a name is required",
    ]
    assert from_go.splitlines() == [
        "Hello, Alice, from Python!",
        "Hello #1, Bob, from Python!",
        "Hello #2, Bob, from Python!",
        "Hello #3, Bob, from Python!",
    ]
    # Each server prints the trace id that the client of the other language attached.
    assert _traced(go_server) == ["[py-4bf9] SayHello(Alice)", "[py-4bf9] SayHello()"]
    assert _traced(python_server) == ["[go-1c9d] say_hello(Alice)"]


def test_the_tracing_sample_links_client_and_server_spans():
    directory = SAMPLES / "basics/20_tracing"

    with _serving(directory, 50051, "server.py") as (_, server_output):
        client_output = _run(directory, "client.py")

    client_span = json.loads(client_output[: client_output.rindex("}") + 1])
    reply = client_output[client_output.rindex("}") + 1 :].strip()
    server_text = "\n".join(server_output)
    server_span = json.loads(server_text[server_text.index("{") : server_text.rindex("}") + 1])

    assert reply == "Hello, Dubbo!"
    assert client_span["name"] == server_span["name"] == "org.apache.dubbo.samples.Greeter/greet"
    assert client_span["kind"] == "SpanKind.CLIENT"
    assert server_span["kind"] == "SpanKind.SERVER"
    assert server_span["context"]["trace_id"] == client_span["context"]["trace_id"]
    assert server_span["parent_id"] == client_span["context"]["span_id"]
