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

    class Connection:
        def __init__(self, host, port, **kwargs):
            assert host == preview.PREVIEW_ADDRESS and port == 8764

        def request(self, method, path, headers):
            assert (method, path, headers) == ("GET", "/api/health", {"Host": "127.0.0.1"})

        def getresponse(self):
            return response

        def close(self):
            pass

    def unexpected_read(*args):
        raise AssertionError("an invalid response should not have a body read")

    monkeypatch.setattr(preview, "HTTPConnection", Connection)
    for response in (
        SimpleNamespace(status=307, length=80, read=unexpected_read),
        SimpleNamespace(status=200, length=preview.HEALTH_LIMIT + 1, read=unexpected_read),
        SimpleNamespace(status=200, length=None, read=unexpected_read),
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
