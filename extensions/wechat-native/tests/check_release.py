"""Compare the effective Compose model and the built release with the unmodified service."""
import json
import os
from pathlib import Path
import subprocess
import sys

extension = Path(__file__).resolve().parents[1]
root = extension.parents[1]


def compose(*args):
    raw = subprocess.check_output([*args, 'config', '--format', 'json'], cwd=root,
                                  env={**os.environ, 'WN_ENABLED': '0', 'WN_ENDPOINT': 'https://phone.invalid'})
    result = json.loads(raw)
    assert set(result['services']) == {'hermes'}
    return result['services']['hermes']


name, = sys.argv[1:]
service = compose('docker', 'compose', '-f', 'compose.yaml')
optional = compose('bash', extension / 'scripts/compose.sh', name)
bundle = root / 'wechat-native-private/releases' / name
assert service == compose('docker', 'compose', '-f', 'compose.yaml')
assert not any(key.startswith('WN_') for key in service['environment'])
assert optional['environment']['WN_ENABLED'] == '0'
assert optional['image'] == (bundle / 'image').read_text().strip()
for field in ('ports', 'command', 'restart', 'logging', 'shm_size', 'stop_grace_period'):
    assert optional[field] == service[field], field
assert service['environment'].items() <= optional['environment'].items()
original = {row['target']: row for row in service['volumes']}
assert set(original) == {'/opt/data', '/workspace'}
mounts = {row['target']: row for row in optional['volumes']}
for target, mount in original.items():
    assert mounts.pop(target) == mount
for target, row in mounts.items():
    path = Path(row['source'])
    assert row['type'] == 'bind' and row['bind'].get('create_host_path', False) is False
    assert bool(row.get('read_only')) == (target != '/opt/wn-state')
    assert path.is_relative_to(root / 'wechat-native-private')
    if target not in ('/opt/wn-device', '/opt/wn-state'):
        assert path.is_relative_to(bundle) and path.exists()
assert set(mounts) == {
    '/opt/wn-device', '/opt/wn-state', '/opt/data/plugins/wechat_native',
    '/opt/hermes/apps/desktop/dist-webapp',
    '/opt/hermes/cron/jobs.py', '/opt/hermes/cron/job_definition.py',
    '/opt/hermes/cron/scheduler.py', '/opt/hermes/cron/scheduler_prompt.py',
    '/opt/hermes/cron/scheduler_delivery.py', '/opt/hermes/hermes_cli/web_server_cron.py',
    '/opt/hermes/gateway/session_recovery.py', '/opt/hermes/gateway/run_turn.py', '/opt/hermes/gateway/session_execution.py',
    '/opt/hermes/tui_gateway/methods_projects.py',
}
for path in (extension / 'plugin/wechat_native').rglob('*'):
    if path.is_file() and '__pycache__' not in path.parts:
        assert path.read_bytes() == (bundle / 'plugin' / path.relative_to(extension / 'plugin/wechat_native')).read_bytes()
assert (bundle / 'webapp/index.html').stat().st_size > 0
print('PASS stock Compose unchanged, prepared files verified, no new service or port')
