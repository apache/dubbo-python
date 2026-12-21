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

import csv
import ssl
from pathlib import Path

import attrs
import pytest

from dubbo.config import (
    ApplicationConfig,
    ConfigError,
    ConsumerConfig,
    CorsConfig,
    DubboConfig,
    DubboProtocolConfig,
    Http3Config,
    MetadataReportConfig,
    MethodConfig,
    OpenAPIConfig,
    ProtocolConfig,
    ProviderConfig,
    ReferenceConfig,
    RegistryConfig,
    RegistryMode,
    RestConfig,
    ServiceConfig,
    ShutdownConfig,
    TLSConfig,
    TripleConfig,
)
from dubbo.config.urls import (
    direct_urls,
    internal_service_urls,
    local_service_url,
    reference_registries,
    reference_url,
    service_registries,
    service_urls,
)
from dubbo.extension import ApplicationScope
from dubbo.registry.consumer import Consumer
from dubbo.rpc.definition import Method, Service
from dubbo.rpc.invocation import method_timeout
from dubbo.url import (
    ADVERTISED_PORT,
    APPLICATION_SCOPE,
    METADATA_CONSUMER_URL,
    METADATA_REPORT_URL,
    SSL_CONTEXT,
    URL,
)

SCOPE = ApplicationScope()
REGISTRIES = {
    "zk": RegistryConfig(address="zookeeper://zk:2181"),
    "nacos": RegistryConfig(address="nacos://n:8848", subscribe=False),
}


def _registry_with(config: DubboConfig) -> URL:
    registries = {"zk": RegistryConfig(address="zookeeper://zk:2181")}
    named = attrs.evolve(config, application=ApplicationConfig(name="users"), registries=registries)
    [registry] = service_registries(named, "Users", SCOPE)
    return registry


def _service(interface: str, *methods: str) -> Service:
    return Service(interface=interface, methods=[Method(name=name, request=(), response=None) for name in methods])


def test_a_service_takes_the_providers_settings_under_its_own():
    config = DubboConfig(
        application=ApplicationConfig(name="users"),
        registries=REGISTRIES,
        protocols={"tri": ProtocolConfig(name="tri", port=50051, triple=TripleConfig(compressor="gzip"))},
        provider=ProviderConfig(
            version="1.0",
            timeout=3,
            filters=("log",),
            registries=("zk",),
            services={"Users": ServiceConfig(group="beta", methods={"getUser": MethodConfig(timeout=10)})},
        ),
    )

    assert service_urls(config, _service("Users", "getUser", "rename"), SCOPE) == [
        URL(
            protocol="tri",
            host="0.0.0.0",
            port=50051,
            path="Users",
            parameters={
                "triple.compressor": "gzip",
                "application": "users",
                "group": "beta",
                "version": "1.0",
                "timeout": "3000",
                "service.filter": "log",
                "getUser.timeout": "10000",
            },
        ),
    ]
    registries = service_registries(config, "Users", SCOPE)
    assert registries == [URL.parse("zookeeper://zk:2181")]
    assert registries[0].attributes[APPLICATION_SCOPE] is SCOPE


@pytest.mark.parametrize("override", [0.25, None])
def test_method_settings_survive_the_merge_of_provider_and_reference_urls(override):
    with Path(__file__).with_name("data").joinpath("orders.csv").open(newline="") as capture:
        rows = {row["override"]: row for row in csv.DictReader(capture)}
    expected = rows["" if override is None else str(round(override * 1000))]
    orders = _service("api.Orders", "getOrder", "createOrder")
    provider = DubboConfig(
        application=ApplicationConfig(name="orders", version="2026.1"),
        protocols={"tri": ProtocolConfig(port=50051), "dubbo": ProtocolConfig(port=20880)},
        provider=ProviderConfig(
            timeout=2,
            services={
                orders.interface: ServiceConfig(
                    group="retail", version="1.0", timeout=1.5, methods={"getOrder": MethodConfig(timeout=0.8)}
                )
            },
        ),
    )
    reference = ReferenceConfig(
        group="retail",
        version="1.0",
        protocol="tri",
        timeout=0.6,
        methods={"getOrder": MethodConfig(timeout=override, retries=1), "createOrder": MethodConfig(retries=0)},
    )
    caller = DubboConfig(
        application=ApplicationConfig(name="checkout", version="2.0"),
        consumer=ConsumerConfig(timeout=1, references={orders.interface: reference}),
    )

    tri, dubbo = service_urls(provider, orders, SCOPE)
    url = reference_url(caller, orders, SCOPE)
    consumer = Consumer(interface=url.path, group=reference.group, version=reference.version, parameters=url.parameters)
    call = consumer.prepare(tri)
    peer = consumer.direct(URL.parse("tri://host:50051/api.Orders?timeout=1500"))

    assert consumer.prepare(dubbo) is None
    assert call is not None
    assert tri.parameters["application.version"] == expected["provider_app"]
    assert tri.parameters["version"] == expected["service_version"]
    assert tri.parameters["timeout"] == expected["service_timeout"]
    assert tri.parameters["getOrder.timeout"] == expected["method_timeout"]
    assert call.parameters["application.version"] == expected["consumer_app"]
    assert call.parameters["version"] == expected["call_version"]
    assert call.parameters["timeout"] == expected["call_timeout"]
    assert method_timeout(call, "getOrder") == int(expected["discovered"]) / 1000
    assert method_timeout(peer, "getOrder") == int(expected["direct"]) / 1000
    assert method_timeout(call, "createOrder") == int(expected["create_timeout"]) / 1000
    assert call.parameters["getOrder.retries"] == expected["get_retries"]
    assert call.parameters["createOrder.retries"] == expected["create_retries"]


def test_method_defaults_apply_to_matching_services_only_and_keep_explicit_zero_and_false():
    service = _service("Orders", "get")
    defaults = {
        "get": MethodConfig(timeout=2, retries=4, sticky=True, weight=80, executes=5),
        "search": MethodConfig(timeout=1),
    }
    config = DubboConfig(
        application=ApplicationConfig(parameters={"region": "east"}),
        provider=ProviderConfig(
            deprecated=True,
            methods=defaults,
            services={"Orders": ServiceConfig(deprecated=False, methods={"get": MethodConfig(weight=0)})},
        ),
        consumer=ConsumerConfig(
            protocol="dubbo",
            provided_by=("orders",),
            methods=defaults,
            references={
                "Orders": ReferenceConfig(
                    parameters={"protocol": "tri", "region": "west"},
                    methods={"get": MethodConfig(retries=0, sticky=False)},
                )
            },
        ),
    )

    [served] = service_urls(config, service, SCOPE)
    called = reference_url(config, service, SCOPE)

    assert (served.parameters["get.weight"], served.parameters["deprecated"]) == ("0", "false")
    assert (served.parameters["region"], served.parameters["get.executes"]) == ("east", "5")
    assert "search.timeout" not in served.parameters
    assert called.parameters == {
        "protocol": "tri",
        "provided-by": "orders",
        "region": "west",
        "get.timeout": "2000",
        "get.retries": "0",
        "get.sticky": "false",
    }
    assert "search.timeout" in reference_url(config, service, SCOPE, generic=True).parameters


def test_plain_http_settings_reach_the_service_urls_after_rest():
    cors = CorsConfig(allowed_origins=("https://a.example", "https://b.example"), allow_credentials=True, max_age=60)
    openapi = OpenAPIConfig(enabled=True, info_title="Shop", settings={"swagger-ui.cdn": "https://cdn.internal"})
    triple = TripleConfig(rest=RestConfig(enabled=True, enable_default_mapping=False, cors=cors, openapi=openapi))
    config = DubboConfig(
        application=ApplicationConfig(name="users"),
        protocols={"tri": ProtocolConfig(name="tri", port=50051, triple=triple)},
    )

    (url,) = service_urls(config, _service("Users"), SCOPE)

    assert url.parameters["triple.rest.enabled"] == "true"
    assert url.parameters["triple.rest.enable-default-mapping"] == "false"
    assert url.parameters["triple.rest.cors.allowed-origins"] == "https://a.example,https://b.example"
    assert url.parameters["triple.rest.cors.allow-credentials"] == "true"
    assert url.parameters["triple.rest.cors.max-age"] == "60"
    assert "triple.rest.cors.allowed-methods" not in url.parameters
    assert url.parameters["triple.rest.openapi.enabled"] == "true"
    assert url.parameters["triple.rest.openapi.info-title"] == "Shop"
    assert url.parameters["triple.rest.openapi.settings.swagger-ui.cdn"] == "https://cdn.internal"


def test_a_protocol_without_a_name_serves_the_protocol_its_key_names():
    config = DubboConfig(
        protocols={"tri": ProtocolConfig(port=50051), "public": ProtocolConfig(name="tri", port=50052)},
    )

    urls = [*service_urls(config, _service("Users"), SCOPE), *internal_service_urls(config, ["Users"], SCOPE).values()]

    assert [(url.protocol, url.port) for url in urls] == [("tri", 50051), ("tri", 50052), ("tri", 50051)]


def test_each_protocol_advertises_its_own_port_else_that_of_the_application():
    config = DubboConfig(
        application=ApplicationConfig(name="users", advertised_port=40000),
        protocols={
            "tri": ProtocolConfig(name="tri", advertised_port=30051),
            "dubbo": ProtocolConfig(name="dubbo"),
            "rest": ProtocolConfig(name="rest", advertised_port=8080),
        },
    )

    urls = [*service_urls(config, _service("Users"), SCOPE), *internal_service_urls(config, ["Users"], SCOPE).values()]

    assert [(url.protocol, url.attributes[ADVERTISED_PORT]) for url in urls] == [
        ("tri", 30051),
        ("dubbo", 40000),
        ("rest", 8080),
    ] * 2
    unset = DubboConfig(application=ApplicationConfig(name="users"))
    assert ADVERTISED_PORT not in service_urls(unset, _service("Users"), SCOPE)[0].attributes


def test_a_reference_overrides_the_connection_and_forking_defaults():
    config = DubboConfig(
        consumer=ConsumerConfig(
            init=False,
            lazy=True,
            connect_timeout=0.5,
            cluster="forking",
            forks=2,
            reconnect_interval=0.75,
            references={"Users": ReferenceConfig(init=True, lazy=False, forks=0, reconnect=False)},
        )
    )
    url = reference_url(config, _service("Users"), SCOPE)
    assert url.parameters == {
        "lazy": "false",
        "connect-timeout": "500",
        "cluster": "forking",
        "forks": "0",
        "reconnect": "false",
        "reconnect.interval": "750",
    }


def test_a_reference_takes_the_consumers_settings_and_its_subscribing_registries():
    config = DubboConfig(
        application=ApplicationConfig(name="orders", advertised_host="10.0.0.1"),
        registries=REGISTRIES,
        consumer=ConsumerConfig(
            retries=1, references={"Users": ReferenceConfig(check=False, methods={"rename": MethodConfig(retries=0)})}
        ),
    )

    url = reference_url(config, _service("Users", "getUser", "rename"), SCOPE)

    assert url == URL(
        protocol="consumer",
        host="10.0.0.1",
        path="Users",
        parameters={"application": "orders", "retries": "1", "check": "false", "rename.retries": "0"},
    )
    assert url.attributes[APPLICATION_SCOPE] is SCOPE
    assert direct_urls(config, url) == []
    assert reference_registries(config, "Users", SCOPE) == [URL.parse("zookeeper://zk:2181")]


@pytest.mark.parametrize(
    "settings",
    [{"protocol": "tri"}, {"parameters": {"protocol": "tri"}}, {"protocol": "tri", "parameters": {"protocol": "tri"}}],
)
def test_a_reference_selects_the_protocol_by_field_or_parameter(settings):
    config = DubboConfig(consumer=ConsumerConfig(references={"Users": ReferenceConfig(**settings)}))

    assert reference_url(config, _service("Users"), SCOPE).parameters["protocol"] == "tri"


def test_an_empty_protocol_selection_cannot_allow_all_providers():
    with pytest.raises(ValueError, match="protocol needs at least one protocol name"):
        ReferenceConfig(protocol=" , ")


def test_a_reference_rejects_conflicting_protocols():
    with pytest.raises(ValueError, match="protocol"):
        ReferenceConfig(protocol="tri", parameters={"protocol": "dubbo"})


def test_a_direct_reference_calls_its_urls_with_the_tags_they_are_written_with():
    reference = ReferenceConfig(urls=("tri://10.0.0.5:50051", "tri://10.0.0.6:50051?dubbo.tag=blue"), tag="gray")
    config = DubboConfig(consumer=ConsumerConfig(references={"Users": reference}))

    url = reference_url(config, _service("Users"), SCOPE)

    assert url.parameters["dubbo.tag"] == "gray"
    assert [direct.parameters.get("dubbo.tag") for direct in direct_urls(config, url)] == [None, "blue"]


def test_a_direct_reference_names_its_urls_as_written_with_the_service_as_their_path():
    reference = ReferenceConfig(urls=("tri://10.0.0.5:50051?timeout=1&a=b", "tri://10.0.0.6:1/other"), timeout=2)
    config = DubboConfig(consumer=ConsumerConfig(references={"Users": reference}))

    url = reference_url(config, _service("Users"), SCOPE)

    assert direct_urls(config, url) == [
        URL.parse("tri://10.0.0.5:50051/Users?timeout=1&a=b"),
        URL.parse("tri://10.0.0.6:1/other"),
    ]


def test_reference_triple_parameters_merge_key_by_key_over_the_consumers():
    reference = ReferenceConfig(urls=("tri://h:1",), triple=TripleConfig(parameters={"b": "reference", "c": "x"}))
    config = DubboConfig(
        consumer=ConsumerConfig(
            triple=TripleConfig(compressor="gzip", connect_timeout=1.5, parameters={"a": "consumer", "b": "consumer"}),
            references={"Users": reference},
        ),
    )

    parameters = reference_url(config, _service("Users"), SCOPE).parameters

    assert parameters == {
        "triple.a": "consumer",
        "triple.b": "reference",
        "triple.c": "x",
        "triple.compressor": "gzip",
        "triple.connect-timeout": "1500",
    }


def test_reference_http3_settings_merge_field_by_field_over_the_consumers():
    reference = ReferenceConfig(urls=("tri://h:1",), triple=TripleConfig(http3=Http3Config(negotiation=False)))
    config = DubboConfig(
        consumer=ConsumerConfig(
            triple=TripleConfig(http3=Http3Config(enabled=True, idle_timeout=5)), references={"Users": reference}
        ),
    )

    parameters = reference_url(config, _service("Users"), SCOPE).parameters

    assert parameters == {
        "triple.http3.enabled": "true",
        "triple.http3.idle-timeout": "5000",
        "triple.http3.negotiation": "false",
    }


def test_a_direct_reference_discovers_only_in_the_registries_it_selects_itself():
    registries = {"zk": RegistryConfig(address="zookeeper://zk:2181")}
    reference = ReferenceConfig(urls=("tri://h:1",))
    config = DubboConfig(
        application=ApplicationConfig(name="orders"),
        registries=registries,
        consumer=ConsumerConfig(registries=("zk",), references={"Users": reference}),
    )
    assert direct_urls(config, reference_url(config, _service("Users"), SCOPE)) == [URL.parse("tri://h:1/Users")]
    assert reference_registries(config, "Users", SCOPE) == []

    reference = ReferenceConfig(urls=("tri://h:1",), registries=("zk",))
    config = DubboConfig(
        application=ApplicationConfig(name="orders"),
        registries=registries,
        consumer=ConsumerConfig(references={"Users": reference}),
    )
    assert reference_registries(config, "Users", SCOPE) == [URL.parse("zookeeper://zk:2181")]


def test_internal_services_take_the_settings_of_the_protocols_of_the_services_but_not_of_the_provider():
    config = DubboConfig(
        application=ApplicationConfig(name="users"),
        protocols={
            "spare": ProtocolConfig(name="tri", port=50050),
            "tri": ProtocolConfig(name="tri", port=50051, triple=TripleConfig(compressor="gzip")),
            "other-tri": ProtocolConfig(name="tri", port=50052),
            "dubbo": ProtocolConfig(name="dubbo", port=20880, dubbo=DubboProtocolConfig(payload=1024)),
        },
        provider=ProviderConfig(timeout=3, filters=("log",), token=True, protocols=("tri", "other-tri", "dubbo")),
    )

    urls = internal_service_urls(config, ["Users"], SCOPE)

    assert urls == {
        "tri": URL(
            protocol="tri",
            host="0.0.0.0",
            port=50051,
            parameters={"triple.compressor": "gzip", "application": "users"},
        ),
        "dubbo": URL(
            protocol="dubbo", host="0.0.0.0", port=20880, parameters={"payload": "1024", "application": "users"}
        ),
    }
    assert urls["tri"].attributes == {APPLICATION_SCOPE: SCOPE}


def test_registration_mode_and_report_selection_are_resolved_per_registry():
    config = DubboConfig(
        application=ApplicationConfig(name="orders", register_mode=RegistryMode.INSTANCE),
        registries={
            "east": RegistryConfig(address="zookeeper://east", use_as_metadata_center=True),
            "west": RegistryConfig(address="nacos://west?register-mode=all", use_as_metadata_center=False),
            "test": RegistryConfig(address="zookeeper://test", mode=RegistryMode.INTERFACE),
        },
        metadata_reports={"test": MetadataReportConfig(address="nacos://shared", timeout=0.5)},
    )

    east, west, test = service_registries(config, "Orders", SCOPE)
    assert [url.parameters["register-mode"] for url in (east, west, test)] == ["instance", "all", "interface"]
    assert METADATA_REPORT_URL not in east.attributes
    assert west.attributes[METADATA_REPORT_URL] == URL.parse("zookeeper://east")
    assert test.attributes[METADATA_REPORT_URL] == URL.parse("nacos://shared?timeout=500")
    assert reference_registries(config, "Orders", SCOPE)[1].attributes[METADATA_REPORT_URL] == URL.parse(
        "zookeeper://east"
    )


def test_named_reports_are_shared_by_providers_and_consumers_of_one_registry_only():
    config = DubboConfig(
        application=ApplicationConfig(name="orders"),
        registries={
            "east": RegistryConfig(address="zookeeper://east"),
            "west": RegistryConfig(address="nacos://west", cluster="failfast"),
        },
        metadata_reports={"east": MetadataReportConfig(address="zookeeper://east-meta")},
        metadata_report=MetadataReportConfig(address="nacos://shared"),
    )
    for resolve in (service_registries, reference_registries):
        east, west = resolve(config, "Orders", SCOPE)
        assert west.parameters["cluster"] == "failfast"
        assert east.attributes[METADATA_REPORT_URL] == URL.parse("zookeeper://east-meta")
        assert west.attributes[METADATA_REPORT_URL] == URL.parse("nacos://shared")


def test_export_and_registration_have_independent_scopes():
    config = DubboConfig(
        protocols={"tri": ProtocolConfig(register=False), "dubbo": ProtocolConfig(serialization="hessian2")},
        provider=ProviderConfig(
            export=False,
            services={
                "Users": ServiceConfig(export=True, owner="ops"),
                "Orders": ServiceConfig(export=True, register=False),
            },
        ),
    )

    assert service_urls(config, _service("Internal"), SCOPE) == []
    tri, dubbo = service_urls(config, _service("Users"), SCOPE)
    assert tri.parameters == {"register": "false", "owner": "ops"}
    assert dubbo.parameters == {"serialization": "hessian2", "owner": "ops"}
    assert [url.parameters["register"] for url in service_urls(config, _service("Orders"), SCOPE)] == ["false", "false"]
    assert "serialization" not in internal_service_urls(config, ["Orders"], SCOPE)["dubbo"].parameters


def test_registries_name_the_metadata_report_set_apart_from_them():
    registries = {"zk": RegistryConfig(address="zookeeper://zk:2181")}
    config = DubboConfig(application=ApplicationConfig(name="orders"), registries=registries)
    assert METADATA_REPORT_URL not in service_registries(config, "Users", SCOPE)[0].attributes

    report = MetadataReportConfig(address="zookeeper://meta:2181", group="g", parameters={"timeout": "500"})
    config = DubboConfig(application=ApplicationConfig(name="orders"), registries=registries, metadata_report=report)
    [registry] = reference_registries(config, "Users", SCOPE)

    named = registry.attributes[METADATA_REPORT_URL]
    assert named == URL.parse("zookeeper://meta:2181?group=g&timeout=500")
    assert named.attributes[APPLICATION_SCOPE] is SCOPE


def test_a_reference_needs_urls_or_a_registry_it_subscribes_to():
    with pytest.raises(ConfigError, match="needs urls"):
        reference_registries(DubboConfig(), "Users", SCOPE)

    config = DubboConfig(application=ApplicationConfig(name="orders"), registries={"nacos": REGISTRIES["nacos"]})
    with pytest.raises(ConfigError, match="subscribes to none of its registries"):
        reference_registries(config, "Users", SCOPE)


def test_settings_reject_methods_the_service_does_not_have():
    config = DubboConfig(
        provider=ProviderConfig(services={"Users": ServiceConfig(methods={"get_user": MethodConfig(timeout=1)})}),
        consumer=ConsumerConfig(references={"Users": ReferenceConfig(methods={"nope": MethodConfig(timeout=1)})}),
    )

    with pytest.raises(ConfigError, match="service 'Users' configures methods it does not have: get_user"):
        service_urls(config, _service("Users", "getUser"), SCOPE)
    with pytest.raises(ConfigError, match="reference 'Users' configures methods it does not have: nope"):
        reference_url(config, _service("Users", "getUser"), SCOPE)


def test_triple_settings_stay_after_their_prefix_apart_from_the_service_identity():
    reference = ReferenceConfig(urls=("tri://h:1",), group="a", triple=TripleConfig(parameters={"group": "b"}))
    config = DubboConfig(consumer=ConsumerConfig(references={"Users": reference}))

    parameters = reference_url(config, _service("Users"), SCOPE).parameters

    assert (parameters["group"], parameters["triple.group"]) == ("a", "b")


def test_dubbo_protocol_settings_reach_the_service_urls():
    settings = DubboProtocolConfig(payload=1024, heartbeat=30, heartbeat_timeout=90, max_concurrent_calls=50)
    dubbo_protocol = ProtocolConfig(name="dubbo", dubbo=settings)
    config = DubboConfig(protocols={"d": dubbo_protocol})

    (served,) = service_urls(config, _service("Users"), SCOPE)

    assert {key: served.parameters[key] for key in ("payload", "heartbeat", "heartbeat.timeout")} == {
        "payload": "1024",
        "heartbeat": "30000",
        "heartbeat.timeout": "90000",
    }
    assert served.parameters["max-concurrent-calls"] == "50"


def test_the_parameters_of_a_protocol_reach_its_service_urls_below_its_settings():
    dubbo = DubboProtocolConfig(payload=1024)
    protocol = ProtocolConfig(name="custom", dubbo=dubbo, parameters={"custom.window": "8", "payload": "1"})
    config = DubboConfig(protocols={"c": protocol})

    (served,) = service_urls(config, _service("Users"), SCOPE)

    assert (served.parameters["custom.window"], served.parameters["payload"]) == ("8", "1024")


def test_the_shutdown_grace_reaches_both_sides_as_shutwait():
    config = DubboConfig(shutdown=ShutdownConfig(grace=2.5))

    (served,) = service_urls(config, _service("Users"), SCOPE)
    referred = reference_url(config, _service("Users"), SCOPE)

    assert served.parameters["shutwait"] == referred.parameters["shutwait"] == "2500"
    assert "shutwait" not in reference_url(DubboConfig(), _service("Users"), SCOPE).parameters


def test_tls_files_reach_both_sides_and_each_context_its_own():
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    client_context = ssl.create_default_context()
    tls = TLSConfig(certfile="c.pem", cafile="ca.pem", server_context=server_context, client_context=client_context)
    reference = ReferenceConfig(urls=("tri://10.0.0.5:50051",))
    config = DubboConfig(tls=tls, consumer=ConsumerConfig(references={"Users": reference}))
    files = {"ssl-enabled": "true", "tls-cert-file": "c.pem", "ca-cert-file": "ca.pem"}

    (served,) = service_urls(config, _service("Users"), SCOPE)
    referred = reference_url(config, _service("Users"), SCOPE)

    assert files.items() <= served.parameters.items()
    assert served.attributes[SSL_CONTEXT] is server_context
    assert files.items() <= referred.parameters.items()
    assert referred.attributes[SSL_CONTEXT] is client_context
    internal = internal_service_urls(config, ["Users"], SCOPE)["tri"]
    assert files.items() <= internal.parameters.items()
    assert internal.attributes[SSL_CONTEXT] is server_context
    # The MetadataService of instances is called as the references call.
    metadata_consumer = _registry_with(config).attributes[METADATA_CONSUMER_URL]
    assert files.items() <= metadata_consumer.parameters.items()
    assert metadata_consumer.attributes[SSL_CONTEXT] is client_context
    assert "ssl-enabled" not in reference_url(DubboConfig(), _service("Users"), SCOPE).parameters


def test_a_token_of_true_is_one_random_token_for_all_protocols_and_one_of_false_none():
    protocols = {"a": ProtocolConfig(name="tri", port=1), "b": ProtocolConfig(name="tri", port=2)}
    services = {"Orders": ServiceConfig(token=False), "Items": ServiceConfig(token="s3")}
    config = DubboConfig(protocols=protocols, provider=ProviderConfig(token=True, services=services))

    first, second = (url.parameters["token"] for url in service_urls(config, _service("Users"), SCOPE))
    assert first == second
    assert len(first) == 32
    assert service_urls(config, _service("Users"), SCOPE)[0].parameters["token"] != first
    assert all("token" not in url.parameters for url in service_urls(config, _service("Orders"), SCOPE))
    assert service_urls(config, _service("Items"), SCOPE)[0].parameters["token"] == "s3"


def test_governance_settings_and_parameters_reach_the_urls_below_the_fields():
    method = MethodConfig(tps=2, deprecated=False, actives=1)
    service = ServiceConfig(
        executes=4, deprecated=True, serialization="json", parameters={"b": "service"}, methods={"getUser": method}
    )
    provider = ProviderConfig(accesslog=True, tps=10, tps_interval=1.5, parameters={"a": "provider", "b": "provider"})
    reference = ReferenceConfig(urls=("tri://h:1",), parameters={"d": "reference"}, methods={"getUser": method})
    config = DubboConfig(
        provider=attrs.evolve(provider, services={"Users": service}),
        consumer=ConsumerConfig(
            actives=3, serialization="json", parameters={"c": "consumer"}, references={"Users": reference}
        ),
    )

    (served,) = service_urls(config, _service("Users", "getUser"), SCOPE)
    referred = reference_url(config, _service("Users", "getUser"), SCOPE)

    assert {
        "accesslog": "true",
        "tps": "10",
        "tps.interval": "1500",
        "executes": "4",
        "deprecated": "true",
        "getUser.tps": "2",
        "getUser.deprecated": "false",
        "serialization": "json",
        "a": "provider",
        "b": "service",
    }.items() <= served.parameters.items()
    assert {
        "actives": "3",
        "getUser.actives": "1",
        "serialization": "json",
        "c": "consumer",
        "d": "reference",
    }.items() <= referred.parameters.items()
    with pytest.raises(ValueError, match="set the timeout field instead of the 'timeout' parameter"):
        ServiceConfig(parameters={"timeout": "1"})


def test_a_reference_leaves_out_the_settings_of_methods_that_only_providers_read():
    method = MethodConfig(retries=1, loadbalance="first", weight=5, deprecated=True, tps=1)
    reference = ReferenceConfig(urls=("tri://h:1",), methods={"getUser": method})
    service = ServiceConfig(methods={"getUser": method})
    config = DubboConfig(
        provider=ProviderConfig(services={"Users": service}), consumer=ConsumerConfig(references={"Users": reference})
    )

    (served,) = service_urls(config, _service("Users", "getUser"), SCOPE)
    referred = reference_url(config, _service("Users", "getUser"), SCOPE)

    assert {
        "getUser.weight": "5",
        "getUser.deprecated": "true",
        "getUser.tps": "1",
    }.items() <= served.parameters.items()
    assert {key for key in referred.parameters if key.startswith("getUser.")} == {
        "getUser.retries",
        "getUser.loadbalance",
    }


def test_filter_lists_append_and_an_empty_list_clears_inherited_names():
    config = DubboConfig(
        consumer=ConsumerConfig(
            filters=("trace",),
            attempt_filters=("attempt",),
            references={
                "Users": ReferenceConfig(filters=("custom", "-trace"), attempt_filters=()),
            },
        ),
        provider=ProviderConfig(filters=("first",), services={"Users": ServiceConfig(filters=("last",))}),
    )
    reference = reference_url(config, _service("Users"), SCOPE)
    assert reference.parameters["reference.filter"] == "trace,custom,-trace"
    assert reference.parameters["reference.attempt-filter"] == ""
    [provider] = service_urls(config, _service("Users"), SCOPE)
    assert provider.parameters["service.filter"] == "first,last"


def test_tls_role_specific_material_and_passwords_stay_on_their_own_side():
    tls = TLSConfig(
        server_certfile="server.pem",
        server_keyfile="s.key",
        server_key_password="server-secret",
        client_certfile="client.pem",
        client_keyfile="c.key",
        client_key_password="client-secret",
    )
    config = DubboConfig(tls=tls)
    [served] = service_urls(config, _service("Users"), SCOPE)
    caller = reference_url(config, _service("Users"), SCOPE)
    assert served.parameters["tls-cert-file"] == "server.pem"
    assert caller.parameters["tls-cert-file"] == "client.pem"
    for url in (served, caller, internal_service_urls(config, ["Users"], SCOPE)["tri"]):
        assert "-secret" not in url.render_as_string(hide_secrets=False)
        assert "-secret" not in repr(url.attributes)
    assert "-secret" not in repr(config)


def test_a_service_overrides_the_provider_defaults_for_export_and_registration():
    config = DubboConfig(
        application=ApplicationConfig(name="warehouse"),
        protocols={"first": ProtocolConfig(name="tri"), "second": ProtocolConfig(name="dubbo")},
        registries={
            "one": RegistryConfig(address="zookeeper://host:1"),
            "two": RegistryConfig(address="zookeeper://host:2"),
        },
        provider=ProviderConfig(
            protocols=("first",),
            registries=("one",),
            weight=1,
            layer="storage",
            services={
                "Users": ServiceConfig(
                    protocols=("second",), registries=("two",), weight=5, document="https://example.org/service"
                )
            },
        ),
    )
    (service,) = service_urls(config, _service("Users"), SCOPE)
    assert (service.protocol, service.parameters["weight"]) == ("dubbo", "5")
    assert (service.parameters["layer"], service.parameters["document"]) == ("storage", "https://example.org/service")
    assert [url.port for url in service_registries(config, "Users", SCOPE)] == [2]
    assert service_urls(config, _service("Else"), SCOPE)[0].protocol == "tri"


def test_the_metadata_service_protocol_of_a_consumer_only_application_does_not_pin_references():
    application = ApplicationConfig(name="warehouse", register_consumer=True, metadata_service_protocol="dubbo")
    config = DubboConfig(application=application)
    assert list(internal_service_urls(config, [], SCOPE)) == ["dubbo"]
    assert "protocol" not in reference_url(config, _service("Users"), SCOPE).parameters


def test_mesh_service_address_is_independent_of_registry_namespace(monkeypatch):
    monkeypatch.setenv("POD_NAMESPACE", "pod")
    monkeypatch.setenv("CLUSTER_DOMAIN", "example.cluster")
    config = DubboConfig(
        application=ApplicationConfig(name="web"),
        registries=REGISTRIES,
        consumer=ConsumerConfig(
            mesh_enable=True,
            provided_by=("orders",),
            references={
                "Users": ReferenceConfig(provider_namespace="team", provider_port=9080),
                "Explicit": ReferenceConfig(urls=("tri://127.0.0.1:5",)),
            },
        ),
    )
    for name, host, port in [
        ("Users", "orders.team.svc.example.cluster", 9080),
        ("Default", "orders.pod.svc.example.cluster", 80),
        ("Explicit", "127.0.0.1", 5),
    ]:
        (endpoint,) = direct_urls(config, reference_url(config, _service(name), SCOPE))
        assert (endpoint.protocol, endpoint.host, endpoint.port) == ("tri", host, port)
        assert reference_registries(config, name, SCOPE) == []


@pytest.mark.parametrize("apps", [None, ("a", "b"), ("a/b",), ("x.y",)])
def test_mesh_service_names_are_unambiguous_dns_labels(apps):
    config = DubboConfig(consumer=ConsumerConfig(mesh_enable=True, provided_by=apps))
    with pytest.raises(ConfigError, match="mesh"):
        direct_urls(config, reference_url(config, _service("Users"), SCOPE))


def test_method_parameters_follow_each_side_and_precedence_without_bypassing_declared_fields():
    defaults = MethodConfig(parameters={"custom": "base", "another": "0"})
    config = DubboConfig(
        application=ApplicationConfig(owner="app"),
        provider=ProviderConfig(methods={"get": defaults}),
        consumer=ConsumerConfig(
            owner="default",
            methods={"get": defaults},
            references={
                "Orders": ReferenceConfig(
                    owner="checkout", methods={"get": MethodConfig(parameters={"custom": "override"})}
                )
            },
        ),
    )
    orders = _service("Orders", "get")
    [served] = service_urls(config, orders, SCOPE)
    referred = reference_url(config, orders, SCOPE)
    assert served.parameters["get.custom"] == "base"
    assert served.parameters["owner"] == "app"
    assert referred.parameters["owner"] == "checkout"
    assert referred.parameters["get.custom"] == "override"
    assert referred.parameters["get.another"] == "0"
    with pytest.raises(ValueError, match="set the weight field"):
        MethodConfig(parameters={"weight": "1"})


def test_triple_choices_respect_scope_across_typed_and_raw_settings():
    service = _service("Orders", "get")
    config = DubboConfig(consumer=ConsumerConfig(content_type="application/grpc+json"))
    assert reference_url(config, service, SCOPE).parameters["tri.content-type"] == "application/grpc+json"
    consumer = ConsumerConfig(
        content_type="application/proto",
        methods={"get": MethodConfig(content_type="application/grpc")},
        references={
            "Orders": ReferenceConfig(
                parameters={"tri.content-type": "application/json", "get.tri.content-type": "application/grpc+json"}
            )
        },
    )
    options = reference_url(attrs.evolve(config, consumer=consumer), service, SCOPE).parameters
    assert options["tri.content-type"] == "application/json"
    assert options["get.tri.content-type"] == "application/grpc+json"
    bad = ConsumerConfig(content_type="application/json", parameters={"tri.content-type": "application/grpc"})
    with pytest.raises(ConfigError, match=r"conflicting settings for tri\.content-type"):
        reference_url(attrs.evolve(config, consumer=bad), service, SCOPE)


def test_service_cannot_overwrite_an_outer_raw_allow_list():
    config = DubboConfig(
        protocols={"tri": ProtocolConfig(parameters={"tri.content-types": "application/json"})},
        provider=ProviderConfig(
            services={"Orders": ServiceConfig(parameters={"tri.content-types": "application/proto"})}
        ),
    )
    with pytest.raises(ConfigError, match="no common Triple content type"):
        service_urls(config, _service("Orders", "get"), SCOPE)


@pytest.mark.parametrize(
    ("scope", "protocols", "local"),
    [
        (None, ["tri"], False),
        ("remote", ["tri"], False),
        ("both", ["tri"], True),
        ("local", [], True),
        ("none", [], False),
    ],
    ids=["unset", "remote", "both", "local", "none"],
)
def test_the_scope_of_a_service_selects_its_protocols_and_its_local_url(scope, protocols, local):
    config = DubboConfig(
        protocols={"tri": ProtocolConfig()}, provider=ProviderConfig(services={"Users": ServiceConfig(scope=scope)})
    )

    served = service_urls(config, _service("Users"), SCOPE)
    in_process = local_service_url(config, _service("Users"), SCOPE)

    assert ([url.protocol for url in served], in_process is not None) == (protocols, local)


def test_the_local_url_of_a_service_carries_its_settings_on_no_protocol_or_address():
    service = ServiceConfig(scope="local", group="red", timeout=2, filters=("audit",), token=True)
    config = DubboConfig(
        protocols={"tri": ProtocolConfig(port=50051)},
        provider=ProviderConfig(filters=("trace",), services={"Users": service}),
        shutdown=ShutdownConfig(grace=4),
    )

    url = local_service_url(config, _service("Users"), SCOPE)

    assert url is not None
    token = url.parameters["token"]
    assert (url.protocol, url.host, url.port, url.path, url.scope) == ("local", None, None, "Users", SCOPE)
    assert len(token) == 32
    assert url.parameters == {
        "group": "red",
        "timeout": "2000",
        "service.filter": "trace,audit",
        "shutwait": "4000",
        "token": token,
    }


def test_the_local_url_of_a_service_takes_the_provider_method_defaults_of_its_own_methods():
    methods = {"get": MethodConfig(timeout=1), "absent": MethodConfig(timeout=3)}
    config = DubboConfig(provider=ProviderConfig(scope="local", methods=methods))

    url = local_service_url(config, _service("Users", "get"), SCOPE)

    assert url is not None
    assert (url.parameters.get("get.timeout"), url.parameters.get("absent.timeout")) == ("1000", None)


def test_a_service_that_is_not_exported_has_no_local_url():
    config = DubboConfig(provider=ProviderConfig(services={"Users": ServiceConfig(scope="local", export=False)}))

    assert local_service_url(config, _service("Users"), SCOPE) is None


def test_the_local_url_of_a_service_refuses_a_method_it_does_not_have():
    service = ServiceConfig(scope="local", methods={"absent": MethodConfig(timeout=1)})
    config = DubboConfig(provider=ProviderConfig(services={"Users": service}))

    with pytest.raises(ConfigError, match="configures methods it does not have: absent"):
        local_service_url(config, _service("Users", "getUser"), SCOPE)


def test_a_local_reference_is_marked_by_its_scope_and_discovers_in_no_registry():
    application = ApplicationConfig(name="orders")
    config = DubboConfig(
        application=application,
        registries=REGISTRIES,
        consumer=ConsumerConfig(references={"Users": ReferenceConfig(scope="local", timeout=2)}),
    )
    remote = DubboConfig(application=application, registries=REGISTRIES)

    url = reference_url(config, _service("Users"), SCOPE)

    assert (url.protocol, url.host, url.path) == ("consumer", None, "Users")
    assert (url.parameters["scope"], url.parameters["timeout"]) == ("local", "2000")
    assert reference_registries(config, "Users", SCOPE) == []
    assert "scope" not in reference_url(remote, _service("Users"), SCOPE).parameters
