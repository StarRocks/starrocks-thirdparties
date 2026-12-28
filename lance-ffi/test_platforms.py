"""Exercise the platform matrix and reject mislabelled or incompatible packages."""
import importlib.util
import json
from pathlib import Path
import platform
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('check_package', ROOT / 'check-package.py')
checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checker)


class PlatformTest(unittest.TestCase):
    def test_metadata_contains_all_distribution_architecture_pairs(self):
        data = json.loads(subprocess.check_output(['bash', str(ROOT / 'build.sh'), '--metadata'],
                                                 cwd='/tmp', universal_newlines=True))
        self.assertEqual({os + '-' + arch for os in ['centos7', 'rocky9', 'ubuntu24']
                          for arch in ['x86_64', 'aarch64']}, set(data['platforms']))

    def test_unknown_platform_fails_before_docker(self):
        result = subprocess.run(['bash', str(ROOT / 'build.sh'), '--platform', 'unknown-' + platform.machine()],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn('Unsupported Lance build platform', result.stderr)

    def test_each_os_enforces_its_own_glibc_floor(self):
        symbols = '\n'.join('0000 T ' + name for name in [
            'sr_lance_reader_open', 'sr_lance_reader_open_fragments', 'sr_lance_reader_open_with_options',
            'sr_lance_reader_open_with_reader_options', 'sr_lance_take_rows',
            'sr_lance_reader_next',
            'sr_lance_reader_close', 'sr_lance_reader_version', 'sr_lance_free_error'])
        for os, version, succeeds in [('centos7', '2.17', True), ('centos7', '2.18', False),
                                     ('rocky9', '2.34', True), ('rocky9', '2.39', False),
                                     ('ubuntu24', '2.39', True), ('ubuntu24', '2.40', False)]:
            with self.subTest(os=os, version=version), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                manifest = root / 'share/lance/manifest.json'
                manifest.parent.mkdir(parents=True)
                manifest.write_text('{}')
                output = ['(NEEDED) Shared library: [libc.so.6]', 'GLIBC_' + version, symbols]
                with patch.object(checker.subprocess, 'check_output', side_effect=output):
                    if succeeds:
                        checker.check(root, os)
                        self.assertEqual(os, json.loads(manifest.read_text())['build_os'])
                        self.assertEqual(version, json.loads(manifest.read_text())['glibc_floor'])
                    else:
                        with self.assertRaisesRegex(RuntimeError, 'exceeds'):
                            checker.check(root, os)
