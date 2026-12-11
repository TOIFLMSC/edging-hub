"""Install a verified preview without handing deployment credentials to its code."""

import argparse
from contextlib import closing, contextmanager
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import monotonic, sleep
from urllib.parse import urlencode

from runtime import (PREVIEW_ADDRESS, UID, build_image, clear_container, copy_profile, ensure_network,
                     migrate_profile, own_profile, run_arguments)
from staging import StagingFeed, WORKFLOW


ROOT = Path("/var/lib/edging_preview")
MAX_STORAGE = 8 * 1024**3
CONF = Path("/etc/edging-hub-preview")
PORT = 8764
HEALTH_LIMIT = 8192
TIMEOUT = 45
BASE_IMAGE = re.compile(r"(?:docker\.io/)?(?:library/)?python:3\.12[.a-z0-9-]*@sha256:[a-f0-9]{64}")


@contextmanager
def locked(path):
    import fcntl

    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def docker(*args):
    return subprocess.run(["docker", *args], stdout=subprocess.PIPE, text=True, check=True)


class ContainerPreview:
    def __init__(self, root, feed, config):
        self.root = root
        self.feed = feed
        self.config = config

    @staticmethod
    def name(build):
        return f"edging-hub-preview-{build['run']}"

    @staticmethod
    def image(build):
        return f"edging-hub-preview:{build['revision']}"

    def profile(self, build):
        return self.root / "profiles" / str(build["run"])

    def read(self):
        try:
            return json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"live": None, "pending": None}

    def save(self, state):
        with NamedTemporaryFile("w", dir=self.root, encoding="utf-8", delete=False) as handle:
            json.dump(state, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(handle.name, self.root / "state.json")

    def game_fence(self):
        return locked(self.root / "game-start.lock")

    @staticmethod
    def health():
        try:
            with closing(HTTPConnection(PREVIEW_ADDRESS, PORT, timeout=2)) as connection:
                connection.request("GET", "/api/health", headers={"Host": "127.0.0.1"})
                response = connection.getresponse()
                if response.status != 200 or not 1 <= (response.length or 0) <= HEALTH_LIMIT:
                    return {}
                payload = json.loads(response.read(HEALTH_LIMIT))
                return payload if isinstance(payload, dict) else {}
        except (HTTPException, OSError, ValueError):
            return {}

    def wait(self, build):
        deadline = monotonic() + TIMEOUT
        while monotonic() < deadline:
            status = self.health()
            if (status.get("status"), status.get("revision"), status.get("account_mode")) == (
                    "ok", build["revision"], "managed"):
                return True
            sleep(.5)
        return False

    def stop(self, build):
        docker("stop", "--time", "20", self.name(build))

    def remove(self, build):
        clear_container(self.name(build))

    def start_previous(self, build):
        docker("start", self.name(build))

    def launch(self, build):
        command = run_arguments(self.image(build), self.profile(build), self.root / "game-start.lock",
                                name=self.name(build), revision=build["revision"], live=True,
                                public_origin=self.config.get("public_origin"))
        command.insert(2, "--detach")
        subprocess.run(command, check=True, stdout=subprocess.PIPE)

    def smoke(self, build, directory):
        path = directory / "smoke"
        path.mkdir()
        (path / "empty-profile").touch()
        own_profile(path)
        image = self.image(build)
        migrate_profile(image, path)
        name = "edging-hub-preview-smoke"
        clear_container(name)
        command = run_arguments(image, path, None, name=name, revision=build["revision"])
        command.insert(2, "--detach")
        subprocess.run(command, check=True, stdout=subprocess.PIPE)
        probe = ("import json,sys,urllib.request; "
                 "r=json.load(urllib.request.urlopen('http://127.0.0.1:8764/api/health',timeout=1)); "
                 "sys.exit(0 if (r['status'],r['revision'],r['account_mode']) == ('ok',sys.argv[1],'managed') else 1)")
        try:
            until = monotonic() + TIMEOUT
            while monotonic() < until:
                check = subprocess.run(["docker", "exec", name, "python", "-c", probe, build["revision"]],
                                       capture_output=True, timeout=5)
                if check.returncode == 0:
                    return
                sleep(.5)
            raise RuntimeError("offline staging health check failed")
        finally:
            subprocess.run(["docker", "rm", "--force", name], check=True, stdout=subprocess.PIPE)

    def recover(self, state):
        pending = state["pending"]
        if pending is None:
            return
        self.remove(pending)
        previous = state["live"]
        if previous is not None:
            self.start_previous(previous)
            if not self.wait(previous):
                raise RuntimeError("previous staging release failed its health check")
        state["pending"] = None
        self.save(state)

    def switch(self, build, preview):
        with self.game_fence():
            state = self.read()
            live = state["live"]
            if live is not None:
                health = self.health()
                if health.get("revision") != live["revision"] or health.get("active_game") is not False:
                    return False
            self.feed.check_current(preview)
            state["pending"] = build
            self.save(state)
            try:
                profile = self.profile(build)
                if live is None:
                    profile.mkdir(parents=True)
                    (profile / "empty-profile").touch()
                else:
                    self.stop(live)
                    copy_profile(self.profile(live), profile)
                own_profile(profile)
                migrate_profile(self.image(build), profile)
                self.feed.check_current(preview)
                self.launch(build)
                if not self.wait(build):
                    raise RuntimeError("staging release failed its health check")
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                self.recover(state)
                print(f"staging rollout reverted: {type(error).__name__}", flush=True)
                return False
            self.save({"live": build, "previous": live, "pending": None})
            return True

    def retire(self, build, *retained):
        if build is None:
            return
        profile = self.profile(build)
        if profile.parent != self.root / "profiles" or not re.fullmatch(r"[1-9][0-9]*", profile.name):
            raise ValueError("invalid retired staging profile")
        self.remove(build)
        if profile.exists():
            shutil.rmtree(profile)
        if not any(item and item["revision"] == build["revision"] for item in retained):
            subprocess.run(["docker", "image", "rm", self.image(build)], capture_output=True, timeout=30)

    def latest_run(self):
        query = urlencode({"branch": "main", "event": "workflow_dispatch", "status": "success",
                           "actor": self.feed.owner, "per_page": 1})
        runs = self.feed.json(f"/actions/workflows/{WORKFLOW}/runs?{query}")["workflow_runs"]
        return runs[0]["id"] if runs else None

    def poll(self):
        with locked(self.root / "deploy.lock"):
            ensure_network()
            state = self.read()
            if state["pending"] is not None:
                with self.game_fence():
                    self.recover(state)
            live = state["live"]
            if live is not None and not self.health():
                activity = docker("inspect", "--format", "{{.State.Status}}", self.name(live)).stdout.strip()
                if activity in {"created", "exited"}:
                    self.start_previous(live)
                    if not self.wait(live):
                        raise RuntimeError("staging did not recover after server restart")
            run_id = self.latest_run()
            if run_id is None or run_id in ((state["live"] or {}).get("run"), state.get("rejected_run")):
                return
            if (state["live"] is not None and self.health().get("active_game") is not False):
                print("staging update waits for the current game", flush=True)
                return
            with TemporaryDirectory(prefix="verified-", dir=self.root) as temporary:
                directory = Path(temporary)
                preview = self.feed.unpack_preview(run_id, directory)
                build = {"run": run_id, "revision": preview.revision}
                build_image(directory / "ready", self.image(build), self.config["base_image"],
                            Path(__file__).with_name("adapter.py"))
                self.smoke(build, directory)
                if self.switch(build, preview):
                    self.retire(state.get("previous"), state["live"], build)
                    print(f"staging now serves PR #{preview.pr} at {preview.revision}", flush=True)
                elif self.profile(build).exists():
                    current = self.read()
                    current["rejected_run"] = run_id
                    self.save(current)
                    self.retire(build, current["live"], current.get("previous"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=CONF / "project.json")
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8"))
    if not BASE_IMAGE.fullmatch(config["base_image"]):
        raise SystemExit("use a digest-pinned Python 3.12 Docker Official Image")
    token = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "github-token").read_text().strip()
    if not ROOT.is_mount() or shutil.disk_usage(ROOT).total > MAX_STORAGE:
        raise SystemExit("mount the dedicated, size-limited staging volume before starting")
    (ROOT / "profiles").mkdir(mode=0o700, exist_ok=True)
    lock = ROOT / "game-start.lock"
    lock.touch(mode=0o600, exist_ok=True)
    os.chown(lock, UID, UID)
    ContainerPreview(ROOT, StagingFeed(config["repository"], token), config).poll()


if __name__ == "__main__":
    main()
