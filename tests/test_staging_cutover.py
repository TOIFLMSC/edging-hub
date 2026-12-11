from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace


def test_staging_cutover_rolls_back_without_overwriting_previous_profile(monkeypatch, tmp_path):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "deploy/pull-cd"))
    monkeypatch.syspath_prepend(str(root / "deploy/staging"))
    import preview

    runtime = preview.ContainerPreview(tmp_path, None, {})
    old = {"run": 11, "revision": "1" * 40}
    new = {"run": 12, "revision": "2" * 40}
    first = runtime.profile(old)
    first.mkdir(parents=True)
    (first / "state").write_text("previous")
    runtime.save({"live": old, "pending": None})
    original_save = runtime.save

    def save_with_reserved_space(state):
        if state["pending"] is None:
            assert not runtime.profile(new).exists()
        original_save(state)

    monkeypatch.setattr(runtime, "save", save_with_reserved_space)
    monkeypatch.setattr(preview.subprocess, "run", lambda *args, **kwargs: None)
    events = []
    statuses = {11: {"active_game": False, "revision": old["revision"]}}
    monkeypatch.setattr(runtime, "game_fence", nullcontext)
    monkeypatch.setattr(runtime, "health", lambda: statuses[11])
    monkeypatch.setattr(runtime, "stop", lambda candidate: events.append(("stop", candidate["run"])))
    monkeypatch.setattr(runtime, "remove", lambda candidate: events.append(("remove", candidate["run"])))
    monkeypatch.setattr(runtime, "launch", lambda candidate: events.append(("launch", candidate["run"])))
    monkeypatch.setattr(runtime, "start_previous", lambda candidate: events.append(("restore", candidate["run"])))
    monkeypatch.setattr(preview, "ensure_network", lambda: None)
    monkeypatch.setattr(preview, "own_profile", lambda path: None)
    monkeypatch.setattr(preview, "migrate_profile", lambda image, path: (path / "state").write_text("candidate"))
    monkeypatch.setattr(runtime, "wait", lambda candidate: candidate == old)
    runtime.feed = SimpleNamespace(check_current=lambda candidate: None)

    assert not runtime.switch(new, SimpleNamespace(pr=42, revision=new["revision"]))
    assert runtime.read()["live"] == old
    assert runtime.read()["pending"] is None
    assert runtime.read()["rejected_run"] == new["run"]
    assert (first / "state").read_text() == "previous"
    assert events == [("stop", 11), ("launch", 12), ("remove", 12), ("restore", 11)]


def test_staging_defers_switch_during_active_game(monkeypatch, tmp_path):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "deploy/pull-cd"))
    monkeypatch.syspath_prepend(str(root / "deploy/staging"))
    import preview

    runtime = preview.ContainerPreview(tmp_path, None, {})
    runtime.save({"live": {"run": 11, "revision": "1" * 40}, "pending": None})
    monkeypatch.setattr(runtime, "game_fence", nullcontext)
    monkeypatch.setattr(runtime, "health", lambda: {"active_game": True, "revision": "1" * 40})
    monkeypatch.setattr(preview, "ensure_network", lambda: None)
    assert not runtime.switch({"run": 12, "revision": "2" * 40}, None)
    assert runtime.read()["pending"] is None


def test_staging_health_cannot_redirect_or_return_unbounded_data(monkeypatch, tmp_path):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "deploy/pull-cd"))
    monkeypatch.syspath_prepend(str(root / "deploy/staging"))
    import preview

    class Reader:
        async def readuntil(self, separator):
            assert separator == b"\r\n\r\n"
            return response

        async def readexactly(self, count):
            raise AssertionError("an invalid response should not have a body read")

    class Writer:
        def write(self, payload):
            assert b"GET /api/health HTTP/1.1" in payload

        async def drain(self):
            pass

        def close(self):
            pass

    async def open_connection(host, port, *, limit):
        assert host == preview.PREVIEW_ADDRESS and port == 8764 and limit == preview.HEALTH_LIMIT
        return Reader(), Writer()

    monkeypatch.setattr(preview.asyncio, "open_connection", open_connection)
    for response in (
        b"HTTP/1.1 307 Temporary Redirect\r\nContent-Length: 10\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nContent-Length: 8193\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n",
    ):
        assert preview.ContainerPreview(tmp_path, None, {}).health() == {}


def test_reboot_reinstalls_isolation_before_restarting_known_stage(monkeypatch, tmp_path):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "deploy/pull-cd"))
    monkeypatch.syspath_prepend(str(root / "deploy/staging"))
    import preview

    runtime = preview.ContainerPreview(tmp_path, None, {})
    live = {"run": 11, "revision": "1" * 40}
    runtime.save({"live": live, "pending": None})
    calls = []
    monkeypatch.setattr(preview, "locked", lambda _: nullcontext())
    monkeypatch.setattr(preview, "ensure_network", lambda: calls.append("isolation"))
    monkeypatch.setattr(preview, "docker", lambda *args: SimpleNamespace(stdout="exited"))
    monkeypatch.setattr(runtime, "health", lambda: {})
    monkeypatch.setattr(runtime, "start_previous", lambda build: calls.append(f"start {build['run']}"))
    monkeypatch.setattr(runtime, "wait", lambda build: build == live)
    monkeypatch.setattr(runtime, "latest_run", lambda: None)
    runtime.poll()
    assert calls == ["isolation", "start 11"]


def test_staging_health_cancels_the_entire_request_at_its_deadline(monkeypatch, tmp_path):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "deploy/pull-cd"))
    monkeypatch.syspath_prepend(str(root / "deploy/staging"))
    import preview

    cancelled = []

    async def stalled_connection(*args, **kwargs):
        try:
            await preview.asyncio.sleep(60)
        finally:
            cancelled.append(True)

    monkeypatch.setattr(preview, "HEALTH_TIMEOUT", .01)
    monkeypatch.setattr(preview.asyncio, "open_connection", stalled_connection)
    assert preview.ContainerPreview(tmp_path, None, {}).health() == {}
    assert cancelled == [True]


def test_interrupted_switch_never_removes_active_candidate(monkeypatch, tmp_path):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "deploy/pull-cd"))
    monkeypatch.syspath_prepend(str(root / "deploy/staging"))
    import preview

    runtime = preview.ContainerPreview(tmp_path, None, {})
    old = {"run": 11, "pr": 41, "revision": "1" * 40}
    pending = {"run": 12, "pr": 42, "revision": "2" * 40}
    state = {"live": old, "pending": pending}
    runtime.save(state)
    monkeypatch.setattr(runtime, "container_state", lambda build: "running" if build == pending else "")
    monkeypatch.setattr(runtime, "health", lambda: {})
    assert not runtime.reconcile_interrupted(state)
    assert runtime.read() == state
    monkeypatch.setattr(runtime, "health", lambda: {
        "status": "ok", "account_mode": "managed", "revision": pending["revision"], "active_game": True,
    })

    def stale(_):
        raise ValueError("PR head advanced")

    runtime.feed = SimpleNamespace(check_current=stale)
    assert not runtime.reconcile_interrupted(state)
    assert runtime.read() == state
    runtime.feed = SimpleNamespace(check_current=lambda candidate: None)
    assert runtime.reconcile_interrupted(state)
    assert runtime.read() == {"live": pending, "previous": old, "pending": None}


def test_interrupted_switch_cannot_admit_another_container_of_the_same_revision(monkeypatch, tmp_path):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "deploy/pull-cd"))
    monkeypatch.syspath_prepend(str(root / "deploy/staging"))
    import preview

    runtime = preview.ContainerPreview(tmp_path, None, {})
    live = {"run": 11, "pr": 41, "revision": "1" * 40}
    pending = {**live, "run": 12}
    state = {"live": live, "pending": pending}
    runtime.save(state)
    monkeypatch.setattr(runtime, "container_state", lambda build: "running" if build == live else "")
    monkeypatch.setattr(runtime, "health", lambda: {
        "status": "ok", "account_mode": "managed", "revision": live["revision"], "active_game": False,
    })
    monkeypatch.setattr(runtime, "retire", lambda build, *retained: None)
    monkeypatch.setattr(runtime, "start_previous", lambda build: None)
    monkeypatch.setattr(runtime, "wait", lambda build: build == live)
    assert runtime.reconcile_interrupted(state)
    assert runtime.read() == {"live": live, "pending": None, "rejected_run": pending["run"]}
