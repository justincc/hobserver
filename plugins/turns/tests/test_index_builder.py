"""Long index refreshes in the background, and the holding page meanwhile."""

import sqlite3
import sys
import threading

import pytest

from plugins.turns import atof_index, index_builder
from plugins.turns.atof_index import AtofIndex, LongRefresh
from testkit import make_app
from streams import mark_line


def _lines(n=1):
    return "".join(
        mark_line(f"hermes.turn.{edge}", (2 * i + k + 1) * 1_000_000,
                  session="s1", turn=f"t{i}") + "\n"
        for i in range(n) for k, edge in enumerate(("start", "end")))


@pytest.fixture
def log(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text(_lines(), encoding="utf-8")
    return path


@pytest.fixture
def gate(monkeypatch):
    """Every refresh is a long one, and stops after its first line until the
    gate is opened."""
    opened = threading.Event()
    read_lines = atof_index.read_lines

    def gated(*args):
        for i, line in enumerate(read_lines(*args)):
            if i == 1:
                assert opened.wait(10)
            yield line

    monkeypatch.setattr(atof_index, "read_lines", gated)
    monkeypatch.setattr(index_builder, "INLINE_MAX_BYTES", 0)
    yield opened
    opened.set()


def _app(log, tmp_path):
    return make_app([{"plugin": "plugins.turns", "settings": {
        "atof_log": str(log), "index_db": str(tmp_path / "i.sqlite3")}}])


def _finish(app, gate):
    gate.set()
    build = app.extensions["atof_builder"]._build
    build.thread.join(10)
    assert not build.thread.is_alive()


def test_the_app_serves_a_holding_page_while_the_index_is_built(
        log, tmp_path, gate, capsys):
    app = _app(log, tmp_path)
    client = app.test_client()
    for url in ("/turns/", "/turns/turn/s1/1000000", "/turns/span/x/prompt",
                "/turns/session/s1"):
        response = client.get(url)
        page = response.get_data(as_text=True)
        assert response.status_code == 503, url
        assert response.headers["Refresh"] == "3"
        assert int(response.headers["Retry-After"]) >= 3
        assert "Reason: no index yet." in page and "<progress" in page
    # an open page's probe gets no token it would count as seen
    assert client.get("/turns/live").status_code == 503
    out = capsys.readouterr().out
    assert "rebuilding — " in out and "serving a holding page" in out

    _finish(app, gate)
    assert "ATOF index rebuilt in" in capsys.readouterr().out
    assert client.get("/turns/").status_code == 200
    assert client.get("/turns/turn/s1/1000000").status_code == 200
    assert client.get("/turns/live").status_code == 200


def test_other_pages_get_quicker_turns_only_while_a_build_runs(
        log, tmp_path, gate):
    before = sys.getswitchinterval()
    app = _app(log, tmp_path)
    build = app.extensions["atof_builder"].building
    while not build.index.bytes_read:   # the build is under way
        build.thread.join(0.01)
    assert sys.getswitchinterval() == pytest.approx(
        index_builder.BUILD_SWITCH_INTERVAL)
    _finish(app, gate)
    assert sys.getswitchinterval() == pytest.approx(before)


def test_a_long_catch_up_is_held_too_and_says_what_it_is(
        log, tmp_path, gate):
    app = _app(log, tmp_path)
    _finish(app, gate)
    client = app.test_client()
    assert client.get("/turns/").status_code == 200
    gate.clear()
    log.write_text(_lines(3), encoding="utf-8")
    page = client.get("/turns/").get_data(as_text=True)
    assert "added to the ATOF log" in page
    _finish(app, gate)
    assert client.get("/turns/").status_code == 200


def test_a_failed_build_is_raised_once_then_tried_again(log, tmp_path):
    failures = []
    index = AtofIndex(str(log), str(tmp_path / "i.sqlite3"))
    builder = index_builder.IndexBuilder(
        index, on_start=lambda b: None, on_done=lambda b, s: None,
        on_error=failures.append, max_bytes=0)
    ingest = index._ingest

    def broken(*args, **kwargs):
        raise OSError("disk")

    index._ingest = broken
    with pytest.raises(index_builder.IndexBuilding) as held:
        builder.refresh()
    held.value.build.thread.join(10)
    with pytest.raises(OSError):
        builder.refresh()
    assert len(failures) == 1
    index._ingest = ingest
    with pytest.raises(index_builder.IndexBuilding) as held:
        builder.refresh()
    held.value.build.thread.join(10)
    assert builder.refresh().indexed_lines == 2


def test_refresh_leaves_the_index_alone_past_its_limit(log, tmp_path):
    index = AtofIndex(str(log), str(tmp_path / "i.sqlite3"))
    size = log.stat().st_size
    with pytest.raises(LongRefresh) as due:
        index.refresh(max_bytes=size - 1)
    assert due.value.reason == "no index yet" and due.value.size == size
    assert index.rebuild_pending() == "no index yet"
    assert index.refresh(max_bytes=size).action == "rebuilt"
    assert index.refresh(max_bytes=0).action == "unchanged"


def test_an_index_whose_rebuild_was_cut_off_is_stale(log, tmp_path):
    db = str(tmp_path / "i.sqlite3")
    AtofIndex(str(log), db).refresh()
    with sqlite3.connect(db) as conn:   # any reason to rebuild
        conn.execute("UPDATE meta SET value='0' WHERE key='index_version'")
    index = AtofIndex(str(log), db)

    def cut_off(*args, **kwargs):
        raise KeyboardInterrupt

    index._ingest = cut_off
    with pytest.raises(KeyboardInterrupt):
        index.refresh()
    with sqlite3.connect(db) as conn:   # the reason goes away again
        conn.execute("UPDATE meta SET value=? WHERE key='index_version'",
                     (str(atof_index.INDEX_VERSION),))
    again = AtofIndex(str(log), db)
    assert again.rebuild_pending() == "its last rebuild did not finish"
    assert again.refresh().event_rows == 2
    assert again.rebuild_pending() is None


def test_time_left_comes_from_the_last_rebuild_then_from_this_one(monkeypatch):
    class Index:
        bytes_read = 0

        def rebuild_seconds_estimate(self, size):
            return 100.0

    now = [0.0]
    monkeypatch.setattr(index_builder.time, "monotonic", lambda: now[0])
    build = index_builder.Build(Index(), LongRefresh("stale", 1000))
    now[0] = 10.0
    assert build.seconds_left == 90.0
    build.index.bytes_read = 250
    assert build.seconds_left == 30.0
    build.index.bytes_read, build.estimate = 0, None
    assert build.seconds_left is None
