"""Build the local MCP index from the public polished baseline."""
import argparse
import hashlib
import shutil
import sqlite3
import tarfile
import tempfile
from pathlib import Path
from urllib.request import urlopen

from build_index import INDEX, build


TAG = "polished-base-2017.12.14-2026.11.26"
URL = f"https://github.com/chosenecho/weimingzi_archive/releases/download/{TAG}"
# Pin the public archives, including the source database used for per-file hashes.
ASSETS = {
    "polished-meta-db.tar.gz": "2d545b2ab5aff5b641303eebba2198137d015614933e3468718b7bac0af7425a",
    "polished-bili_23191782-md.tar.gz": "887a41fb7150c8e6b5a387f610509ee33b87692580481ebb2a8b43f3058875f5",
    "polished-yt_wujixuanshi-md.tar.gz": "6a45afb9785c3777c9744a31c6daf6ec5599aaa607a53191ab6b8bda64ebe187",
}


def restore(archive, root, digest):
    if hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
        raise ValueError(f"SHA-256 mismatch: {archive.name}")
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar:
            path = (root / member.name).resolve()
            if (not member.isfile() or not path.is_relative_to(root / "data")
                    or (path.suffix != ".md" and path != root / "data/db/polished.db")):
                raise ValueError(f"Unexpected archive entry: {member.name}")
            path.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(member) as source, path.open("xb") as target:
                shutil.copyfileobj(source, target)


def install(assets=None, output=INDEX):
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE VIRTUAL TABLE probe USING fts5(text)")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as folder:
        root = Path(folder).resolve()
        for name, digest in ASSETS.items():
            print(f"Checking {name}", flush=True)
            archive = root / name
            if assets is None:
                with urlopen(f"{URL}/{name}", timeout=120) as response, archive.open("xb") as f:
                    shutil.copyfileobj(response, f)
            else:
                shutil.copyfile(assets / name, archive)
            restore(archive, root, digest)
        return build(root, output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", type=Path, help="Directory containing all three downloaded .tar.gz archives")
    args = parser.parse_args()
    print("Videos, paragraphs:", install(args.assets))
    print("Index:", INDEX)
