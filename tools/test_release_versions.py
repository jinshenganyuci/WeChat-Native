"""Keep the two independently released components internally consistent."""
import json
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / 'extensions/wechat-native/plugin/wechat_native'


class ReleaseVersions(unittest.TestCase):
    def test_mobile_release(self):
        version = '0.13.0'
        for component, code in (('app', 14), ('panel', 12)):
            with self.subTest(component=component):
                gradle = (ROOT / 'android' / component / 'build.gradle').read_text()
                self.assertEqual(re.findall(r'(?m)^ +versionCode +(\d+) *$', gradle), [str(code)])
                self.assertEqual(re.findall(r'(?m)^ +versionName +"([^"]+)" *$', gradle), [version])
        daemon = (ROOT / 'daemon/cmd/m2d/main.go').read_text()
        self.assertEqual(re.findall(r'\bVersion: *"([^"]+)"', daemon), [version])

    def test_plugin_release(self):
        version = '0.13.0'
        plugin = (PLUGIN / 'plugin.yaml').read_text()
        dashboard = json.loads((PLUGIN / 'dashboard/manifest.json').read_text())
        self.assertEqual(re.findall(r'(?m)^version: +(\S+) *$', plugin), [version])
        self.assertEqual(dashboard['version'], version)
