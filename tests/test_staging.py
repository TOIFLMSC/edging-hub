import json
from pathlib import Path
import zipfile

import pytest


REPO = "owner/edging-hub"
REVISION = "1" * 40
WORKFLOW_REVISION = "2" * 40
RUN = 89
NAME = f"preview-pr-42-{REVISION}"


@pytest.fixture
def feed(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "deploy/pull-cd"
    monkeypatch.syspath_prepend(str(path))
    from staging import StagingFeed

    class FakeGitHub(StagingFeed):
        def __init__(self):
            super().__init__(REPO, None)
            self.run = {
                "id": RUN, "display_title": f"Stage PR #42 @ {REVISION}", "path": ".github/workflows/staging.yml", "head_sha": WORKFLOW_REVISION,
                "head_branch": "main", "event": "workflow_dispatch", "status": "completed", "conclusion": "success",
                "head_repository": {"full_name": REPO},
                "actor": {"login": "owner"}, "triggering_actor": {"login": "owner"},
            }
            self.pr = {
                "number": 42, "state": "open", "base": {"ref": "main", "repo": {"full_name": REPO}},
                "head": {"sha": REVISION},
            }
            self.artifacts = {
                "total_count": 1,
                "artifacts": [{"id": 13, "name": NAME, "expired": False, "digest": "sha256:" + "3" * 64}],
            }

        def json(self, endpoint):
            return {
                f"/actions/runs/{RUN}": self.run,
                f"/actions/runs/{RUN}/artifacts": self.artifacts,
                "/pulls/42": self.pr,
            }[endpoint]

    return FakeGitHub()


def test_selects_verified_head_from_owner_dispatch(feed):
    candidate, artifact = feed.approved(RUN)
    assert (candidate.pr, candidate.revision, artifact["id"]) == (42, REVISION, 13)


@pytest.mark.parametrize(("record", "field", "value"), [
    ("run", "path", ".github/workflows/ci.yml"),
    ("run", "event", "pull_request"),
    ("run", "head_branch", "codex/source"),
    ("run", "conclusion", "failure"),
    ("run", "head_repository", {"full_name": "fork/edging-hub"}),
    ("run", "actor", {"login": "outside-user"}),
    ("run", "triggering_actor", {"login": "outside-user"}),
    ("run", "display_title", f"Stage PR #41 @ {REVISION}"),
    ("run", "display_title", "Stage PR #42 @ " + "4" * 40),
    ("pr", "state", "closed"),
    ("pr", "head", {"sha": "4" * 40}),
    ("pr", "base", {"ref": "other", "repo": {"full_name": REPO}}),
    ("artifact", "expired", True),
    ("artifact", "digest", None),
    ("artifact", "name", f"app-{REVISION}"),
])
def test_rejects_unapproved_or_stale_previews(feed, record, field, value):
    target = feed.artifacts["artifacts"][0] if record == "artifact" else getattr(feed, record)
    target[field] = value
    with pytest.raises(ValueError):
        feed.approved(RUN)


@pytest.mark.parametrize(("pr", "matches"), [(42, True), (41, False)])
def test_unpack_requires_matching_sealed_metadata(feed, tmp_path, monkeypatch, pr, matches):
    from bundle import bundle

    source = tmp_path / "source"
    source.mkdir()
    (source / "preview.json").write_text(json.dumps({"pr": pr, "revision": REVISION}))
    (source / "install-inputs").mkdir()
    (source / "install-inputs" / "example.whl").write_bytes(b"fixture")
    bundle(source, REVISION)
    archive = tmp_path / "download.zip"
    with zipfile.ZipFile(archive, "w") as result:
        for path in source.rglob("*"):
            if path.is_file():
                result.write(path, path.relative_to(source).as_posix())
    monkeypatch.setattr(feed, "download", lambda artifact, target: archive)
    if matches:
        assert feed.unpack_preview(RUN, tmp_path).revision == REVISION
        assert (tmp_path / "ready" / "REVISION").read_text().strip() == REVISION
    else:
        with pytest.raises(ValueError, match="metadata"):
            feed.unpack_preview(RUN, tmp_path)
        assert not (tmp_path / "ready").exists()
