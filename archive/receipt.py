"""Private ECS handoff between the configured biliyt process and the publisher."""
import json
from pathlib import Path
import subprocess
import sys

import storage as fs
from storage import require

HOME = Path('/var/lib/wmz-collector')
LIVE = Path('/var/lib/wmz-release/.state/live')
BINARY = Path('/opt/wmz-collector/current/venv/bin/biliyt')
TARGET = 'bili_23191782'
PREFIX = 'bilibili/' + TARGET + '/'


def inventory(home):
    source = fs.root_path(home/'downloads')
    files, skipped = fs.inventory(source)
    require(not any(reason == 'foreign' for _, reason in skipped), '交付目录混入其他目标')
    for key in files:
        require(key.startswith(PREFIX) and (source/key).stat().st_nlink == 1,
                '交付来源异常或文件存在硬链接')
    return files


def fingerprints(home):
    files = inventory(home)
    result = {key: fs.digest(home/'downloads'/key) for key in files}
    require(files == inventory(home), '采集文件正在变化')
    return result


def read(path):
    return json.loads(path.read_bytes())


def save(path, data):
    tmp = path.with_suffix('.tmp')
    with tmp.open('w', encoding='utf-8') as stream:
        json.dump(data, stream, sort_keys=True, separators=(',', ':'))
    tmp.replace(path)


def check_report(report, last_id):
    require(report['mode'] == 'sync' and report['run_id'] and report['run_id'] != last_id
            and report['finished_at'] and len(report['targets']) == 1, '采集报告缺失、重复或目标不唯一')
    target = report['targets'][0]
    require(target['platform'] == 'bilibili' and target['target_id'] == TARGET
            and target['dry_run'] is False and target['failed'] == 0 and not target['errors'],
            '采集未完成或来源不符')


def run(home, command):
    """An interrupted/failed run is never publishable. Normal failures can be retried."""
    marker = home/'.incomplete'
    receipt = home/'delivery.json'
    report = home/'state/last_run.json'
    (home/'downloads').mkdir(exist_ok=True)
    before = fingerprints(home)
    if receipt.exists():
        previous = read(receipt)
        require(before == previous['files'], '发现采集过程以外的文件变化，停止接收')
    else:
        require(not before and not report.exists(), '非空交付目录缺少来源记录')
    previous_id = read(report)['run_id'] if report.exists() else None
    marker.touch()
    code = subprocess.run(command, check=False).returncode
    # Only a started collector may update the retry inventory.
    record = dict(files=fingerprints(home), run_id=None)
    save(receipt, record)
    require(code == 0, 'biliyt 同步失败')
    current = read(report)
    check_report(current, previous_id)
    record['run_id'] = current['run_id']
    save(receipt, record)
    marker.unlink()


def approved(source, home):
    require(source == fs.root_path(home/'downloads'), '正式发布只接受新采集目录')
    require(not (home/'.incomplete').exists(), '采集未完成')
    proof = read(fs.inside(home, 'delivery.json'))
    require(proof['run_id'] and inventory(home).keys() == proof['files'].keys(),
            '交付目录与本次采集不符')
    return proof


if __name__ == '__main__':
    require(len(sys.argv) == 1, '不接受外部交付目录或采集命令')
    run(HOME, [str(BINARY), 'sync', '--config', str(HOME/'config.yaml')])
