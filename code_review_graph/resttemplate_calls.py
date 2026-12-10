"""Outbound HTTP calls made through Spring ``RestTemplate``.

A Spring service reaches another one either through a Feign interface (``feign_links``) or by
calling a ``RestTemplate`` directly::

    private static final String AUTH_URL = "http://auth-service/oauth/token";
    restTemplate.postForObject(AUTH_URL, entity, Map.class);

Both are the same fact, an HTTP call to a service by name, so a call found here becomes the
same client ``Endpoint`` a Feign method makes (``client="resttemplate"``, with ``service``,
``http_method`` and ``route``) and ``cross_repo_requests_tool`` joins it by service name and
route with no join of its own.

What is read, and what is left alone:

* a call on a receiver typed ``RestTemplate`` (a field, a local or a parameter), or, where no
  type is known, one named like one (``restTemplate``, ``basicRestTemplate``). The verbs are
  ``getForObject``/``getForEntity``, ``postForObject``/``postForEntity``, ``put``, ``delete``,
  ``patchForObject``, ``headForHeaders`` and ``exchange``/``execute`` with a literal
  ``HttpMethod``. A call whose verb is a variable is not guessed at and is left out;
* the first argument is the URL. A string literal, a constant, a ``@Value("${key}")`` field or a
  concatenation of those is worked out with the Java string resolver the messaging edges use.
  ``http://<name>/<path>`` with a plain name is a call to that service; a host with a dot is an
  absolute URL (its route is kept, no service); a ``${key}`` or an unknown base is an unresolved
  service with the route after it;
* a URL that is not a string at all (a ``URI``, a builder, a parameter) is still a call, marked
  ``url_from_argument``, so it is listed as unmatchable instead of being missing;
* a piece of the path that cannot be worked out is rendered as ``<unresolved>`` and the call is
  marked ``route_dynamic``. The query string is dropped. Nothing is guessed.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from .messaging_edges import _UNKNOWN, _java_string, _text

CLIENT_TAG = "resttemplate"

#: ``RestTemplate`` methods whose name says the verb.
_NAMED_VERBS = {
    "getForObject": "GET",
    "getForEntity": "GET",
    "postForObject": "POST",
    "postForEntity": "POST",
    "put": "PUT",
    "delete": "DELETE",
    "patchForObject": "PATCH",
    "headForHeaders": "HEAD",
}
#: ``RestTemplate`` methods that take the ``HttpMethod`` as their second argument.
_VERB_ARGUMENT = frozenset({"exchange", "execute"})
_HTTP_METHOD_RE = re.compile(r"^(?:[\w.]*HttpMethod\.)?(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)$")
_RECEIVER_NAME_RE = re.compile(r"rest.?template", re.IGNORECASE)
_PLACEHOLDER_RE = re.compile(r"\$\{([^}:?]+)(?::[^}]*)?\}")
_SCHEME_RE = re.compile(r"^(?:https?|lb)://", re.IGNORECASE)
UNRESOLVED = "<unresolved>"


def _receiver_name(node) -> Optional[str]:
    """``restTemplate`` or ``this.restTemplate`` as the name the variable is declared with."""
    if node is None:
        return None
    if node.type == "identifier":
        return _text(node)
    if node.type == "field_access":
        target = node.child_by_field_name("object")
        field = node.child_by_field_name("field")
        if target is not None and target.type == "this" and field is not None:
            return _text(field)
    return None


def _parameter_types(method_node) -> dict[str, str]:
    """Parameter name -> declared type for a method, which the class walk does not record."""
    found: dict[str, str] = {}
    params = method_node.child_by_field_name("parameters")
    for param in params.named_children if params is not None else []:
        if param.type != "formal_parameter":
            continue
        name = param.child_by_field_name("name")
        kind = param.child_by_field_name("type")
        if name is not None and kind is not None:
            found[_text(name)] = _text(kind).split("<", 1)[0].rsplit(".", 1)[-1]
    return found


def _is_rest_template(name: Optional[str], types: dict[str, str]) -> bool:
    if not name:
        return False
    declared = types.get(name)
    if declared is not None:
        return declared == "RestTemplate"
    return bool(_RECEIVER_NAME_RE.search(name))


def _verb(name: str, args: list) -> Optional[str]:
    if name in _NAMED_VERBS:
        return _NAMED_VERBS[name]
    if name in _VERB_ARGUMENT and len(args) >= 2:
        hit = _HTTP_METHOD_RE.match("".join(_text(args[1]).split()))
        return hit.group(1) if hit else None
    return None


def parse_url(raw: str) -> Optional[dict[str, Any]]:
    """Split a resolved URL into ``service`` / host and route, or ``None`` if it has no shape.

    *raw* is what the Java string resolver made of the argument: literal text with ``${?}`` where
    a part is unknown and ``${key}`` where a Spring property stands.
    """
    text = raw.strip()
    scheme = _SCHEME_RE.match(text)
    if scheme:
        rest = text[scheme.end():]
    elif text.startswith("${") or text.startswith("/"):
        rest = text
    else:
        return None
    # The authority runs to the first slash that is not inside a ``${...}``.
    cut, depth = len(rest), 0
    for index, char in enumerate(rest):
        if char == "{":
            depth += 1
        elif char == "}":
            depth = max(0, depth - 1)
        elif char == "/" and depth == 0:
            cut = index
            break
    authority, path = rest[:cut], rest[cut:]
    config_keys = [m.group(1) for m in _PLACEHOLDER_RE.finditer(text)]
    unknown = _UNKNOWN in path
    # The unknown marker holds a ``?``: replace it before the query string is cut off.
    path = path.replace(_UNKNOWN, UNRESOLVED)
    path = re.split(r"[?#]", path, maxsplit=1)[0]
    route = path if path.startswith("/") else "/" + path
    info: dict[str, Any] = {
        "route": route,
        "route_dynamic": unknown or UNRESOLVED in route or "${" in path,
        "config_keys": config_keys,
    }
    host = authority.rsplit("@", 1)[-1]
    if not host:
        info["service_unresolved"] = True
    elif "${" in host:
        info["service_unresolved"] = True
    else:
        name = host.split(":", 1)[0].lower()
        if "." in name or name == "localhost":
            info["url_literal"] = True
            info["host"] = name
        else:
            info["service"] = name
    return info


def find_calls(
    method_node, consts: dict[str, set[str]], types: dict[str, str],
) -> list[dict[str, Any]]:
    """The ``RestTemplate`` calls in one Java method, as ``line``/``verb``/``extra`` records."""
    own = {**types, **_parameter_types(method_node)}
    if "RestTemplate" not in own.values() and (
        "resttemplate" not in _text(method_node).lower().replace("_", "")
    ):
        # No receiver can be a RestTemplate: skip the body walk (nearly every method).
        return []
    found: list[dict[str, Any]] = []
    stack = [method_node]
    while stack:
        node = stack.pop()
        if node.type == "method_invocation":
            record = _call_record(node, consts, own)
            if record is not None:
                found.append(record)
        stack.extend(reversed(node.children))
    found.sort(key=lambda r: r["line"])
    return found


def _call_record(node, consts, types) -> Optional[dict[str, Any]]:
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return None
    method = _text(name_node)
    if method not in _NAMED_VERBS and method not in _VERB_ARGUMENT:
        return None
    if not _is_rest_template(_receiver_name(node.child_by_field_name("object")), types):
        return None
    arguments = node.child_by_field_name("arguments")
    args = [a for a in (arguments.named_children if arguments else []) if a.type != "comment"]
    if not args:
        return None
    verb = _verb(method, args)
    if verb is None:
        return None
    raw = _java_string(args[0], consts)
    shape = parse_url(raw) if raw is not None else None
    extra: dict[str, Any] = {
        "http_method": verb,
        "role": "client",
        "client": CLIENT_TAG,
        "client_method": method,
        "config_keys": [],
        "route_dynamic": False,
        "url_literal": False,
    }
    if shape is None:
        # The URL is a parameter, a ``URI`` or a builder: the call is real, its target unknown.
        extra.update(route="", url_from_argument=True, service_unresolved=True,
                     route_dynamic=True)
    else:
        extra.update({k: v for k, v in shape.items() if k != "host"})
        if "host" in shape:
            extra["external_host"] = shape["host"]
    return {
        "line": node.start_point[0] + 1,
        "line_end": node.end_point[0] + 1,
        "verb": verb,
        "route": extra["route"],
        "extra": extra,
    }
