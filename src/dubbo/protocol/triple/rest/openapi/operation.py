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

"""The OpenAPI operation object of one route of a method and one HTTP method."""

import inspect
import re
from collections.abc import Iterable, Mapping
from http import HTTPStatus
from typing import Any
from urllib.parse import quote

from google.protobuf.descriptor import FieldDescriptor

from dubbo.rpc.definition import RpcType
from dubbo.rpc.params import ParamLocation
from dubbo.rpc.rest import SegmentKind, path_template
from dubbo.serialization.models.protobuf import is_well_known
from dubbo.transport.http.headers import BODILESS_STATUSES
from dubbo.utils.annotations import unannotated

from ...routes import ServedMethod
from ..messages import BodyKind, RestMessages
from ..routes import ServedRoute
from ..transcoding import TranscodedMessages
from .schemas import Schemas

__all__ = ["PathParameter", "merge", "operation", "path_item"]

_EMPTY = inspect.Parameter.empty
_DELIMITERS = re.compile(r"[%/?#{}\s]")
# The name of the path parameters of the wildcards that no variable of a template takes.
_WILDCARD = "wildcard"
_EVENTS = "Server-sent events: the data of each is one message as JSON, and an event named error ends a failed stream."
# The responses that, once an operation describes one, take the place of the automatic 422.
_CLIENT_ERRORS = frozenset(("422", "4XX", "default"))

Parameters = list[dict[str, Any]]
# A path parameter of an OpenAPI path template: its name, and its description, or ``None`` when it is a whole variable
# of the route's template, which the parameter of that name describes.
PathParameter = tuple[str, str | None]


def path_item(path: str) -> tuple[str, tuple[PathParameter, ...]]:
    """Return the OpenAPI path template of the route path ``path``, and its path parameters in order.

    A path parameter is one segment, so each wildcard of the route's
    template is one: ``{name}``, ``{name:path}`` and ``{name=**}`` are
    ``{name}``; the wildcards of a variable with a pattern stand between
    its text, as in ``/shelves/{name}`` for ``{name=shelves/*}``, numbered
    ``{name_1}``, ``{name_2}`` when it has several; and those outside
    variables are ``{wildcard}``, numbered alike. A ``:verb`` stays as it is.
    """
    template = path_template(path)
    kinds = [kind for kind, _ in template.segments]
    # 1. The wildcards of each variable, and those of none, by the index of their segments.
    owners: dict[int, str] = {}
    whole: set[str] = set()
    for variable in template.variables:
        stop = len(kinds) if variable.stop is None else variable.stop
        owners.update(dict.fromkeys(range(variable.start, stop), variable.name))
        if stop == variable.start + 1 and kinds[variable.start] is not SegmentKind.LITERAL:
            whole.add(variable.name)
    wildcards: dict[str | None, list[int]] = {}
    for index, kind in enumerate(kinds):
        if kind is not SegmentKind.LITERAL:
            wildcards.setdefault(owners.get(index), []).append(index)

    # 2. A name for each, which no other parameter of the path has.
    names: dict[int, str] = {}
    described: dict[int, str | None] = {}
    taken = {variable.name for variable in template.variables}
    for owner, indexes in wildcards.items():
        for number, index in enumerate(indexes, 1):
            name = owner or _WILDCARD
            if len(indexes) > 1:
                name += f"_{number}"
            while name != owner and name in taken:
                name += "_"
            taken.add(name)
            names[index] = name
            if owner in whole:
                described[index] = None
            elif kinds[index] is SegmentKind.ONE:
                described[index] = "Any one segment." if owner is None else f"One segment of {owner}."
            else:
                described[index] = "The rest of the path." if owner is None else f"The rest of {owner}."

    # 3. The template, text as it is and a parameter for each wildcard.
    parts = [
        f"{{{names[index]}}}" if index in names else _encoded(text) for index, (_, text) in enumerate(template.segments)
    ]
    key = "/" + "/".join(parts) + (f":{_encoded(template.verb)}" if template.verb else "")
    return key, tuple((names[index], described[index]) for index in sorted(names))


def _encoded(text: str) -> str:
    """Return ``text`` with the characters that end a segment or a path, or start a parameter, percent-encoded."""
    return _DELIMITERS.sub(lambda match: quote(match[0], safe=""), text)


def operation(
    served: ServedMethod,
    rest: ServedRoute,
    http_method: str,
    schemas: Schemas,
    taken: set[str],
    validation_errors: list[dict[str, Any]],
    *,
    path_parameters: tuple[PathParameter, ...],
    qualified: bool,
    consumes: tuple[str, ...],
    status_codes: tuple[str, ...],
) -> dict[str, Any]:
    """Return the operation object of ``rest`` with ``http_method``, its schemas asked of ``schemas``.

    ``path_parameters`` are those of its path, as `path_item` gives them. A
    server-streaming method answers ``text/event-stream``, whose schema is
    that of the JSON of each message.
    ``taken`` holds the operation IDs of the document so far. An operation
    that takes input answers 422 for an invalid one, unless it describes a
    422, 4XX or default response of its own, as FastAPI does; that response
    goes into ``validation_errors``, whose schema the document names last.
    """
    method, route, interface = served.method, rest.route, served.service.interface
    summary, _, description = (method.doc or "").partition("\n")
    result: dict[str, Any] = {"tags": list(route.tags) or [interface]}
    if summary := route.summary if route.summary is not None else summary.strip():
        result["summary"] = summary
    if description := route.description if route.description is not None else description.strip():
        result["description"] = description
    default_id = f"{interface}.{method.name}" if qualified else method.name
    result["operationId"] = _operation_id(route.operation_id or default_id, http_method, taken)

    messages = rest.messages
    if isinstance(messages, TranscodedMessages):
        parameters, body = _message_request(messages, schemas)
    else:
        assert isinstance(messages, RestMessages)
        parameters, body = _request(messages, schemas)
    parameters = _with_path(parameters, path_parameters)
    if parameters:
        result["parameters"] = parameters
    if body is not None:
        if "application/json" in body["content"]:
            body["content"] = dict.fromkeys(consumes, body["content"]["application/json"])
        result["requestBody"] = body

    status = route.status_code
    response: dict[str, Any] = {"description": _phrase(status)}
    if method.rpc_type is RpcType.SERVER_STREAM:
        schema = _response_schema(method.response, rest, schemas)
        response = {"description": _EVENTS, "content": {"text/event-stream": {"schema": schema}}}
    elif status not in BODILESS_STATUSES and method.response is not None:
        response["content"] = {"application/json": {"schema": _response_schema(method.response, rest, schemas)}}
    responses = {str(status): response}
    if not route.responses:
        for code in status_codes:
            if code != "422" or not (parameters or body):
                responses.setdefault(code, {"description": _phrase(int(code))})
    for code, declared in (route.responses or {}).items():
        responses[code] = _declared_response(code, declared, schemas)
    if (parameters or body is not None) and not _CLIENT_ERRORS & responses.keys():
        error: dict[str, Any] = {"description": "Validation Error"}
        responses["422"] = error
        validation_errors.append(error)
    result["responses"] = responses
    if route.deprecated or method.deprecated:
        result["deprecated"] = True
    return result


def merge(target: dict[str, Any], extra: Mapping[str, Any]) -> None:
    """Merge ``extra`` into ``target``, object by object, its values replacing the others."""
    for key, value in extra.items():
        if isinstance(value, Mapping) and isinstance(target.get(key), dict):
            merge(target[key], value)
        else:
            target[key] = value


def _with_path(parameters: Parameters, path_parameters: tuple[PathParameter, ...]) -> Parameters:
    """Return ``parameters`` with those of the path as its OpenAPI template names them.

    A whole variable keeps the parameter that describes it, in its place;
    the others follow, each a string.
    """
    kept = {name for name, description in path_parameters if description is None}
    result = [parameter for parameter in parameters if parameter["in"] != "path" or parameter["name"] in kept]
    result += [
        {"name": name, "in": "path", "required": True, "schema": {"type": "string"}, "description": description}
        for name, description in path_parameters
        if description is not None
    ]
    return result


def _operation_id(base: str, http_method: str, taken: set[str]) -> str:
    """Return ``base``, or with a suffix once another route or method of the document took it."""
    operation_id, number = base, 1
    while operation_id in taken:
        number += 1
        operation_id = f"{base}_{http_method.lower()}" if number == 2 else f"{base}_{http_method.lower()}_{number}"
    taken.add(operation_id)
    return operation_id


def _phrase(status: int) -> str:
    try:
        return HTTPStatus(status).phrase
    # A status without a registered phrase, such as 299, is described by its number.
    except ValueError:
        return f"Status {status}"


def _request(messages: RestMessages, schemas: Schemas) -> tuple[Parameters, dict[str, Any] | None]:
    """Return the parameters and the request body of an operation whose arguments travel as ``messages`` tells."""
    parameters: Parameters = []
    form: dict[str, Any] = {}
    form_required: list[str] = []
    body = None
    for parameter in messages.parameters:
        param = parameter.param
        if param is not None and not param.include_in_schema:
            continue
        required = parameter.location is ParamLocation.PATH or parameter.default is _EMPTY
        if parameter.fields is not None:
            # A model takes a value of its place for each of its fields, which are described one by one.
            for gathered in parameter.fields:
                field = gathered.field
                schema = schemas.of(field.type, "input")
                if parameter.location is ParamLocation.FORM:
                    form[gathered.key] = schema
                    if field.required and required:
                        form_required.append(gathered.key)
                    continue
                entry = {
                    "name": gathered.key,
                    "in": parameter.location.value,
                    "required": field.required and required,
                    "schema": schema,
                }
                if field.description is not None:
                    entry["description"] = field.description
                parameters.append(entry)
            continue
        schema = schemas.of(parameter.type, "input")
        match parameter.location:
            case ParamLocation.PATH | ParamLocation.QUERY | ParamLocation.HEADER | ParamLocation.COOKIE:
                entry = {
                    "name": parameter.key,
                    "in": parameter.location.value,
                    "required": required,
                    "schema": schema,
                }
                if param is not None and param.description is not None:
                    entry["description"] = param.description
                if param is not None and param.deprecated:
                    entry["deprecated"] = True
                parameters.append(entry)
            case ParamLocation.FORM:
                form[parameter.key] = schema
                if required:
                    form_required.append(parameter.key)
            case _ if messages.body is BodyKind.WHOLE:
                body = {"required": required, "content": {"application/json": {"schema": schema}}}
    if messages.members is not None:
        # A body of several parameters is an object of their names; an array of them in order is read too.
        schema = schemas.of(messages.members.object, "input")
        body = {"required": True, "content": {"application/json": {"schema": schema}}}
    if form:
        schema = {"type": "object", "properties": form}
        if form_required:
            schema["required"] = form_required
        body = {"required": bool(form_required), "content": {"application/x-www-form-urlencoded": {"schema": schema}}}
    return parameters, body


def _message_request(messages: TranscodedMessages, schemas: Schemas) -> tuple[Parameters, dict[str, Any] | None]:
    """Return the parameters and the request body of an operation whose request message travels as ``messages`` tells."""
    parameters: Parameters = [
        {"name": name, "in": "path", "required": True, "schema": schemas.of(fields[-1], "input")}
        for name, fields in messages.variables
    ]
    body = None
    if messages.body is BodyKind.WHOLE:
        field = messages.body_field
        schema = schemas.of(messages.message if field is None else field, "input")
        body = {"content": {"application/json": {"schema": schema}}}
    # A body of the whole message leaves no field to the query.
    if messages.body is BodyKind.NONE or messages.body_field is not None:
        bound = {".".join(field.name for field in fields) for _, fields in messages.variables}
        skipped = messages.body_field.name if messages.body_field is not None else None
        for name, field in _query_fields(messages.message.DESCRIPTOR, "", set()):
            if name not in bound and name.split(".")[0] != skipped:
                parameter = {
                    "name": name,
                    "in": "query",
                    "required": False,
                    "schema": schemas.of(field, "input"),
                }
                # A map takes one parameter `name[key]` for each entry.
                if field.message_type is not None and field.message_type.GetOptions().map_entry:
                    parameter.update(style="deepObject", explode=True)
                parameters.append(parameter)
    return parameters, body


def _declared_response(code: str, declared: Mapping[str, Any], schemas: Schemas) -> dict[str, Any]:
    """Return the response object of a further response a route declares; its ``model`` gives the JSON's schema."""
    response = {key: value for key, value in declared.items() if key != "model"}
    if "model" in declared:
        content = response.setdefault("content", {}).setdefault("application/json", {})
        content["schema"] = schemas.of(declared["model"], "output")
    if "description" not in response:
        response["description"] = _range_phrase(code)
    return response


def _range_phrase(code: str) -> str:
    """Return the description of a response for ``code``, such as ``404``, ``4XX`` or ``default``."""
    if code == "default":
        return "Default Response"
    if code.endswith("XX"):
        return {"1": "Information", "2": "Success", "3": "Redirection", "4": "Client Error", "5": "Server Error"}[
            code[0]
        ]
    return _phrase(int(code))


def _query_fields(descriptor: Any, prefix: str, seen: set[str]) -> Iterable[tuple[str, FieldDescriptor]]:
    """Yield the fields a query parameter can set, by their dotted proto names, through singular messages."""
    seen = seen | {descriptor.full_name}
    for field in descriptor.fields:
        name = prefix + field.name
        message = field.message_type
        # A singular message of fields of its own is named field by field, once on each path.
        if message is not None and not field.is_repeated and not is_well_known(message):
            if message.full_name not in seen:
                yield from _query_fields(message, name + ".", seen)
        else:
            yield name, field


def _response_schema(response: Any, rest: ServedRoute, schemas: Schemas) -> dict[str, Any]:
    """Return the schema of the JSON a method returning ``response`` answers with on ``rest``."""
    response_body = rest.route.response_body
    if response_body is not None:
        return schemas.of(unannotated(response).DESCRIPTOR.fields_by_name[response_body], "output")
    return schemas.of(response, "output")
