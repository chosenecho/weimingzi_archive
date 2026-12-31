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
        self.rid=rid
        self.verified={}
        for x in assets:
            digest = asr_delta.sha(files[x["name"]].read_bytes())
            if self._readback(x["id"], x["size"]) != digest:
                raise ValueError("Readback mismatch")
            self.verified[x["name"]]=[digest,x["size"]]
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


def send(command):
    return asr_delta.transfer("qa1725 " + command, account="wmzfeed" if kind=="archive" else "wmzasrfeed")


def run():
    import base64, gzip, tempfile, time
    if kind=="archive":
        os.environ["WMZ_ASR_SSH"]=os.environ.pop("WMZ_FEED_SSH")
    data=send("fetch")
    key=asr_delta.sha(data)
    print("FETCHED",kind,key,len(data))
    with tempfile.TemporaryDirectory() as tmp:
        hub.dest=Path(tmp)/"batch"
        try:
            if kind=="archive":
                deliver.unpack(data,hub.dest)
                hub.production_tag=deliver.validate(hub.dest)["tag"]
                deliver.publish(hub.dest,rev,hub)
            else:
                batch=json.loads(gzip.decompress(data))
                asr_delta.check_scope(batch['rows'],asr_delta.public_keys())
                m=asr_delta.build(batch,hub.dest)
                hub.production_tag=m["tag"]
                asr_delta.publish(hub,hub.dest,m,len(batch["rows"]),rev)
            raise RuntimeError("missing verification")
        except Complete:
            pass
        proof=dict(key=key,id=hub.rid,tag=hub.production_tag,run=os.environ["GITHUB_RUN_ID"],draft=True,files=hub.verified)
        if send("ack "+base64.urlsafe_b64encode(asr_delta.encode(proof)).decode()).strip()!=b'OK':
            raise ValueError("receipt refused")
        for i in range(12):
            if send("status "+key).decode().strip()==proof["run"]:
                print("ECS_CONFIRMED",kind,key,proof['run'],hub.rid,flush=True)
                return
            time.sleep(1)
        raise RuntimeError("unconfirmed")
if sys.argv[2] == "cleanup":
    cleanup()
else:
    try:
        run()
    finally:
        cleanup()
