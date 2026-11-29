"""A call that finds every graph-copy slot taken waits for one before using the file (round 15).

``in_memory_snapshot`` holds at most ``CRG_SNAPSHOT_SLOTS`` memory copies. Round 15 measured nine
concurrent dead-code calls on two slots: with no wait seven ran on the graph file and the batch
took 23.8 s (local); with a wait all nine used a copy and it took 4.2 s.
"""

from __future__ import annotations

import logging
import threading
import time

import pytest

import code_review_graph.analysis_snapshot as snap
from code_review_graph.graph import GraphStore
from code_review_graph.parser import NodeInfo


@pytest.fixture
def store(tmp_path):
    s = GraphStore(tmp_path / "graph.db")
    s.upsert_node(NodeInfo(
        kind="Function", name="f", file_path="/x/a.py", line_start=1, line_end=2,
        language="python",
    ))
    s._conn.commit()
    yield s
    s.close()


@pytest.fixture
def one_slot(monkeypatch):
    monkeypatch.setattr(snap, "_slots", threading.BoundedSemaphore(1))


def test_waiting_call_gets_the_slot_when_it_frees(store, one_slot, monkeypatch, caplog):
    monkeypatch.setattr(snap, "_SLOT_WAIT_SECONDS", 10.0)
    held, release = threading.Event(), threading.Event()

    def holder():
        with snap.in_memory_snapshot(store) as swapped:
            assert swapped
            held.set()
            release.wait(10)

    other = GraphStore(store.db_path)
    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(10)
    threading.Timer(0.3, release.set).start()
    started = time.monotonic()
    with caplog.at_level(logging.INFO, logger=snap.logger.name):
        with snap.in_memory_snapshot(other) as swapped:
            assert swapped is True
    assert time.monotonic() - started >= 0.2
    assert any("waited" in r.getMessage() for r in caplog.records)
    t.join()
    other.close()


def test_timeout_falls_back_to_the_file(store, one_slot, monkeypatch, caplog):
    monkeypatch.setattr(snap, "_SLOT_WAIT_SECONDS", 0.2)
    other = GraphStore(store.db_path)
    held, release = threading.Event(), threading.Event()

    def holder():
        with snap.in_memory_snapshot(store):
            held.set()
            release.wait(10)

    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(10)
    conn_before = other._conn
    with caplog.at_level(logging.INFO, logger=snap.logger.name):
        with snap.in_memory_snapshot(other) as swapped:
            assert swapped is False
            assert other._conn is conn_before
    assert any("running on the file" in r.getMessage() for r in caplog.records)
    release.set()
    t.join()
    other.close()


def test_zero_wait_never_waits(store, one_slot, monkeypatch):
    monkeypatch.setattr(snap, "_SLOT_WAIT_SECONDS", 0.0)
    other = GraphStore(store.db_path)
    held, release = threading.Event(), threading.Event()

    def holder():
        with snap.in_memory_snapshot(store):
            held.set()
            release.wait(10)

    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(10)
    started = time.monotonic()
    with snap.in_memory_snapshot(other) as swapped:
        assert swapped is False
    assert time.monotonic() - started < 0.15
    release.set()
    t.join()
    other.close()


def test_slot_is_released_after_the_block(store, one_slot, monkeypatch):
    monkeypatch.setattr(snap, "_SLOT_WAIT_SECONDS", 0.0)
    for _ in range(3):
        with snap.in_memory_snapshot(store) as swapped:
            assert swapped is True


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, 90.0), ("30", 30.0), ("0", 0.0), ("-5", 0.0), ("500", 120.0), ("abc", 90.0),
     ("nan", 90.0), ("inf", 90.0)],
)
def test_env_setting_is_parsed_and_clamped(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("CRG_SNAPSHOT_SLOT_WAIT_SECONDS", raising=False)
    else:
        monkeypatch.setenv("CRG_SNAPSHOT_SLOT_WAIT_SECONDS", raw)
    assert snap._slot_wait_seconds() == expected
