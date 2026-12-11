"""Resolve a staging artifact from an owner-dispatched, checked PR revision."""

from dataclasses import dataclass
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from pull_release import GitHub, unpack


WORKFLOW = "staging.yml"
ARTIFACT = re.compile(r"preview-pr-([1-9][0-9]{0,8})-([a-f0-9]{40})")
RUN_TITLE = re.compile(r"Stage PR #([1-9][0-9]{0,8}) @ ([a-f0-9]{40})")
SHA = re.compile(r"[a-f0-9]{40}")
DIGEST = re.compile(r"sha256:[a-f0-9]{64}")


@dataclass(frozen=True)
class Preview:
    pr: int
    revision: str

    @classmethod
    def from_name(cls, name):
        match = ARTIFACT.fullmatch(name)
        if match is None:
            raise ValueError("unexpected staging artifact name")
        return cls(int(match[1]), match[2])

    def metadata(self):
        return {"pr": self.pr, "revision": self.revision}

    def check_pull(self, pull, repository):
        if (pull["number"], pull["state"], pull["base"]["ref"], pull["base"]["repo"]["full_name"],
                pull["head"]["sha"]) != (self.pr, "open", "main", repository, self.revision):
            raise ValueError("staging selection no longer corresponds to an open PR head")


class StagingFeed(GitHub):
    def __init__(self, repository, token):
        super().__init__(repository, "main", WORKFLOW, "preview", token)
        self.owner = repository.split("/", 1)[0].lower()

    def approved(self, run_id):
        run = self.json(f"/actions/runs/{run_id}")
        path = f".github/workflows/{WORKFLOW}"
        if (
            run["id"] != run_id
            or run["path"] not in (path, f"{path}@main", f"{path}@refs/heads/main")
            or run["head_repository"]["full_name"] != self.repository
            or run["head_branch"] != "main"
            or run["event"] != "workflow_dispatch"
            or (run["status"], run["conclusion"]) != ("completed", "success")
            or run["actor"]["login"].lower() != self.owner
            or run["triggering_actor"]["login"].lower() != self.owner
            or not SHA.fullmatch(run.get("head_sha") or "")
        ):
            raise ValueError("staging workflow was not approved on main by the repository owner")
        page = self.json(f"/actions/runs/{run_id}/artifacts")
        if page["total_count"] != 1 or len(page["artifacts"]) != 1:
            raise ValueError("expected exactly one staging artifact")
        artifact = page["artifacts"][0]
        if artifact["expired"] or not DIGEST.fullmatch(artifact.get("digest") or ""):
            raise ValueError("staging artifact digest is unavailable")
        preview = Preview.from_name(artifact["name"])
        selection = RUN_TITLE.fullmatch(run.get("display_title") or "")
        if selection is None or preview != Preview(int(selection[1]), selection[2]):
            raise ValueError("the artifact does not match the owner-selected PR and revision")
        self.check_current(preview)
        return preview, artifact

    def check_current(self, preview):
        preview.check_pull(self.json(f"/pulls/{preview.pr}"), self.repository)

    def unpack_preview(self, run_id, directory):
        preview, artifact = self.approved(run_id)
        with TemporaryDirectory(prefix="stage-", dir=directory) as temporary:
            folder = Path(temporary)
            archive = self.download(artifact, folder)
            candidate = folder / "payload"
            unpack(archive, candidate, preview.revision)
            if json.loads((candidate / "preview.json").read_text(encoding="utf-8")) != preview.metadata():
                raise ValueError("sealed staging metadata does not match the approved PR")
            self.check_current(preview)
            candidate.rename(directory / "ready")
        return preview
