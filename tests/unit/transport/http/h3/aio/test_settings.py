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

import ssl
from pathlib import Path

import pytest

pytest.importorskip("ngquic")

from ngquic import CongestionControl

from dubbo.transport.http.h3.aio.settings import h3_settings
from dubbo.url import SSL_CONTEXT, URL

_CERTIFICATES = Path(__file__).resolve().parents[5] / "certificates"
_CERT_FILE = str(_CERTIFICATES / "localhost-cert.pem")
_KEY_FILE = str(_CERTIFICATES / "localhost-key.pem")


def _url(**parameters: str) -> URL:
    """Underscores in parameter names stand for hyphens."""
    return URL(
        protocol="tri",
        host="localhost",
        port=443,
        parameters={"ssl-enabled": "true"} | {name.replace("_", "-"): value for name, value in parameters.items()},
    )


def test_the_quic_parameters_reach_the_transport() -> None:
    transport = h3_settings(
        _url(
            max_concurrent_uni_streams="5",
            initial_uni_window_size="1024",
            max_ack_delay="40",
            ack_delay_exponent="4",
            disable_active_migration="true",
            congestion_control="BBR",
        ),
        server=False,
    ).transport

    assert (transport.max_streams_uni, transport.max_stream_data_uni) == (5, 1024)
    assert (transport.max_ack_delay, transport.ack_delay_exponent) == (0.04, 4)
    assert transport.disable_active_migration
    assert transport.congestion_control is CongestionControl.BBR


@pytest.mark.parametrize(
    ("parameters", "message"),
    [
        pytest.param({"max_concurrent_uni_streams": "2"}, "'max-concurrent-uni-streams' must be at least 3", id="uni"),
        pytest.param({"initial_uni_window_size": "0"}, "'initial-uni-window-size' must be positive", id="uni-window"),
        pytest.param({"max_ack_delay": "16384"}, "'max-ack-delay' must be below 16384", id="ack-delay"),
        pytest.param({"ack_delay_exponent": "21"}, "'ack-delay-exponent' must be from 0 to 20", id="exponent"),
        pytest.param({"congestion_control": "vegas"}, "'congestion-control' must be one of reno, cubic, bbr", id="cc"),
    ],
)
def test_an_invalid_quic_parameter_is_refused(parameters, message) -> None:
    with pytest.raises(ValueError, match=message):
        h3_settings(_url(**parameters), server=False)


@pytest.mark.parametrize(
    "key", ["qpack_max_table_capacity", "qpack_blocked_streams"], ids=["table-capacity", "blocked-streams"]
)
def test_a_negative_qpack_parameter_is_refused_and_zero_is_taken(key) -> None:
    with pytest.raises(ValueError, match=f"'{key.replace('_', '-')}' must not be negative"):
        h3_settings(_url(**{key: "-1"}), server=False)

    assert h3_settings(_url(**{key: "0"}), server=False) is not None


def test_an_ssl_context_cannot_configure_quic() -> None:
    url = _url().replace(attributes={SSL_CONTEXT: ssl.create_default_context()})

    with pytest.raises(ValueError, match=r"an ssl\.SSLContext cannot configure QUIC"):
        h3_settings(url, server=False)


@pytest.mark.parametrize(
    ("server", "parameters"),
    [
        pytest.param(True, {}, id="server-without-certificate"),
        pytest.param(False, {"tls_key_file": _KEY_FILE}, id="key-without-certificate"),
    ],
)
def test_a_server_and_a_key_need_a_certificate(server, parameters) -> None:
    with pytest.raises(ValueError, match="'tls-cert-file' is required"):
        h3_settings(_url(**parameters), server=server)


def test_a_server_given_certificate_authorities_requires_a_certificate_of_its_clients() -> None:
    files = {"tls_cert_file": _CERT_FILE, "tls_key_file": _KEY_FILE}

    open_server = h3_settings(_url(**files), server=True).tls
    closed_server = h3_settings(_url(**files, ca_cert_file=_CERT_FILE), server=True).tls

    assert (open_server.verify_mode, closed_server.verify_mode) == (ssl.CERT_NONE, ssl.CERT_REQUIRED)


@pytest.mark.parametrize("parameters", [{}, {"ssl-enabled": "false"}], ids=["absent", "false"])
def test_http3_runs_over_tls_alone(parameters) -> None:
    url = URL(protocol="tri", host="localhost", port=443, parameters=parameters)

    with pytest.raises(ValueError, match="HTTP/3 runs over TLS: set ssl-enabled=true"):
        h3_settings(url, server=False)


def test_bidirectional_stream_credit_depends_on_which_peer_opened_the_stream():
    settings = _url(initial_window_size="5000", initial_max_stream_data_bidi_remote="9000")
    first = h3_settings(settings, server=False).transport
    assert (first.max_stream_data_bidi_local, first.max_stream_data_bidi_remote) == (5000, 9000)
    second = h3_settings(
        settings.update_parameters({"initial-max-stream-data-bidi-local": "2000"}), server=False
    ).transport
    assert (second.max_stream_data_bidi_local, second.max_stream_data_bidi_remote) == (2000, 9000)
    assert second.max_stream_window is None
    with pytest.raises(ValueError, match="initial-max-stream-data-bidi-local"):
        h3_settings(_url(initial_max_stream_data_bidi_local="0"), server=False)
