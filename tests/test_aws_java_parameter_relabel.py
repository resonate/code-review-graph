"""A Java wrapper method that takes the bucket as a parameter is ``name_is_parameter``.

``S3Client.readText(String bucket, String key)`` of the data pipelines names no bucket: the
callers do. It used to be tallied as ``name_not_literal``; the row now says the name is a
parameter (as a Python helper's does) and never invents a name.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from code_review_graph.parser import CodeParser

SOURCE = '''package x;
import com.amazonaws.services.s3.AmazonS3;
import com.amazonaws.services.s3.AmazonS3URI;
import com.amazonaws.services.s3.model.*;
public abstract class S3Client {
    protected AmazonS3 client;
    private static final String FIXED = "fixed-bucket";
    public String readText(String bucket, String key) {
        return client.getObjectAsString(bucket, key);
    }
    public void put(String bucket, String key) {
        client.putObject(new PutObjectRequest(bucket, key, "x"));
    }
    public void fixed(String key) { client.getObjectAsString(FIXED, key); }
    public void literal(String key) { client.getObjectAsString("lit-bucket", key); }
    public void rebound(String bucket) {
        bucket = bucket + "x";
        client.getObjectAsString(bucket, "k");
    }
    public void uri(String path) {
        AmazonS3URI u = new AmazonS3URI(path);
        client.getObjectAsString(u.getBucket(), "k");
    }
}
'''


def _rows(tmp_path: Path) -> dict[int, dict[str, Any]]:
    (tmp_path / "S3Client.java").write_text(SOURCE, encoding="utf-8")
    _nodes, edges = CodeParser(tmp_path).parse_file(tmp_path / "S3Client.java")
    return {
        e.line: e.extra for e in edges if (e.extra or {}).get("resolution") == "aws_sdk"
    }


def _line(text: str) -> int:
    return next(n for n, t in enumerate(SOURCE.splitlines(), 1) if text in t)


def test_a_parameter_is_labelled_and_names_nothing(tmp_path: Path) -> None:
    rows = _rows(tmp_path)
    for text in ("client.getObjectAsString(bucket, key)", "new PutObjectRequest(bucket"):
        row = rows[_line(text)]
        assert row["unresolved_reason"] == "name_is_parameter"
        assert row["parameter"] == "bucket" and row["resource"] == "?"
        assert row["unresolved"] is True


def test_constants_and_literals_are_unchanged(tmp_path: Path) -> None:
    rows = _rows(tmp_path)
    assert rows[_line("(FIXED, key)")]["resource"] == "fixed-bucket"
    assert rows[_line('"lit-bucket"')]["resource"] == "lit-bucket"
    assert "unresolved_reason" not in rows[_line("(FIXED, key)")]


def test_a_rebound_parameter_and_a_value_from_a_path_stay_as_before(
    tmp_path: Path,
) -> None:
    rows = _rows(tmp_path)
    assert "unresolved_reason" not in rows[_line('getObjectAsString(bucket, "k")')]
    assert _line("u.getBucket()") not in rows  # a call result is not a text argument


def test_a_method_with_thousands_of_calls_is_read_once(tmp_path: Path) -> None:
    import time

    calls = "\n".join(
        f"        client.getObjectAsString(bucket, \"k{i}\");" for i in range(3000)
    )
    source = SOURCE.split("    public void uri")[0].replace(
        "    public void fixed",
        "    public void many(String bucket) {\n" + calls + "\n    }\n    public void fixed",
    ) + "}\n"
    (tmp_path / "S3Client.java").write_text(source, encoding="utf-8")
    started = time.perf_counter()
    _nodes, edges = CodeParser(tmp_path).parse_file(tmp_path / "S3Client.java")
    elapsed = time.perf_counter() - started
    rows = [e for e in edges if (e.extra or {}).get("resolution") == "aws_sdk"]
    assert len(rows) >= 1000
    assert elapsed < 1.0
