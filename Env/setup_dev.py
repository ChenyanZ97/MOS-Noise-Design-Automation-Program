"""Install the pinned source-development dependencies and check ngspice."""
import argparse
import configparser
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import venv

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
from GUI.runtime.paths import workspace_root
from GUI.runtime.project_config import prepare_project_config
from GUI.runtime.settings import saved_ngspice, save_ngspice, validate_workspace
from GUI.runtime.simulator import CLI_OVERRIDE, discover_ngspice, resolve_ngspice, smoke_test

PYTHON_VERSION = (3, 14)
PROBE = (
    'import importlib.metadata as m,json,sys; '
    'names=json.loads(sys.argv[1]); versions={}; '
    '\nfor name in names:\n'
    ' try: versions[name]=m.version(name)\n'
    ' except m.PackageNotFoundError: versions[name]=None\n'
    'print(json.dumps(dict(version=list(sys.version_info[:3]),'
    'executable=sys.executable,prefix=sys.prefix,base_prefix=sys.base_prefix,packages=versions)))'
)


def child_environment():
    environment = os.environ.copy()
    for key in ('PYTHONHOME', 'PYTHONPATH', 'VIRTUAL_ENV'):
        environment.pop(key, None)
    environment['PYTHONNOUSERSITE'] = '1'
    return environment


def run(command, *, capture=False):
    return subprocess.run([str(value) for value in command], cwd=SOURCE,
                          env=child_environment(), check=True, text=True,
                          capture_output=capture)


def pinned_requirements():
    pins = {}
    for line in (SOURCE / 'requirements.txt').read_text(encoding='utf-8').splitlines():
        line = line.partition('#')[0].strip()
        if not line:
            continue
        match = re.fullmatch(r'([A-Za-z0-9_.-]+)==([A-Za-z0-9_.+-]+)', line)
        if not match:
            raise ValueError(f'Development dependencies must be exact version pins: {line}')
        pins[match[1]] = match[2]
    return pins


def environment_python(folder):
    return folder / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')


def inspect_python(python, pins=()):
    return json.loads(run([python, '-s', '-c', PROBE, json.dumps(list(pins))], capture=True).stdout)


def require_python(info):
    if tuple(info['version'][:2]) != PYTHON_VERSION:
        raise RuntimeError('Use Python 3.14; Python 3.14.3 is the validated version. '
                           'Select its executable with -Python (Windows) or '
                           'MOSNDAP_DEV_PYTHON (Linux).')


def prepare_environment(folder):
    python = environment_python(folder)
    if folder.exists():
        if not (folder / 'pyvenv.cfg').is_file() or not python.is_file():
            raise RuntimeError('The target exists but is not a virtual environment. '
                               'Choose a new empty path; nothing has been deleted.')
        require_python(inspect_python(python))
    else:
        require_python({'version': list(sys.version_info[:3])})
        folder.parent.mkdir(parents=True, exist_ok=True)
        venv.EnvBuilder(with_pip=True).create(folder)
    return python


def install_dependencies(python, wheelhouse=None):
    command = [python, '-s', '-m', 'pip', 'install', '--disable-pip-version-check',
               '-r', SOURCE / 'requirements.txt', '-c', Path(__file__).with_name('constraints.txt')]
    if wheelhouse:
        if not wheelhouse.is_dir():
            raise FileNotFoundError(f'Wheelhouse not found: {wheelhouse}')
        command.extend(['--no-index', '--find-links', wheelhouse, '--only-binary=:all:'])
    run(command)


def check_dependencies(python):
    if not python.is_file():
        raise FileNotFoundError('Development Python was not found. Run setup without --check-only first.')
    pins = pinned_requirements()
    info = inspect_python(python, pins)
    require_python(info)
    mismatches = [f'{name}: expected {expected}, found {info["packages"].get(name)}'
                  for name, expected in pins.items() if info['packages'].get(name) != expected]
    if mismatches:
        raise RuntimeError('Dependency versions do not match:\n' + '\n'.join(mismatches))
    run([python, '-s', '-m', 'pip', 'check'])
    run([python, '-s', '-c', 'import numpy, scipy; from PySide6 import QtWidgets; import pyqtgraph'])
    return info


def check_simulator(configured=None, *, root, folder):
    executable = resolve_ngspice(root=root, explicit=configured) or discover_ngspice(root, folder)
    if not executable:
        raise FileNotFoundError('Install ngspice 45.2 separately and pass --ngspice '
                                '(Windows: -Ngspice), or make it available on PATH. '
                                'Windows needs ngspice_con.exe, not ngspice.exe.')
    result = smoke_test(executable, environment=child_environment())
    if not re.search(r'\bngspice-45\.2\b', result['version']):
        raise RuntimeError('ngspice works, but this development configuration requires validated version 45.2.')
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--venv', type=Path, default=SOURCE / '.venv')
    parser.add_argument('--ngspice', help='Console executable path or command name.')
    parser.add_argument('--wheelhouse', type=Path, help='Optional native wheels for an offline pip install.')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check-only', action='store_true',
                      help='Do not create a venv, install packages or save setup configuration.')
    mode.add_argument('--run', action='store_true', help='Check the existing environment and open the source GUI.')
    args = parser.parse_args(argv)
    folder = args.venv.expanduser().resolve()
    root = workspace_root()
    validate_workspace(root)
    python = environment_python(folder)
    if not args.check_only and not args.run:
        python = prepare_environment(folder)
        install_dependencies(python, args.wheelhouse.expanduser().resolve() if args.wheelhouse else None)
    info = check_dependencies(python)
    simulator = check_simulator(args.ngspice, root=root, folder=folder)
    report = dict(python=info['executable'], version=info['version'], packages=info['packages'],
                  ngspice=simulator['executable'], ngspice_batch_op=True)
    if not args.check_only and not (args.run and args.ngspice is not None):
        if saved_ngspice(root) is None:
            save_ngspice(root, simulator['executable'])
        elif not args.run and args.ngspice is not None:
            if resolve_ngspice(root=root) != simulator['executable']:
                raise ValueError(f'{root / "settings.ini"} already selects ngspice. '
                                 'Edit that setting to change it, or use --run --ngspice once.')
        if not args.run:
            prepare_project_config(root)
    print('MOS-NDAP development environment ready:\n' + json.dumps(report, indent=2), flush=True)
    if args.run:
        environment = child_environment()
        if args.ngspice is not None:
            environment[CLI_OVERRIDE] = simulator['executable']
        result = subprocess.run([str(python), '-s', str(SOURCE / 'GUI.py')],
                                cwd=SOURCE, env=environment)
        return result.returncode
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, configparser.Error, subprocess.SubprocessError) as exc:
        print(f'Development setup failed: {exc}', file=sys.stderr)
        raise SystemExit(1) from exc
