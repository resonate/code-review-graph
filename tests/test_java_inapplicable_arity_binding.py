"""A Java call is not bound to a method that takes a different number of arguments.

Round 15 (task I). Three binders named a method no call could mean:

* the parse-time same-file binder bound ``getObject(bucket, key)`` to the only
  ``getObject(summary)`` declared in the class, though the two-argument overload
  belongs to the superclass (``AmazonS3Client``);
* the post-build bare-call pass re-bound that call by name;
* the Spring injected-receiver pass bound ``props.retries()`` to whichever of
  two overloads (``retries()`` and ``retries(a, b, c)``) the index held last.

A fixed-arity method whose parameter count differs from the call's argument
count is not applicable in Java, so the call stays unresolved, or goes to the
overload the argument count names.
"""

from __future__ import annotations

import json
from pathlib import Path

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path
from code_review_graph.tools.build import build_or_update_graph


def _build(root: Path, files: dict[str, str]) -> GraphStore:
    root = root.resolve()
    (root / ".code-review-graph").mkdir(parents=True, exist_ok=True)
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    result = build_or_update_graph(full_rebuild=True, repo_root=str(root))
    assert result["status"] == "ok", result
    return GraphStore(get_db_path(root))


def _edges(store: GraphStore, source_name: str, called: str) -> list[dict]:
    rows = store._conn.execute(
        "SELECT target_qualified, extra, confidence_tier FROM edges "
        "WHERE kind = 'CALLS' AND source_qualified LIKE ? AND "
        "(target_qualified = ? OR target_qualified LIKE ?)",
        (f"%::{source_name}", called, f"%.{called}%"),
    ).fetchall()
    return [
        {"target": r["target_qualified"], "extra": json.loads(r["extra"] or "{}"),
         "tier": r["confidence_tier"]}
        for r in rows
    ]


S3_CLIENT = """\
package com.example.meta;

public class Client extends BaseClient {
    private Stream stream(String bucket, String key) {
        return getObject(bucket, key).content();
    }

    public Obj getObject(Summary summary) {
        return getObject(summary.bucket(), summary.key());
    }
}
"""


def test_a_call_with_two_arguments_is_not_bound_to_the_one_parameter_method(tmp_path):
    store = _build(tmp_path, {"src/p/Client.java": S3_CLIENT})
    try:
        rows = _edges(store, "Client.stream", "getObject")
        self_rows = _edges(store, "Client.getObject", "getObject")
    finally:
        store.close()

    assert len(rows) == 1, rows
    assert rows[0]["target"] == "getObject"
    assert rows[0]["tier"] == "UNRESOLVED"
    assert self_rows and all(row["target"] == "getObject" for row in self_rows)


def test_a_call_whose_argument_count_matches_still_binds(tmp_path):
    files = {
        "src/p/Client.java": S3_CLIENT.replace(
            "getObject(bucket, key).content()", "getObject(new Summary()).content()",
        ),
    }
    store = _build(tmp_path, files)
    try:
        rows = _edges(store, "Client.stream", "getObject")
    finally:
        store.close()

    assert [row["target"].rpartition("::")[2] for row in rows] == ["Client.getObject"]


PROPERTIES = """\
package com.acme.ship.vendor.meta.delivery;

import com.example.spi.Retries;
import java.time.Duration;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;

@Component
public record UploadProperties(
    @Value("${x.attempts}") int retryMaxAttempts,
    @Value("${x.initial}") Duration retryInitialBackoff,
    @Value("${x.max}") Duration retryMaxBackoff,
    @Value("${x.concurrency}") int concurrency) {

  public UploadProperties {
    if (concurrency < 1) {
      throw new IllegalArgumentException("concurrency must be at least 1, got " + concurrency);
    }
    // Built here, so a setting Retries refuses stops startup, not the first delivery.
    retries(retryMaxAttempts, retryInitialBackoff, retryMaxBackoff);
  }

  /** How one failed call is re-sent: doubling from the initial backoff, capped. */
  Retries retries() {
    return retries(retryMaxAttempts, retryInitialBackoff, retryMaxBackoff);
  }

  private static Retries retries(
      int maxAttempts, Duration initialBackoff, Duration maxBackoff) {
    try {
      return new Retries(maxAttempts, initialBackoff, maxBackoff);
    } catch (IllegalArgumentException e) {
      throw new IllegalArgumentException("retry: " + e.getMessage(), e);
    }
  }
}
"""

METER = """\
package com.acme.ship.vendor.meta.delivery;

import lombok.RequiredArgsConstructor;
import org.springframework.stereotype.Component;

@Component
@RequiredArgsConstructor
final class Meter {
  private final UploadProperties uploadProperties;

  <T> T run() {
    return uploadProperties
        .retries()
        .call();
  }
}
"""


def test_an_injected_receiver_call_binds_to_the_overload_its_argument_count_names(tmp_path):
    files = {"src/p/UploadProperties.java": PROPERTIES, "src/p/Meter.java": METER}
    store = _build(tmp_path, files)
    try:
        rows = _edges(store, "Meter.run", "retries")
        target = rows[0]["target"] if rows else ""
        params = store._conn.execute(
            "SELECT params FROM nodes WHERE qualified_name = ?", (target,),
        ).fetchone()
    finally:
        store.close()

    assert len(rows) == 1, rows
    assert rows[0]["extra"].get("spring_resolved") is True, rows
    assert params is not None and params["params"].replace(" ", "") == "()"


def test_an_injected_receiver_call_with_no_provable_overload_is_left_unbound(tmp_path):
    # Two one-parameter overloads and an argument of unknown type: nothing says which.
    properties = PROPERTIES.replace(
        "Retries retries() {", "Retries retries(Object x) {",
    ).replace(
        "int maxAttempts, Duration initialBackoff, Duration maxBackoff) {",
        "Integer maxAttempts) {",
    )
    meter = METER.replace(".retries()", ".retries(unknown())")
    store = _build(
        tmp_path, {"src/p/UploadProperties.java": properties, "src/p/Meter.java": meter},
    )
    try:
        rows = _edges(store, "Meter.run", "retries")
    finally:
        store.close()

    assert all(not row["extra"].get("spring_resolved") for row in rows), rows
