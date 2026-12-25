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

import json
from types import SimpleNamespace
from typing import Annotated, Any

import pytest
from google.protobuf import descriptor_pool, message_factory
from google.protobuf.descriptor_pb2 import FieldDescriptorProto, FileDescriptorProto
from pydantic import BaseModel, Field, create_model

import dubbo
from dubbo._proto.org.apache.dubbo.metadata.metadata_service_v2_pb2 import ServiceInfoV2
from dubbo.protocol.served import ServedService
from dubbo.protocol.triple.rest.openapi import OpenAPI
from dubbo.protocol.triple.rest.routes import served_routes
from dubbo.protocol.triple.routes import served_methods
from dubbo.rpc.definition import Service
from dubbo.serialization.json import JsonSerialization
from dubbo.url import URL


def _openapi(query: str) -> OpenAPI | None:
    return OpenAPI.from_url(URL.parse(f"tri://127.0.0.1:1/x?{query}"))


def test_openapi_is_off_by_default() -> None:
    assert _openapi("rest.openapi.path=/docs") is None


def test_the_path_info_and_cdns_come_from_the_url() -> None:
    openapi = _openapi(
        "rest.openapi.enabled=true&rest.openapi.path=/docs/&rest.openapi.info-version=2"
        "&rest.openapi.settings.swagger-ui.cdn=https://cdn.internal/swagger/"
        "&rest.openapi.settings.redoc.cdn=https://cdn.internal/redoc"
    )

    swagger = openapi.respond(b"GET", b"/docs/swagger-ui/")[2]
    redoc = openapi.respond(b"GET", b"/docs/redoc/")[2]

    assert (openapi.path, openapi.info) == ("/docs", {"title": "Dubbo OpenAPI", "version": "2"})
    assert b'href="https://cdn.internal/swagger/swagger-ui.css"' in swagger
    assert b'src="https://cdn.internal/redoc/redoc.standalone.js"' in redoc
    assert openapi.respond(b"GET", b"/elsewhere") is None
    assert json.loads(openapi.respond(b"GET", b"/docs/openapi.json")[2])["paths"] == {}


def test_a_path_must_start_with_a_slash() -> None:
    with pytest.raises(ValueError, match="must start with '/'"):
        _openapi("rest.openapi.enabled=true&rest.openapi.path=docs")


def test_the_default_viewers_load_their_major_versions_that_work_outside_a_module_script() -> None:
    # ReDoc 3 bundles use `import.meta`, which a plain <script> cannot run.
    openapi = _openapi("rest.openapi.enabled=true&rest.openapi.path=/docs")

    swagger_ui = openapi.respond(b"GET", b"/docs/swagger-ui/")[2]
    redoc = openapi.respond(b"GET", b"/docs/redoc/")[2]

    assert b'src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js"' in swagger_ui
    assert b'src="https://cdn.jsdelivr.net/npm/redoc@2/bundles/redoc.standalone.js"' in redoc


class _Child(BaseModel):
    value: int = Field(validation_alias="inValue", serialization_alias="outValue")


class _Envelope(BaseModel):
    child: _Child


@dubbo.service("test.Documented")
class _Documented:
    @dubbo.post("/echo")
    async def echo(self, envelope: _Envelope) -> _Envelope:
        return envelope

    @dubbo.get("/odd", status_code=299)
    async def odd(self) -> str:
        return ""

    @dubbo.get("/services", body=None)
    async def find(self, service: ServiceInfoV2) -> ServiceInfoV2:
        return service


def _document() -> dict[str, Any]:
    return _document_of(_Documented())


def _document_of(instance: Any) -> dict[str, Any]:
    url = URL.parse("tri://127.0.0.1:1")
    definition = Service.from_implementation(instance)
    service = ServedService(interface=definition.interface, group="", version="", invoker=SimpleNamespace(invoke=None))
    json_serialization = JsonSerialization(url)
    openapi = OpenAPI(models=json_serialization.models, path="/docs", info={"title": "t", "version": "1"})
    served = served_methods(service, definition, json_serialization).values()
    openapi.update(
        [(method, served_routes(definition, method.method, json_serialization)) for method in served],
        default_mapping=False,
    )
    return json.loads(openapi.document())


def _resolve(document: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    return document["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]] if "$ref" in schema else schema


def test_a_model_whose_request_and_response_differ_has_a_schema_for_each() -> None:
    document = _document()
    operation = document["paths"]["/echo"]["post"]

    request = _resolve(document, operation["requestBody"]["content"]["application/json"]["schema"])
    response = _resolve(document, operation["responses"]["200"]["content"]["application/json"]["schema"])

    assert _resolve(document, request["properties"]["child"])["required"] == ["inValue"]
    assert _resolve(document, response["properties"]["child"])["required"] == ["outValue"]


def test_a_status_without_a_registered_phrase_is_described_by_its_number() -> None:
    assert _document()["paths"]["/odd"]["get"]["responses"] == {
        "299": {"description": "Status 299", "content": {"application/json": {"schema": {"type": "string"}}}}
    }


def test_a_map_of_the_request_message_is_a_deep_object_in_the_query() -> None:
    parameters = {each["name"]: each for each in _document()["paths"]["/services"]["get"]["parameters"]}

    assert parameters["params"]["style"] == "deepObject"
    assert parameters["params"]["explode"] is True
    assert "style" not in parameters["name"]


def test_an_operation_that_takes_input_also_answers_422_for_an_invalid_one() -> None:
    document = _document()

    responses = document["paths"]["/echo"]["post"]["responses"]
    error = _resolve(document, responses["422"]["content"]["application/json"]["schema"])
    detail = _resolve(document, error["properties"]["detail"]["items"])

    assert responses["422"]["description"] == "Validation Error"
    assert detail["required"] == ["loc", "msg", "type"]


def test_an_operation_without_input_answers_no_422() -> None:
    assert "422" not in _document()["paths"]["/odd"]["get"]["responses"]


class ValidationError(BaseModel):
    reason: str


class HTTPValidationError(BaseModel):
    code: int


@dubbo.service("test.Clashing")
class _Clashing:
    @dubbo.post("/report")
    async def report(self, error: ValidationError) -> HTTPValidationError:
        return HTTPValidationError(code=1)


def test_a_business_model_named_like_a_422_schema_is_kept_and_the_422_schema_takes_another_name() -> None:
    document = _document_of(_Clashing())
    schemas = document["components"]["schemas"]
    operation = document["paths"]["/report"]["post"]

    business_request = _resolve(document, operation["requestBody"]["content"]["application/json"]["schema"])
    business_response = _resolve(document, operation["responses"]["200"]["content"]["application/json"]["schema"])
    error = _resolve(document, operation["responses"]["422"]["content"]["application/json"]["schema"])
    detail = _resolve(document, error["properties"]["detail"]["items"])

    # The business models keep their names and their own shape, undisturbed by the 422 schemas.
    assert business_request["properties"] == {"reason": {"type": "string", "title": "Reason"}}
    assert business_response["properties"] == {"code": {"type": "integer", "title": "Code"}}
    # The 422 schemas took other, free names, consistently at their component key, title and every $ref to them.
    assert detail["required"] == ["loc", "msg", "type"]
    detail_name = operation["responses"]["422"]["content"]["application/json"]["schema"]["$ref"].rsplit("/", 1)[1]
    assert detail_name not in ("ValidationError", "HTTPValidationError")
    assert schemas[detail_name]["title"] == detail_name
    inner_name = error["properties"]["detail"]["items"]["$ref"].rsplit("/", 1)[1]
    assert schemas[inner_name]["title"] == inner_name


@dubbo.service("test.Declared")
class _Declared:
    @dubbo.post("/validated", openapi_extra={"responses": {"422": {"description": "Already answered"}}})
    async def validated(self, envelope: _Envelope) -> _Envelope:
        return envelope


def test_an_openapi_extra_422_extends_the_automatic_one_rather_than_replacing_it() -> None:
    # openapi_extra is merged in after the automatic 422 is decided, so it can override or add fields to it, but an
    # operation that takes input still answers 422 with the shared error schema even where openapi_extra mentions it.
    document = _document_of(_Declared())
    response = document["paths"]["/validated"]["post"]["responses"]["422"]

    assert response["description"] == "Already answered"
    assert response["content"]["application/json"]["schema"]["$ref"].rsplit("/", 1)[1] == "HTTPValidationError"


CatalogItem = create_model("Item", __module__="catalog", sku=(str, ...))
InventoryItem = create_model("Item", __module__="inventory", quantity=(int, ...))


@dubbo.service("test.Stock")
class _Stock:
    @dubbo.post("/catalog")
    async def catalog(self, item: CatalogItem) -> CatalogItem:
        return item

    @dubbo.post("/inventory")
    async def inventory(self, item: InventoryItem) -> InventoryItem:
        return item

    @dubbo.post("/files")
    async def files(self, file: FileDescriptorProto) -> FileDescriptorProto:
        return file


def test_models_of_one_name_from_two_modules_each_keep_their_own_schema() -> None:
    document = _document_of(_Stock())

    def fields(path: str) -> set[str]:
        operation = document["paths"][path]["post"]
        request = _resolve(document, operation["requestBody"]["content"]["application/json"]["schema"])
        response = _resolve(document, operation["responses"]["200"]["content"]["application/json"]["schema"])
        assert request == response
        return set(request["properties"])

    assert (fields("/catalog"), fields("/inventory")) == ({"sku"}, {"quantity"})
    assert "name" in fields("/files")


@dubbo.service("test.Rejecting")
class _Rejecting:
    @dubbo.post("/rejected", status_code=422)
    async def rejected(self, envelope: _Envelope) -> _Child:
        return envelope.child


def test_an_operation_that_answers_422_itself_is_described_by_its_own_response() -> None:
    document = _document_of(_Rejecting())
    responses = document["paths"]["/rejected"]["post"]["responses"]

    assert list(responses) == ["422"]
    assert set(_resolve(document, responses["422"]["content"]["application/json"]["schema"])["properties"]) == {
        "outValue"
    }


class _Page(BaseModel):
    limit: int = Field(20, description="items at most")
    cursor: str


class _NotFound(BaseModel):
    missing: str


@dubbo.service("test.Listing")
class _Listing:
    @dubbo.get("/items", responses={404: {"model": _NotFound}, "4xx": {"description": "Refused"}})
    async def items(
        self,
        page: Annotated[_Page, dubbo.Query],
        session: Annotated[str, dubbo.Cookie],
        theme: Annotated[str, dubbo.Cookie] = "light",
    ) -> list[str]:
        return []


def test_a_model_of_query_parameters_and_cookies_are_described_parameter_by_parameter() -> None:
    document = _document_of(_Listing())
    parameters = document["paths"]["/items"]["get"]["parameters"]

    described = {(each["in"], each["name"]): (each["required"], each.get("description")) for each in parameters}
    assert described == {
        ("query", "limit"): (False, "items at most"),
        ("query", "cursor"): (True, None),
        ("cookie", "session"): (True, None),
        ("cookie", "theme"): (False, None),
    }
    assert next(each for each in parameters if each["name"] == "limit")["schema"]["type"] == "integer"


def test_declared_responses_are_described_and_a_4xx_takes_the_place_of_the_automatic_422() -> None:
    document = _document_of(_Listing())
    responses = document["paths"]["/items"]["get"]["responses"]

    assert set(responses) == {"200", "404", "4XX"}
    assert responses["4XX"] == {"description": "Refused"}
    assert responses["404"]["description"] == "Not Found"
    assert set(_resolve(document, responses["404"]["content"]["application/json"]["schema"])["properties"]) == {
        "missing"
    }


def test_a_response_for_no_status_is_refused() -> None:
    with pytest.raises(ValueError, match="for a status"):
        dubbo.get("/x", responses={"6XX": {}})


def test_servers_security_and_swagger_ui_parameters_come_from_the_url() -> None:
    openapi = _openapi(
        "rest.openapi.enabled=true&rest.openapi.servers=https://api.example/v1, https://backup.example"
        '&rest.openapi.security-schemes={"token": {"type": "apiKey", "in": "header", "name": "token"}}'
        '&rest.openapi.security=[{"token": []}]'
        "&rest.openapi.settings.swagger-ui.persistAuthorization=true"
        "&rest.openapi.settings.swagger-ui.docExpansion=none"
    )

    document = json.loads(openapi.respond(b"GET", b"/dubbo/openapi/openapi.json")[2])
    page = openapi.respond(b"GET", b"/dubbo/openapi/swagger-ui/")[2]

    assert document["servers"] == [{"url": "https://api.example/v1"}, {"url": "https://backup.example"}]
    assert document["components"]["securitySchemes"] == {"token": {"type": "apiKey", "in": "header", "name": "token"}}
    assert document["security"] == [{"token": []}]
    assert b'"persistAuthorization":true' in page
    assert b'"docExpansion":"none"' in page
    assert b'"url":"../api-docs/default"' in page


@pytest.mark.parametrize("setting", ["security-schemes=[1]", "security={}", "security=not-json"])
def test_security_settings_that_are_not_json_of_their_shape_are_refused(setting) -> None:
    with pytest.raises(ValueError, match="must be"):
        _openapi(f"rest.openapi.enabled=true&rest.openapi.{setting}")


def _routed(instance: Any, *, group: str = "") -> tuple[JsonSerialization, list[Any]]:
    """The JSON serialization and the routed methods of ``instance``, served with ``group``."""
    definition = Service.from_implementation(instance)
    service = ServedService(
        interface=definition.interface, group=group, version="", invoker=SimpleNamespace(invoke=None)
    )
    json_serialization = JsonSerialization(URL.parse("tri://127.0.0.1:1"))
    served = served_methods(service, definition, json_serialization).values()
    return json_serialization, [(m, served_routes(definition, m.method, json_serialization)) for m in served]


def test_a_viewer_path_without_its_trailing_slash_is_redirected_to_it() -> None:
    openapi = _openapi("rest.openapi.enabled=true&rest.openapi.path=/docs")

    for viewer in ("swagger-ui", "redoc"):
        status, headers, _ = openapi.respond(b"GET", f"/docs/{viewer}".encode())

        assert (status, dict(headers)[b"location"]) == (302, f"/docs/{viewer}/".encode())


def test_the_info_description_comes_from_the_url() -> None:
    openapi = _openapi("rest.openapi.enabled=true&rest.openapi.info-description=Orders%20and%20stock")

    document = json.loads(openapi.respond(b"GET", b"/dubbo/openapi/openapi.json")[2])

    assert document["info"]["description"] == "Orders and stock"


def test_a_document_asked_for_again_is_the_same_until_the_routes_change() -> None:
    models, first = _routed(_Documented())
    _, second = _routed(_Listing())
    openapi = OpenAPI(models=models.models, path="/docs", info={"title": "t", "version": "1"})
    openapi.update(first, default_mapping=False)

    served = openapi.document()
    assert openapi.document() == served
    assert set(json.loads(served)["paths"]) == {"/echo", "/odd", "/services"}

    openapi.update([*first, *second], default_mapping=False)

    assert set(json.loads(openapi.document())["paths"]) == {"/echo", "/odd", "/services", "/items"}


def test_a_path_of_two_services_that_differ_in_group_is_described_once() -> None:
    models, grouped = _routed(_Listing(), group="a")
    _, plain = _routed(_Listing(), group="b")
    openapi = OpenAPI(models=models.models, path="/docs", info={"title": "t", "version": "1"})
    openapi.update([*grouped, *plain], default_mapping=False)

    document = json.loads(openapi.document())

    assert list(document["paths"]["/items"]) == ["get"]
    assert document["paths"]["/items"]["get"]["operationId"] == "test.Listing.items"


class DubboValidationError(BaseModel):
    code: int


@dubbo.service("test.Crowded")
class _Crowded:
    @dubbo.post("/crowd")
    async def crowd(self, error: ValidationError) -> DubboValidationError:
        return DubboValidationError(code=1)

    @dubbo.post("/crowds")
    async def crowds(self, error: HTTPValidationError) -> DubboValidationError:
        return DubboValidationError(code=1)


def test_the_names_a_422_schema_takes_skip_each_name_a_model_of_the_document_took() -> None:
    document = _document_of(_Crowded())
    schemas = document["components"]["schemas"]
    responses = document["paths"]["/crowd"]["post"]["responses"]

    detail_name = responses["422"]["content"]["application/json"]["schema"]["$ref"].rsplit("/", 1)[1]
    item_name = schemas[detail_name]["properties"]["detail"]["items"]["$ref"].rsplit("/", 1)[1]

    assert item_name not in ("ValidationError", "DubboValidationError")
    assert schemas["DubboValidationError"]["properties"] == {"code": {"type": "integer", "title": "Code"}}
    assert schemas["ValidationError"]["properties"] == {"reason": {"type": "string", "title": "Reason"}}
    assert schemas[item_name]["required"] == ["loc", "msg", "type"]


class _Member(BaseModel):
    note: str


@dubbo.service("test.Described")
class _Described:
    @dubbo.get("/summarized")
    async def summarized(self) -> str:
        """Lists the items.

        Every item the caller may see, newest first.
        """
        return ""

    @dubbo.get("/overridden", summary="Its own summary", description="Its own description", deprecated=True)
    async def overridden(self) -> str:
        """The docstring of the method."""
        return ""

    @dubbo.get("/parameters/{id}")
    async def parameters(
        self,
        id: int,
        page: Annotated[int, dubbo.Query(description="the page", deprecated=True, examples=[1, 2])] = 1,
        internal: Annotated[str, dubbo.Query(include_in_schema=False)] = "",
    ) -> str:
        return ""

    @dubbo.post("/members")
    async def members(self, member: _Member, tags: list[str]) -> str:
        return ""

    @dubbo.post("/forms")
    async def forms(self, name: Annotated[str, dubbo.Form], nick: Annotated[str, dubbo.Form] = "") -> str:
        return ""

    @dubbo.post("/optional-forms")
    async def optional_forms(self, nick: Annotated[str, dubbo.Form] = "") -> str:
        return ""

    @dubbo.post("/form-model")
    async def form_model(self, page: Annotated[_Page, dubbo.Form]) -> str:
        return ""

    @dubbo.get(
        "/statuses",
        responses={"1XX": {}, "2XX": {}, "3XX": {}, "5XX": {}, "default": {}, 404: {"description": "Gone"}},
    )
    async def statuses(self) -> str:
        return ""


def test_the_summary_and_description_come_from_the_docstring_unless_the_route_gives_them() -> None:
    paths = _document_of(_Described())["paths"]

    summarized, overridden = paths["/summarized"]["get"], paths["/overridden"]["get"]

    assert (summarized["summary"], summarized["description"]) == (
        "Lists the items.",
        "Every item the caller may see, newest first.",
    )
    assert "deprecated" not in summarized
    assert (overridden["summary"], overridden["description"], overridden["deprecated"]) == (
        "Its own summary",
        "Its own description",
        True,
    )


def test_a_parameter_is_listed_with_its_description_deprecation_and_examples_unless_left_out() -> None:
    parameters = {
        each["name"]: each for each in _document_of(_Described())["paths"]["/parameters/{id}"]["get"]["parameters"]
    }

    assert list(parameters) == ["id", "page"]
    assert parameters["page"]["description"] == "the page"
    assert parameters["page"]["deprecated"] is True
    assert parameters["page"]["schema"]["examples"] == [1, 2]
    assert "description" not in parameters["id"]
    assert "deprecated" not in parameters["id"]


def test_several_body_parameters_are_one_required_object_body() -> None:
    document = _document_of(_Described())
    body = document["paths"]["/members"]["post"]["requestBody"]

    schema = _resolve(document, body["content"]["application/json"]["schema"])

    assert body["required"] is True
    assert set(schema["properties"]) == {"member", "tags"}


def test_form_fields_are_a_urlencoded_body_required_by_the_fields_without_a_default() -> None:
    document = _document_of(_Described())

    required = document["paths"]["/forms"]["post"]["requestBody"]
    optional = document["paths"]["/optional-forms"]["post"]["requestBody"]
    model = document["paths"]["/form-model"]["post"]["requestBody"]

    assert (required["required"], required["content"]["application/x-www-form-urlencoded"]["schema"]["required"]) == (
        True,
        ["name"],
    )
    assert optional["required"] is False
    assert "required" not in optional["content"]["application/x-www-form-urlencoded"]["schema"]
    model_schema = model["content"]["application/x-www-form-urlencoded"]["schema"]
    assert (set(model_schema["properties"]), model_schema["required"]) == ({"limit", "cursor"}, ["cursor"])


def test_a_declared_response_of_a_range_or_default_is_described_by_its_phrase() -> None:
    responses = _document_of(_Described())["paths"]["/statuses"]["get"]["responses"]

    assert {code: each["description"] for code, each in responses.items() if code != "200"} == {
        "1XX": "Information",
        "2XX": "Success",
        "3XX": "Redirection",
        "5XX": "Server Error",
        "default": "Default Response",
        "404": "Gone",
    }


def _node() -> type:
    """A message with a singular field of its own type, as a linked list has."""
    pool = descriptor_pool.DescriptorPool()
    file = FileDescriptorProto(name="node.proto", package="t")
    node = file.message_type.add(name="Node")
    node.field.add(
        name="name", number=1, label=FieldDescriptorProto.LABEL_OPTIONAL, type=FieldDescriptorProto.TYPE_STRING
    )
    node.field.add(
        name="next",
        number=2,
        label=FieldDescriptorProto.LABEL_OPTIONAL,
        type=FieldDescriptorProto.TYPE_MESSAGE,
        type_name=".t.Node",
    )
    pool.Add(file)
    return message_factory.GetMessageClass(pool.FindMessageTypeByName("t.Node"))


_Node = _node()


@dubbo.service("test.Linked")
class _Linked:
    @dubbo.get("/nodes", body=None)
    async def find(self, node: _Node) -> _Node:
        return node


def test_the_query_parameters_of_a_message_stop_where_it_contains_itself() -> None:
    parameters = _document_of(_Linked())["paths"]["/nodes"]["get"]["parameters"]

    assert [each["name"] for each in parameters] == ["name"]


def test_document_caching_can_be_disabled_and_named_paths_must_be_unique():
    openapi = _openapi("rest.openapi.enabled=true&rest.openapi.cache=false")
    assert openapi.document() is not openapi.document()
    with pytest.raises(ValueError, match="duplicate OpenAPI path"):
        OpenAPI.documents(
            URL.parse(
                "tri://127.0.0.1:1/x?rest.openapi.enabled=true&rest.openapi.path=/docs"
                "&rest.openapis.second.enabled=true&rest.openapis.second.path=/docs/"
            )
        )


@pytest.mark.parametrize(
    "query",
    [
        "default-http-status-codes=500,600",
        "default-consumes-media-types=text/html",
        "name-strategy=unknown",
    ],
)
def test_openapi_rejects_unsupported_document_defaults(query):
    with pytest.raises(ValueError, match="OpenAPI"):
        _openapi("rest.openapi.enabled=true&rest.openapi." + query)


@dubbo.service("test.Templates")
class _Templates:
    @dubbo.post("/tasks/{id}:cancel")
    async def cancel(self, id: int) -> None: ...

    @dubbo.get("/v1/{name=projects/*/topics/*}", body=None)
    async def topic(self, request: ServiceInfoV2) -> ServiceInfoV2:
        return request

    @dubbo.get("/v1/{name=shelves/*}/books", body=None)
    async def books(self, request: ServiceInfoV2) -> ServiceInfoV2:
        return request

    @dubbo.get("/v2/*/files/{name=**}", body=None)
    async def file(self, request: ServiceInfoV2) -> ServiceInfoV2:
        return request

    @dubbo.route("/pages/{name}", methods=["*"])
    async def page(self, name: str) -> str:
        return name

    @dubbo.route("/purged", methods=["PURGE", "GET"])
    async def purge(self) -> None: ...

    @dubbo.get("/rooms%3Aold/a%2Fb/{id}")
    async def room(self, id: int) -> None: ...

    @dubbo.get("/events/{name}", body=None)
    async def watch(self, request: ServiceInfoV2, stream: dubbo.SendStream[ServiceInfoV2]) -> None: ...


def test_each_wildcard_of_a_path_template_is_a_path_parameter_of_its_path() -> None:
    paths = _document_of(_Templates())["paths"]

    def path_parameters(path: str) -> list[tuple[str, dict[str, Any]]]:
        (operation,) = paths[path].values()
        return [(each["name"], each["schema"]) for each in operation["parameters"] if each["in"] == "path"]

    assert path_parameters("/tasks/{id}:cancel") == [("id", {"type": "integer"})]
    assert path_parameters("/v1/projects/{name_1}/topics/{name_2}") == [
        ("name_1", {"type": "string"}),
        ("name_2", {"type": "string"}),
    ]
    assert path_parameters("/v1/shelves/{name}/books") == [("name", {"type": "string"})]
    assert path_parameters("/v2/{wildcard}/files/{name}") == [
        ("name", {"type": "string"}),
        ("wildcard", {"type": "string"}),
    ]
    # An encoded "/" stays within its segment; ":" needs no encoding there.
    assert path_parameters("/rooms:old/a%2Fb/{id}") == [("id", {"type": "integer"})]
    # A field the path takes, whole or in parts, is no query parameter.
    assert all(
        each["name"] != "name" or each["in"] == "path"
        for path in paths
        for operation in paths[path].values()
        for each in operation.get("parameters", ())
    )


def test_a_route_of_every_method_is_listed_with_those_google_api_http_names() -> None:
    paths = _document_of(_Templates())["paths"]

    assert sorted(paths["/pages/{name}"]) == ["delete", "get", "patch", "post", "put"]
    assert len({operation["operationId"] for operation in paths["/pages/{name}"].values()}) == 5


@dubbo.service("test.Shared")
class _Shared:
    @dubbo.route("/items/{id}", methods=["*"])
    async def any_item(self, id: str) -> str:
        return id

    @dubbo.get("/items/{id}")
    async def get_item(self, id: int) -> str:
        return str(id)


def test_an_operation_describes_the_route_that_names_its_method_before_one_of_every_method() -> None:
    operations = _document_of(_Shared())["paths"]["/items/{id}"]

    assert operations["get"]["operationId"] == "test.Shared.get_item"
    assert operations["post"]["operationId"].startswith("test.Shared.any_item")


def test_a_method_openapi_has_no_operation_for_is_left_out() -> None:
    assert list(_document_of(_Templates())["paths"]["/purged"]) == ["get"]


def test_a_server_streaming_method_answers_an_event_stream_of_its_messages() -> None:
    document = _document_of(_Templates())
    response = document["paths"]["/events/{name}"]["get"]["responses"]["200"]

    assert list(response["content"]) == ["text/event-stream"]
    assert "properties" in _resolve(document, response["content"]["text/event-stream"]["schema"])


def test_the_path_parameters_of_an_operation_are_the_expressions_of_its_path() -> None:
    paths = _document_of(_Templates())["paths"]

    for path, item in paths.items():
        expressions = sorted(part.partition("}")[0] for part in path.split("{")[1:])
        for operation in item.values():
            declared = sorted(each["name"] for each in operation.get("parameters", ()) if each["in"] == "path")
            assert declared == expressions, path
