"""Build the initial Bilibili comment index from an extracted, verified public baseline."""
from pathlib import Path
import argparse
import hashlib
import json
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'archive'))
from delta import BASE_SHA, THREAD_SHA
import storage as fs

def generate(baseline, output):
    catalog = baseline/'catalog.sqlite'
    fs.require(fs.digest(catalog)==BASE_SHA, 'Incorrect baseline')
    threads = {}
    with sqlite3.connect(catalog.resolve().as_uri()+'?mode=ro', uri=True) as db:
        for path, code, digest in db.execute("""
            SELECT stored_path, code, sha256 FROM inventory
            WHERE platform='bilibili' AND role='comment' AND source_path LIKE '%.json'
        """):
            item = fs.inside(baseline.resolve(), path)
            fs.require(fs.digest(item)==digest, 'Comment bundle does not match baseline')
            data = json.loads(item.read_bytes())
            threads[f"{data['type']}-{data['oid']}"] = code
    raw = json.dumps(threads).encode()
    fs.require(hashlib.sha256(raw).hexdigest()==THREAD_SHA, 'Unexpected thread index')
    with output.open('xb') as stream:
        stream.write(raw)

if __name__=='__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('baseline', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    generate(args.baseline, args.output)
