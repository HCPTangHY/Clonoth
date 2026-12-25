"""Assemble a Windows x64 release from a clean checkout and built UI/Tauri app."""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PYTHON = '3.13.17'
EMBED_SHA256 = '9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38'
SDK_FILES = tuple('remote_worker_sdk/clonoth_remote_worker/' + name for name in
                  ('__init__.py', '_credentials.py', '_transport.py', '_relay.py'))
FILES = ('LICENSE', 'main.py', 'clonoth_runtime.py', 'config.example.yaml', 'policy.example.yaml',
         'config', 'clonoth_sdk', 'engine', 'providers', 'supervisor', 'toolbox',
         'plugins/__init__.py', 'plugins/ide', 'plugins/plugin_manager', 'plugins/message_retry',
         'plugins/computer_use', *SDK_FILES,
         'plugins/reroll_button', 'tools/__init__.py', 'tools/clonoth_debug.py', 'tools/read_image.py',
         'tools/clear_context.py', 'tools/discord_manage.py', 'tools/switch_node.py.disabled')


# Before the first commit, allow only named release files from this plugin.
CU_FILES = (
    'README.md', '__init__.py', 'manager.py', 'api.py', 'requirements.txt',
    'worker/__init__.py', 'worker/__main__.py', 'worker/consent.py', 'worker/windows_ui.py', 'worker/tools.py',
    'web/header.js', 'web/composer.js', 'web/settings.html', 'web/settings.js', 'web/settings.css',
)


def install_gui_sources(site: Path) -> None:
    """Build the pure-Python PyAutoGUI dependency chain from verified sdists."""
    pip = ['-m', 'pip', '--isolated', 'install', '--disable-pip-version-check', '--no-cache-dir',
           '--index-url=https://pypi.org/simple', '--require-hashes', '--no-deps', '--no-compile']
    with tempfile.TemporaryDirectory(prefix='cu-build-') as tmp:
        builder = Path(tmp) / 'builder'
        stage = Path(tmp) / 'site'
        subprocess.run([sys.executable, '-B', *pip, '--only-binary=:all:', '--target', str(builder),
                        '-r', str(HERE / 'windows-gui-build.lock')], check=True)
        # Disable PEP 517 dependency fetching. Use only the private, pinned backend.
        subprocess.run([sys.executable, '-B', '-S', *pip, '--no-build-isolation', '--no-binary=:all:',
                        '--target', str(stage), '-r', str(HERE / 'windows-gui-sources.lock')],
                       env={**os.environ, 'PYTHONPATH': str(builder), 'PYTHONDONTWRITEBYTECODE': '1'},
                       check=True)
        for info in stage.glob('*.dist-info'):
            headers = (info / 'WHEEL').read_text(encoding='utf-8').splitlines()
            if 'Root-Is-Purelib: true' not in headers or 'Tag: py3-none-any' not in headers:
                raise ValueError(f'Expected a pure Python wheel: {info.name}')
        for path in stage.iterdir():
            target = site / path.name
            if target.exists():
                raise ValueError(f'Duplicate Windows dependency: {path.name}')
            shutil.move(path, target)


def install_python(runtime: Path, archive: Path) -> None:
    if not archive.exists():
        url = f'https://www.python.org/ftp/python/{PYTHON}/python-{PYTHON}-embed-amd64.zip'
        with urllib.request.urlopen(url, timeout=90) as source, archive.open('xb') as out:
            shutil.copyfileobj(source, out)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != EMBED_SHA256:
        raise ValueError('Embedded Python archive checksum mismatch')
    with zipfile.ZipFile(archive) as embedded:
        embedded.extractall(runtime)
    (runtime / 'python313._pth').write_text(
        'python313.zip\n.\nLib\\site-packages\n..\\app\nimport site\n', encoding='ascii')
    install_dependencies(runtime / 'Lib/site-packages', HERE / 'windows.lock')
    if sys.platform == 'win32':
        # Test importability using the embedded interpreter, which has no Tk or pip.
        subprocess.run([str(runtime / 'python.exe'), '-B', '-X', 'utf8', '-c',
                        'import pyautogui, mss, pyperclip, PIL.Image, websockets; '
                        'from cryptography.hazmat.primitives.asymmetric import mldsa, mlkem; '
                        'mldsa.MLDSA65PrivateKey.generate(); mlkem.MLKEM768PrivateKey.generate(); '
                        'import win32api, win32con, win32event, win32gui; '
                        'from plugins.computer_use.worker.__main__ import create_worker; '
                        'from plugins.computer_use.worker.consent import DeviceConsent; '
                        'assert callable(mss.mss)'], check=True)


def install_dependencies(site: Path, wheel_lock: Path) -> None:
    # Use the target Windows graph even when building on Linux.
    subprocess.run([sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check',
                    '--platform=win_amd64', '--implementation=cp', '--python-version=3.13',
                    '--abi=cp313', '--only-binary=:all:', '--no-compile', '--no-deps',
                    '--require-hashes', '-r', str(wheel_lock), '--target', str(site)], check=True)
    install_gui_sources(site)
    # Generated console scripts refer to the build machine's Python and are not used.
    for directory in ('bin', 'Scripts'):
        scripts = site / directory
        if scripts.is_dir():
            shutil.rmtree(scripts)
    # The removed mss launcher embeds the builder's Python path. Its hash would
    # otherwise vary across build hosts and claim a file we don't distribute.
    for record in site.glob('mss-*.dist-info/RECORD'):
        lines = record.read_bytes().splitlines(keepends=True)
        record.write_bytes(b''.join(line for line in lines if not line.startswith(b'../')))


def copy_app(app: Path) -> None:
    configs = ('config', 'config.example.yaml', 'policy.example.yaml')
    if subprocess.run(['git', 'diff', '--quiet', 'HEAD', '--', *configs], cwd=ROOT).returncode:
        raise ValueError('Cannot verify clean release configuration. Build from a clean checkout.')
    paths = subprocess.check_output(['git', 'ls-files', '-z', '--', *FILES], cwd=ROOT)
    # A preview can precede the first commit of these required modules.
    # Do not include any other untracked files from the working tree.
    entries = set(paths.decode('utf-8').split('\0'))
    entries.update(('supervisor/desktop.py', 'supervisor/notifications.py', 'toolbox/shells.py'))
    entries.update(SDK_FILES)
    for module in ('web_access', 'instance_host', 'instance_api', 'worker_directory', 'worker_api'):
        if (ROOT / f'supervisor/{module}.py').is_file():
            entries.add(f'supervisor/{module}.py')
    cu = 'plugins/computer_use/'
    entries.update(cu + name for name in CU_FILES)
    dist = Path('adapters/web/frontend/dist')
    if not (ROOT / dist / 'index.html').is_file():
        raise ValueError('Run the web build first')
    # Preview builds may leave previous Vite entry points in dist. Keep all other chunks.
    html = (ROOT / dist / 'index.html').read_text(encoding='utf-8')
    assets = set(re.findall(r'"/web/(assets/index-[^"/]+\.(?:js|css))"', html))
    for asset in assets:
        if not (ROOT / dist / asset).is_file():
            raise ValueError(f'Missing web asset: {asset}')
    for item in (ROOT / dist).rglob('*'):
        relative = item.relative_to(ROOT / dist)
        if assets and relative.match('assets/index-*') and relative.suffix in {'.js', '.css'}:
            if relative.as_posix() not in assets:
                continue
        if item.is_file() or item.is_symlink():
            entries.add(item.relative_to(ROOT).as_posix())
    for entry in sorted(entries):
        if not entry or entry.startswith('plugins/ide/vendor-src/'):
            continue
        src = ROOT / entry
        if (src.resolve() != src or not src.is_relative_to(ROOT)
                or any(p.startswith('.') or p.lower() in {'data', '__pycache__', 'secrets', 'credentials'}
                       for p in Path(entry).parts)
                or src.stem.lower() in {'credentials', 'secrets'}
                or src.name.lower().endswith(('.local.yaml', '.env', '.pem', '.key', '.secret', '.admin_token'))
                or (entry.startswith(cu) and entry[len(cu):] not in CU_FILES)):
            raise ValueError(f'Unexpected release input: {entry}')
        # Extracting a portable update must not replace the user's live settings.
        target = app / ('config/runtime.example.yaml' if entry == 'config/runtime.yaml' else entry)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target)
    for required in ('main.py', 'engine/__main__.py', 'config/runtime.example.yaml', 'plugins/ide/web/index.html',
                     *SDK_FILES):
        if not (app / required).is_file():
            raise ValueError(f'Missing application file: {required}')


def package_worker(dest: Path) -> None:
    """Export the standalone device code without server modules or runtime data."""
    paths = ['plugins/__init__.py', *SDK_FILES]
    paths.extend('plugins/computer_use/' + p for p in CU_FILES
                 if p.startswith('worker/') or p in ('__init__.py', 'requirements.txt'))
    with zipfile.ZipFile(dest, 'w', zipfile.ZIP_DEFLATED) as out:
        out.write(ROOT / 'plugins/computer_use/README.md', 'Clonoth-Computer-Use/README.md')
        for entry in paths:
            src = ROOT / entry
            if src.resolve() != src or not src.is_file():
                raise ValueError(f'Unexpected Worker input: {entry}')
            out.write(src, 'Clonoth-Computer-Use/' + entry)


def package() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--release', type=Path, default=HERE / 'target/release')
    parser.add_argument('--python-zip', type=Path)
    parser.add_argument('--out', type=Path, default=HERE / 'dist')
    parser.add_argument('--worker-only', action='store_true')
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    package_worker(args.out / 'Clonoth-Computer-Use-Worker.zip')
    if args.worker_only:
        return
    exe = args.release / 'clonoth-desktop.exe'
    if not exe.is_file():
        raise FileNotFoundError(exe)
    with tempfile.TemporaryDirectory(prefix='clonoth-win-') as tmp:
        folder = Path(tmp) / 'Clonoth'
        folder.mkdir()
        shutil.copyfile(exe, folder / 'Clonoth.exe')
        loader = args.release / 'WebView2Loader.dll'
        if loader.is_file():
            shutil.copyfile(loader, folder / loader.name)
        elif b'webview2loader.dll' in exe.read_bytes().lower() and 'windows-gnu' in str(args.release):
            raise FileNotFoundError(loader)
        copy_app(folder / 'app')
        install_python(folder / 'runtime', args.python_zip or Path(tmp) / 'python.zip')
        shutil.copyfile(HERE / 'README.md', folder / 'README.md')
        dest = args.out / 'Clonoth-Windows-x64-Portable.zip'
        with zipfile.ZipFile(dest, 'w', zipfile.ZIP_DEFLATED, compresslevel=7) as out:
            for path in sorted(folder.rglob('*')):
                if path.is_file():
                    out.write(path, path.relative_to(tmp).as_posix())
        print(f'{dest}  {dest.stat().st_size} bytes')
        print('sha256:', hashlib.sha256(dest.read_bytes()).hexdigest())


if __name__ == '__main__':
    package()
