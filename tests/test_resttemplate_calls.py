"""Spring ``RestTemplate`` calls become client endpoints a Feign client's join can link.

A service that calls another through a ``RestTemplate`` (``http://auth-service/oauth/token``)
was invisible to ``cross_repo_requests_tool``, which only knew Feign interfaces and
JavaScript/TypeScript clients. These pin what is read, what is left out, and that the call is
the same client call (service, verb, route) a Feign method makes.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from code_review_graph import endpoint_index
from code_review_graph import feign_links as fl
from code_review_graph.parser import CodeParser
from code_review_graph.resttemplate_calls import parse_url

SOURCE = """
package acme;

import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.HttpMethod;
import org.springframework.web.client.RestTemplate;

class Client {
    private static final String AUTH_URL = "http://auth-service/oauth/token";
    private static final String BASE = "http://analytics-service";
    private final RestTemplate restTemplate;
    @Value("${vendor.url}") private String vendorUrl;

    Object token(Object entity) {
        return restTemplate.postForObject(AUTH_URL, entity, java.util.Map.class);
    }
    Object report(Object entity, String id) {
        return restTemplate.exchange(BASE + "/v1/reports/{id}?full=true", HttpMethod.GET, null,
            String.class, id);
    }
    Object vendor() {
        return restTemplate.getForObject(vendorUrl + "/v2/items", String.class);
    }
    Object external() {
        return restTemplate.getForEntity("https://api.example.com/v1/ping", String.class);
    }
    Object dynamic(java.net.URI uri) {
        return restTemplate.getForObject(uri, String.class);
    }
    Object unknownVerb(HttpMethod method) {
        return restTemplate.exchange(AUTH_URL, method, null, String.class);
    }
    void notHttp(java.util.Map<String, String> map, java.util.List<String> list) {
        map.put("a", "b");
        list.remove("x");
    }
}
"""


def _client_endpoints(tmp_path: Path, source: str = SOURCE):
    path = tmp_path / "Client.java"
    path.write_text(source)
    nodes, edges = CodeParser(tmp_path).parse_bytes(path, path.read_bytes())
    endpoints = [n for n in nodes if n.kind == "Endpoint"]
    return endpoints, [e for e in edges if e.kind == "REQUESTS"]


def _by_client_method(endpoints):
    return {n.extra["client_method"] + ":" + n.extra["http_method"]: n for n in endpoints}


def test_a_constant_url_is_a_call_to_the_service_it_names(tmp_path):
    endpoints, edges = _client_endpoints(tmp_path)
    token = next(n for n in endpoints if n.extra["http_method"] == "POST")
    assert token.extra["client"] == "resttemplate"
    assert token.extra["role"] == "client"
    assert token.extra["service"] == "auth-service"
    assert token.extra["route"] == "/oauth/token"
    assert not token.extra["route_dynamic"]
    assert any(e.target.endswith(token.name) for e in edges)


def test_exchange_takes_its_verb_from_the_literal_http_method(tmp_path):
    endpoints, _ = _client_endpoints(tmp_path)
    report = next(n for n in endpoints if n.extra["client_method"] == "exchange")
    assert report.extra["http_method"] == "GET"
    assert report.extra["service"] == "analytics-service"
    # The query string is dropped; the URI template variable stays for the route join.
    assert report.extra["route"] == "/v1/reports/{id}"


def test_a_configured_base_url_is_an_unresolved_service_with_its_route(tmp_path):
    endpoints, _ = _client_endpoints(tmp_path)
    vendor = next(n for n in endpoints if n.extra["route"] == "/v2/items")
    assert vendor.extra["service_unresolved"] is True
    assert "service" not in vendor.extra


def test_an_absolute_url_keeps_its_host_and_has_no_service(tmp_path):
    endpoints, _ = _client_endpoints(tmp_path)
    ping = next(n for n in endpoints if n.extra["route"] == "/v1/ping")
    assert ping.extra["url_literal"] is True
    assert ping.extra["external_host"] == "api.example.com"
    assert "service" not in ping.extra


def test_a_url_that_is_not_a_string_is_a_call_marked_url_from_argument(tmp_path):
    endpoints, _ = _client_endpoints(tmp_path)
    dynamic = next(n for n in endpoints if n.extra.get("url_from_argument"))
    assert dynamic.extra["http_method"] == "GET"
    assert dynamic.extra["service_unresolved"] is True


def test_a_variable_verb_and_non_http_receivers_are_left_out(tmp_path):
    endpoints, _ = _client_endpoints(tmp_path)
    # token, report, vendor, external, dynamic: five calls. The ``exchange`` with a variable
    # verb, ``map.put`` and ``list.remove`` are not calls this reads.
    assert len(endpoints) == 5
    assert not [n for n in endpoints if n.extra["client_method"] == "put"]


def test_a_class_without_a_rest_template_makes_no_endpoints(tmp_path):
    source = "class Plain { void a(java.util.Map<String,String> m) { m.put(\"a\", \"b\"); } }"
    endpoints, edges = _client_endpoints(tmp_path, source)
    assert endpoints == [] and edges == []


def test_a_parameter_typed_rest_template_is_read(tmp_path):
    source = (
        "class P { Object f(RestTemplate t) { "
        "return t.getForObject(\"http://svc-a/x/y\", String.class); } }"
    )
    endpoints, _ = _client_endpoints(tmp_path, source)
    assert [(n.extra["service"], n.extra["route"]) for n in endpoints] == [("svc-a", "/x/y")]


def test_parse_url_shapes():
    assert parse_url("http://svc/a/b")["service"] == "svc"
    assert parse_url("HTTP://Svc:8080/a")["service"] == "svc"
    assert parse_url("http://svc")["route"] == "/"
    assert parse_url("http://host.example.com/x")["url_literal"] is True
    assert parse_url("${base.url}/x/y")["service_unresolved"] is True
    assert parse_url("${base.url}/x/y")["config_keys"] == ["base.url"]
    assert parse_url("${?}/v1/x")["service_unresolved"] is True
    dynamic = parse_url("http://svc/a/${?}/c")
    assert dynamic["route"] == "/a/<unresolved>/c" and dynamic["route_dynamic"] is True
    assert parse_url("not a url") is None


def test_the_call_links_to_the_controller_in_the_service_it_names(tmp_path):
    """End to end through ``endpoint_index``: the same join a Feign call goes through."""
    endpoints, _ = _client_endpoints(tmp_path)
    nodes = [
        SimpleNamespace(
            kind=n.kind, extra=n.extra, file_path=str(tmp_path / "Client.java"),
            line_start=n.line_start,
        )
        for n in endpoints
    ]
    clients, _servers = endpoint_index.extract_endpoints(nodes, tmp_path)
    call = next(c for c in clients if c.service == "auth-service")
    assert call.client_kind == "resttemplate" and call.http_method == "POST"
    assert fl.unmatchable_reason(call) is None
    server = fl.ServerEndpoint(
        repo="auth-service", file="A.java", line=10, http_method="POST", route="/oauth/token",
    )
    result = fl.link_call(call, [server])
    assert result.status == fl.MATCHED
    assert result.candidates[0].repo == "auth-service"
