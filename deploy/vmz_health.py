"""Read-only archive health summary. Services outside the archive are independent."""
import json
from pathlib import Path
import subprocess
import sys
import time

REPORTS = Path('/var/lib/wmz-audit')
SERVICES = {'wmz-collect': 2.5, 'wmz-delta': 180, 'vmz-audit-daily': 55, 'vmz-audit-weekly': 180}


def main():
    now = time.time()
    issues, services, reports = [], {}, {}
    for unit, hours in SERVICES.items():
        info = subprocess.check_output(['systemctl', 'show', unit+'.service', '-p', 'Result',
                                        '-p', 'ActiveState', '-p', 'ExecMainExitTimestamp'], text=True)
        fields = dict(line.split('=', 1) for line in info.splitlines())
        if any(subprocess.run(['systemctl', op, '--quiet', unit+'.timer']).returncode
               for op in ('is-active', 'is-enabled')):
            issues.append(unit+' timer disabled or inactive')
        last = fields['ExecMainExitTimestamp']
        status = fields['ActiveState']
        services[unit] = [status, last]
        if fields['Result'] != 'success' or status == 'failed':
            issues.append(unit+' failed')
        if status == 'activating':
            continue
        if last and last != 'n/a':
            ts = int(subprocess.check_output(['date', '-d', last, '+%s']))
            if now-ts > hours*3600:
                issues.append(unit+' overdue')
        elif unit in ('wmz-collect', 'wmz-delta'):
            issues.append(unit+' last run unavailable')
    for name, hours in [('latest', 27), ('daily', 55), ('weekly', 180)]:
        try:
            report = json.loads((REPORTS/(name+'.json')).read_bytes())
            if now-report['finished'] > hours*3600:
                issues.append(name+' report overdue')
            if report['status'] != 'ok':
                issues.extend(report['errors'][:10] or [name+' audit failed'])
            reports[name] = {k:report.get(k) for k in
                             ('finished','last_delta','video','article','dynamic','pending','files','remote_assets')}
        except (OSError, KeyError, ValueError, TypeError):
            issues.append(name+' report unavailable')
    print(json.dumps(dict(issues=issues, services=services, reports=reports), ensure_ascii=False))
    return int(bool(issues))


if __name__ == '__main__':
    sys.exit(main())
