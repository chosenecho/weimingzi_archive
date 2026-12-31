"""ECS-triggered synthetic draft round trip. Never transition to public."""

import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "tests"))
import asr_delta
import deliver
import github_release as gh
from test_asr_delta import AsrDelivery
from test_delta import Delta

repo = asr_delta.REPO
if (
    os.environ["GITHUB_EVENT_NAME"] != "workflow_dispatch"
    or os.environ["GITHUB_REPOSITORY"] != repo
    or os.environ["GITHUB_REF"] != "refs/heads/main"
):
    raise RuntimeError("Unexpected workflow context")
event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
if event["inputs"].get("draft_test") not in (True, "true"):
    raise RuntimeError("Draft test not selected")
kind = sys.argv[1]
rev = os.environ["GITHUB_SHA"]
tag = (
    f"qa-draft-{kind}-{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
)
root = f"repos/{repo}/releases"


class Complete(Exception):
    pass


class DraftOnly(gh.GitHub):
    def find(self, name):
        if name == self.production_tag:
            return None
        return super().find(name)

    def create(self, name, revision, title, body):
        if name != self.production_tag or revision != rev:
            raise ValueError("Unexpected identity")
        row = super().create(tag, rev, title, body)
        print("DRAFT", row["id"], tag, row["author"]["login"], flush=True)
        if row["author"]["login"] != "github-actions[bot]":
            raise ValueError("Unexpected writer")
        return dict(row, tag_name=name)

    def publish(self, rid, name, **kwargs):
        row = gh._request(
            "GET", f"/{root}/{rid}", accept="application/vnd.github.html+json"
        )
        if not row["draft"] or row["tag_name"] != tag or name != self.production_tag:
            raise ValueError("Unexpected draft")
        gh.check_rendered(row["body_html"])
        files = {f.name: f for f in self.dest.iterdir()}
        assets = self.assets(rid)
        if len(assets) != (5 if kind == "archive" else 6) or set(files) != {
            x["name"] for x in assets
        }:
            raise ValueError("Wrong asset list")
        for x in assets:
            digest = asr_delta.sha(files[x["name"]].read_bytes())
            if self._readback(x["id"], x["size"]) != digest:
                raise ValueError("Readback mismatch")
            print("READBACK", x["name"], x["size"], digest, flush=True)
        print("VERIFIED", len(assets), "draft=true", flush=True)
        raise Complete


hub = DraftOnly(repo)


def cleanup():
    row = gh.GitHub(repo).find(tag)
    if not row:
        print("ABSENT", tag)
        return
    if (
        not row["draft"]
        or row["author"]["login"] != "github-actions[bot]"
        or row["target_commitish"] != rev
        or row["tag_name"] != tag
    ):
        raise ValueError("Refusing unrelated release")
    subprocess.run(["gh", "api", "-X", "DELETE", f"{root}/{row['id']}"], check=True)
    if gh.GitHub(repo).find(tag):
        raise ValueError("Draft still present")
    print("DELETED", row["id"], tag)


def run():
    t = Delta() if kind == "archive" else AsrDelivery()
    t.setUp()
    try:
        if kind == "archive":
            t.video()
            hub.production_tag = t.cycle(seed=t.seed)
            hub.dest = t.out
            deliver.publish(t.out, rev, hub)
        else:
            m = asr_delta.build(t.batch, t.dest)
            hub.production_tag = m["tag"]
            hub.dest = t.dest
            asr_delta.publish(hub, t.dest, m, 1, rev)
        raise RuntimeError("Missing draft verification")
    except Complete:
        pass
    finally:
        t.doCleanups()


if sys.argv[2] == "cleanup":
    cleanup()
else:
    try:
        run()
    finally:
        cleanup()
