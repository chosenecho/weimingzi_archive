"""Real processes exercise destination lock lifetime and public restore entrypoints."""
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import restore
from test_restore_merge import BASE, DELTA, make_release

ROOT = Path(__file__).resolve().parents[1]
CHILD = r'''
import json, sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import restore
mode, dest, work = sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4])
def pause():
    print('READY', flush=True)
    sys.stdin.readline()
if mode in ('hold', 'exception'):
    try:
        with restore.restore_to_destination(dest):
            pause()
            if mode == 'exception':
                raise RuntimeError('injected')
    except RuntimeError:
        if mode != 'exception':
            raise
elif mode == 'single':
    real_load = restore.load_restore_state
    def load(path):
        pause()
        return real_load(path)
    with patch.object(restore, 'load_restore_state', side_effect=load):
        manifest = json.loads((work / 'MANIFEST.json').read_text())
        restore.restore_single_release(repo='o/r', tag=manifest['tag'], work_dir=work,
            dest_dir=dest, preset='light', groups=None, modules=None, tiers=None,
            online=False, skip_verify=False, list_only=False)
elif mode == 'latest':
    targets = json.loads(sys.argv[5])
    real_apply = restore._restore_single_release_locked
    count = 0
    def apply(**kwargs):
        global count
        result = real_apply(**kwargs)
        count += 1
        if count == 1:
            pause()
        return result
    sys.argv = ['restore', '--modules', 'asr', '--dest', str(dest), '--cache-dir', str(work)]
    with patch.object(restore, 'resolve_latest_tags_by_module', return_value=targets), \
         patch.object(restore, '_restore_single_release_locked', side_effect=apply):
        raise SystemExit(restore.main())
'''


class RestoreLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.dest = self.root / 'dest'
        self.work = self.root / 'work'
        make_release(self.work)
        self.children = []

    def tearDown(self):
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=10)
        self.tmp.cleanup()

    def start(self, mode='hold', work=None, extra=()):
        child = subprocess.Popen(
            [sys.executable, '-u', '-c', CHILD, str(ROOT / 'scripts'), mode,
             str(self.dest), str(work or self.work), *extra],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding='utf-8', env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})
        self.children.append(child)
        lines = queue.Queue()
        def read_ready():
            for line in child.stdout:
                if line.strip() == 'READY':
                    lines.put(True)
                    return
            lines.put(False)
        threading.Thread(target=read_ready, daemon=True).start()
        try:
            ready = lines.get(timeout=20)
        except queue.Empty:
            self.fail('child did not signal lock acquisition within timeout')
        if not ready:
            self.fail('child exited before handshake: ' + child.stderr.read())
        return child

    def release(self, child):
        output, error = child.communicate('\n', timeout=20)
        self.assertEqual(child.returncode, 0, output + error)

    def contender(self, *args):
        return subprocess.run([sys.executable, str(ROOT / 'scripts/restore.py'),
            '--src-dir', str(self.work), '--dest', str(self.dest), *args],
            capture_output=True, text=True, encoding='utf-8', timeout=20)

    def test_normal_exception_and_forced_exit_release_os_lock(self):
        for mode in ('hold', 'exception', 'kill'):
            with self.subTest(mode=mode):
                child = self.start('hold' if mode == 'kill' else mode)
                collision = self.contender()
                self.assertEqual(collision.returncode, 1)
                self.assertIn('Another restore is running', collision.stderr)
                self.assertIn(str(self.dest.resolve()), collision.stderr)
                if mode == 'hold':
                    with restore.restore_to_destination(self.root / 'other'):
                        with self.assertRaisesRegex(RuntimeError, 'Another restore'):
                            with restore.restore_to_destination(self.dest / '..' / 'dest'):
                                self.fail('equivalent destination acquired twice')
                if mode == 'kill':
                    child.kill()
                    child.communicate(timeout=10)
                else:
                    self.release(child)
                with restore.restore_to_destination(self.dest):
                    self.assertEqual((self.dest / '.weimingzi-restore.lock').stat().st_size, 0)

    def test_public_single_entry_locks_before_state_read_and_list_ignores_lock(self):
        listing = self.contender('--list')
        self.assertEqual(listing.returncode, 0, listing.stderr)
        self.assertFalse(self.dest.exists())
        child = self.start('single')
        self.assertFalse((self.dest / '.weimingzi-restore.json').exists())
        collision = self.contender()
        self.assertEqual(collision.returncode, 1)
        self.assertIn('Another restore', collision.stderr)
        self.assertFalse((self.dest / '.weimingzi-restore.json').exists())
        listing = self.contender('--list')
        self.assertEqual(listing.returncode, 0, listing.stderr)
        self.assertIn('Matched 1 asset', listing.stdout)
        self.assertFalse((self.dest / 'data').exists())
        self.release(child)
        self.assertIn(BASE, restore.load_restore_state(self.dest / '.weimingzi-restore.json')['releases'])

    def test_latest_holds_one_lock_between_versions(self):
        cache = self.root / 'cache'
        make_release(cache / BASE)
        make_release(cache / DELTA, DELTA, 'new', 'delta', 2)
        for tag in (BASE, DELTA):
            (cache / tag / 'SHA256SUMS.txt').write_text('')
        child = self.start('latest', cache, (json.dumps([['asr', BASE], ['asr', DELTA]]),))
        state_path = self.dest / '.weimingzi-restore.json'
        before = state_path.read_bytes()
        self.assertIn(BASE, json.loads(before)['releases'])
        self.assertNotIn(DELTA, json.loads(before)['releases'])
        collision = self.contender()
        self.assertEqual(collision.returncode, 1)
        self.assertIn('Another restore', collision.stderr)
        self.assertEqual(state_path.read_bytes(), before)
        self.release(child)
        self.assertEqual(set(restore.load_restore_state(state_path)['releases']), {BASE, DELTA})


if __name__ == '__main__':
    unittest.main()
