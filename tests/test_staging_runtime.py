import importlib.util
from pathlib import Path

import pytest


@pytest.fixture
def runtime():
    path = Path(__file__).resolve().parents[1] / "deploy/staging/runtime.py"
    spec = importlib.util.spec_from_file_location("preview_runtime", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_preview_only_mounts_its_profile_and_game_lock(runtime, tmp_path):
    profile = tmp_path / "profiles" / "123"
    lock = tmp_path / "game-start.lock"
    image = "edging-hub-preview:" + "1" * 40
    profile.mkdir(parents=True)
    lock.touch()
    args = runtime.run_arguments(image, profile, lock, name="edging-hub-preview",
                                 revision="1" * 40, live=True, public_origin="https://test.example.org")
    assert args[:2] == ["docker", "run"]
    assert "--publish" not in args and "--restart" not in args
    assert args[args.index("--ip") + 1] == runtime.PREVIEW_ADDRESS
    assert args[args.index("--network") + 1] == runtime.NETWORK
    assert "--privileged" not in args and "--read-only" in args
    assert args[args.index("--cap-drop") + 1] == "ALL"
    assert args[args.index("--user") + 1] == "10000:10000"
    mounts = [args[i + 1] for i, arg in enumerate(args) if arg == "--mount"]
    assert mounts == [f"type=bind,src={profile},dst=/data",
                      f"type=bind,src={lock},dst=/data/.game-start.lock"]
    assert not any("token" in arg.lower() or "docker.sock" in arg for arg in args)


def test_preview_smoke_runs_without_network_or_port(runtime, tmp_path):
    args = runtime.run_arguments("preview-fixture", tmp_path, None, name="preview-smoke", revision="2" * 40)
    assert "--publish" not in args
    assert args[args.index("--network") + 1] == "none"
    assert "--restart" not in args


def test_staging_copy_rejects_symlink_before_copying_files(runtime, tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "hub.sqlite3").write_bytes(b"fixture")
    original = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda path: path.name == "hub.sqlite3" or original(path))
    target = tmp_path / "candidate"
    with pytest.raises(ValueError, match="unsupported"):
        runtime.copy_profile(source, target)
    assert not target.exists()
