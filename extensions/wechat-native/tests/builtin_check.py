"""Validate the contents of an installed native release without shadowing it."""
from html.parser import HTMLParser
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit


HERMES = Path('/opt/hermes')
EXTENSION = Path(__file__).resolve().parents[1]
BACKED_UP_CRON_FILES = {
    'cron/delivery_outcome.py', 'tools/cronjob_consent.py', 'tools/cronjob_tools.py',
    'cron/jobs.py', 'cron/job_definition.py', 'cron/scheduler_delivery.py', 'hermes_cli/web_server_cron.py',
}
SCHEDULER_FILES = {'cron/scheduler.py', 'cron/scheduler_prompt.py'}
PROJECT_FILES = {'gateway/session_recovery.py', 'tui_gateway/methods_projects.py'}
GROUP_FILES = {'agent/interrupt_control.py', 'gateway/run_turn.py', 'gateway/session_execution.py'}
RUNTIME_FILES = BACKED_UP_CRON_FILES | SCHEDULER_FILES | PROJECT_FILES | GROUP_FILES


def installed_file(path):
    assert path.is_file() and path.resolve() == path, path
    assert not os.access(path, os.W_OK), (path, 'writable by the Hermes process')
    return path.read_bytes()


def check_plugin():
    assert installed_file(HERMES / '.wechat-native-builtin') in (b'1', b'1\n')
    plugin = HERMES / 'plugins/wechat_native'
    assert plugin.is_dir() and plugin.resolve() == plugin and not os.access(plugin, os.W_OK)
    source = EXTENSION / 'plugin/wechat_native'
    expected = {path.relative_to(source) for path in source.rglob('*')
                if path.is_file() and '__pycache__' not in path.parts
                and (path.suffix == '.py' or path.name in {'plugin.yaml', 'manifest.json', 'compatibility.json'})}
    installed = set()
    for path in plugin.rglob('*'):
        if '__pycache__' in path.relative_to(plugin).parts or path.suffix == '.pyc':
            continue
        assert not path.is_symlink(), path
        if path.is_dir():
            assert not os.access(path, os.W_OK), path
        else:
            installed.add(path.relative_to(plugin))
    assert expected and installed == expected, (sorted(installed - expected), sorted(expected - installed))
    for rel in sorted(expected):
        want = (source / rel).read_bytes()
        if rel == Path('plugin.yaml'):
            assert want.count(b'\nkind: platform\n') == 1
            want = want.replace(b'\nkind: platform\n', b'\nkind: standalone\n')
        assert installed_file(plugin / rel) == want, rel
    print(f'PASS built-in WeChat Native plugin ({len(expected)} files)')


def check_runtime():
    upstream = Path('/opt/wn-upstream')
    # Earlier images back up six originals. The patcher can recover other
    # originals by byte-exact reversal followed by its pinned digest check.
    # Always verify the regenerated files against the installed runtime.
    for name in BACKED_UP_CRON_FILES | PROJECT_FILES:
        installed_file(upstream / name)
    for name in SCHEDULER_FILES | GROUP_FILES:
        if (upstream / name).exists():
            installed_file(upstream / name)
    with tempfile.TemporaryDirectory(prefix='wn-builtin-runtime-') as tmp:
        expected = Path(tmp)
        subprocess.run([sys.executable, '-B', str(EXTENSION / 'runtime/cron_patch.py'),
                        str(upstream), str(expected)], check=True)
        assert {str(path.relative_to(expected)) for path in expected.rglob('*.py')} == RUNTIME_FILES
        for name in sorted(RUNTIME_FILES):
            assert installed_file(HERMES / name) == (expected / name).read_bytes(), name
    print('PASS built-in WeChat Native runtime files match the locked baseline patch')


class WebappIndex(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'script' and attrs.get('src'):
            self.scripts.append(attrs['src'])


def check_webapp():
    dist = HERMES / 'apps/desktop/dist-webapp'
    index = WebappIndex()
    index.feed(installed_file(dist / 'index.html').decode('utf-8'))
    assert index.scripts, 'Webapp entry script is missing'
    for src in index.scripts:
        ref = urlsplit(src)
        assert not ref.scheme and not ref.netloc and '..' not in Path(ref.path).parts, src
        assert installed_file(dist / ref.path.lstrip('/')), src
    # Check the management panel, routine recipient picker and sidebar group names.
    required = {b'/api/plugins/wechat_native/rooms/', b'/api/plugins/wechat_native/updates/', b'/permissions/mcp', b'/api/plugins/wechat_native/delivery/mcp?profile=default', b'/api/plugins/wechat_native/delivery/targets?profile=default',
                b'/api/plugins/wechat_native/session-room?profile=default', b'wechat_native'}
    for script in dist.rglob('*.js'):
        data = installed_file(script)
        required = {needle for needle in required if needle not in data}
        if not required:
            break
    assert not required, ('Missing WeChat Native Webapp features', sorted(required))
    print('PASS built-in WeChat Native Webapp management, routine delivery and sidebar assets')


if __name__ == '__main__':
    if not __debug__ or os.geteuid() == 0 or {name for _, name in socket.if_nameindex()} != {'lo'}:
        raise SystemExit('Run as Hermes in an isolated container')
    check_plugin()
    check_runtime()
    check_webapp()
