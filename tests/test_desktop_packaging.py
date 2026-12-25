"""Offline checks for Windows GUI locks and the desktop release allowlist."""
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from adapters.desktop import package_windows as package


class DesktopPackagingTests(unittest.TestCase):
    def test_standalone_archive_contains_no_server_or_secrets(self):
        from zipfile import ZipFile
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'worker.zip'
            package.package_worker(archive)
            with ZipFile(archive) as dist:
                self.assertIsNone(dist.testzip())
                names = dist.namelist()
                self.assertIn('Clonoth-Computer-Use/plugins/computer_use/worker/__main__.py', names)
                for sdk_file in package.SDK_FILES:
                    self.assertIn('Clonoth-Computer-Use/' + sdk_file, names)
                self.assertFalse(any('/data/' in n or n.endswith(('.env', 'manager.py', 'api.py')) for n in names))

    def test_worker_and_desktop_pins_match(self):
        pins = {}
        for name in ('windows.lock', 'windows-gui-sources.lock', 'windows-gui-build.lock'):
            lines = (package.HERE / name).read_text(encoding='utf-8').replace('\\\n', ' ')
            for line in lines.splitlines():
                if not line or line.startswith('#'):
                    continue
                requirement, *hashes = line.split()
                dist, version = requirement.split('==')
                self.assertNotIn(dist, pins)
                self.assertTrue(hashes and all(re.fullmatch('--hash=sha256:[a-f0-9]{64}', h) for h in hashes))
                pins[dist] = version
        requirements = package.ROOT / 'plugins/computer_use/requirements.txt'
        for line in requirements.read_text(encoding='utf-8').splitlines():
            if line and not line.startswith('#'):
                dist, version = line.partition(';')[0].split('==')
                self.assertEqual(pins[dist.lower()], version)
        self.assertFalse(set('pymsgbox mouseinfo pyrect pygetwindow pyscreeze pytweening'.split()) - pins.keys())

    def test_source_build_rejects_native_host_wheels(self):
        def fake_install(command, **kwargs):
            self.assertIn('--require-hashes', command)
            self.assertIn('--no-deps', command)
            if '--no-binary=:all:' in command:
                self.assertIn('--no-build-isolation', command)
                site = Path(command[command.index('--target') + 1])
                wheel = site / 'example-1.dist-info/WHEEL'
                wheel.parent.mkdir(parents=True)
                wheel.write_text('Root-Is-Purelib: false\nTag: cp313-cp313-linux_x86_64\n', encoding='ascii')

        with tempfile.TemporaryDirectory() as tmp, patch.object(package.subprocess, 'run', fake_install):
            with self.assertRaisesRegex(ValueError, 'pure Python'):
                package.install_gui_sources(Path(tmp))
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_preview_includes_only_release_inputs_and_current_web(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(package, 'ROOT', Path(tmp).resolve()):
            root = package.ROOT
            app = root / 'out'
            dist = Path('adapters/web/frontend/dist')
            sdk = 'remote_worker_sdk/clonoth_remote_worker/__init__.py'
            tracked = ['main.py', 'engine/__main__.py', 'config/runtime.yaml', 'plugins/ide/web/index.html', sdk]
            tracked.append('tools/switch_node.py.disabled')
            preview = ['supervisor/desktop.py', 'supervisor/notifications.py', 'toolbox/shells.py',
                       'supervisor/worker_directory.py', 'supervisor/worker_api.py', *package.SDK_FILES[1:]]
            preview += ['plugins/computer_use/' + p for p in package.CU_FILES]
            excluded = ['plugins/computer_use/.env', 'plugins/computer_use/data/settings.yaml',
                        'plugins/computer_use/worker/local.py', 'remote_worker_sdk/.env',
                        'remote_worker_sdk/examples/computer_use.py']
            for p in tracked + preview + excluded:
                (root / p).parent.mkdir(parents=True, exist_ok=True)
                (root / p).touch()
            (root / dist / 'assets').mkdir(parents=True)
            (root / dist / 'index.html').write_text('<script src="/web/assets/index-new.js"></script>')
            for name in ['index-old.js', 'index-new.js', 'chunk.js']:
                (root / dist / 'assets' / name).touch()

            def git(*args):
                subprocess.run(['git', *args], cwd=root, check=True, capture_output=True)

            git('init', '-q')
            git('add', '--', *tracked)
            git('-c', 'user.name=Test', '-c', 'user.email=test@example.org', '-c', 'commit.gpgsign=false', 'commit', '-qm', 'fixture')
            with self.subTest('clean preview'):
                package.copy_app(app)
                template = app / 'config/runtime.example.yaml'
                runtime = app / 'config/runtime.yaml'
                self.assertFalse(runtime.exists())
                self.assertTrue(template.is_file())
                self.assertTrue(all((app / p).is_file() for p in tracked + preview if p != 'config/runtime.yaml'))
                runtime.write_text('engine:\n  max_steps: 123\n')
                package.copy_app(app)
                self.assertEqual(runtime.read_text(), 'engine:\n  max_steps: 123\n')
                self.assertFalse(any((app / p).exists() for p in excluded))
                self.assertEqual({p.name for p in (app / dist / 'assets').iterdir()}, {'index-new.js', 'chunk.js'})
                (root / dist / '.env').touch()
                with self.assertRaisesRegex(ValueError, 'Unexpected release input'):
                    package.copy_app(app)
                (root / dist / '.env').unlink()
            config = root / 'config/runtime.yaml'
            config.write_text('private: true\n')
            for staged in (False, True):
                if staged:
                    git('add', 'config/runtime.yaml')
                with self.assertRaisesRegex(ValueError, 'clean release configuration'):
                    package.copy_app(app)
                self.assertEqual(template.read_bytes(), b'')


if __name__ == '__main__':
    unittest.main()
