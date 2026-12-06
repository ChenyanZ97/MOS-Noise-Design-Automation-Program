"""Bounded, platform-native ngspice discovery and an executable smoke test."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from GUI.runtime.settings import saved_ngspice, save_ngspice

CLI_OVERRIDE = 'MOSNDAP_NGSPICE_OVERRIDE'


def _console_executable(candidate, root, *, search_path=True):
    token = str(candidate).strip().strip('"')
    if not token:
        return None
    path = Path(token).expanduser()
    if not path.is_absolute():
        bare_command = path.parent == Path('.') and '/' not in token and '\\' not in token
        found = shutil.which(token) if search_path and bare_command else None
        path = Path(found) if found else root / path
    if os.name == 'nt' and path.name.lower() == 'ngspice.exe':
        path = path.with_name('ngspice_con.exe')
    return str(path.resolve()) if path.is_file() else None


def _require_executable(candidate, root, source, *, search_path=True):
    executable = _console_executable(candidate, root, search_path=search_path)
    if not executable:
        raise FileNotFoundError(f'{source} must name an ngspice console executable: {candidate!s}')
    return executable


def resolve_ngspice(_legacy_command='', *, root=None, explicit=None):
    """Resolve the current selection, not the home INI or an old ambient value."""
    # The converter still passes SLiCAP's command positionally. It is not a
    # workspace selection and may have come from the user's SLiCAP home INI.
    if root is None:
        from GUI.runtime.paths import ROOT
        root = ROOT
    if explicit is None:
        explicit = os.environ.get(CLI_OVERRIDE)
    if explicit is not None:
        return _require_executable(explicit, Path.cwd(), '--ngspice')
    saved = saved_ngspice(root)
    if saved is not None:
        return _require_executable(saved, root, f'{root / "settings.ini"} [simulator] ngspice',
                                   search_path=False)
    return None


def discover_ngspice(root, venv=None):
    """First-time candidates only. A stale legacy entry does not block setup."""
    old_report = (venv or root / '.venv') / 'mosndap-dev.json'
    try:
        report = json.loads(old_report.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        report = {}
    old_selection = report.get('ngspice') if isinstance(report, dict) else None
    candidates = (old_selection, os.environ.get('MOSNDAP_NGSPICE'), 'ngspice_con', 'ngspice')
    for candidate in candidates:
        if isinstance(candidate, str) and (executable := _console_executable(candidate, root)):
            return executable
    return None


def initialize_ngspice(root, scratch):
    executable = resolve_ngspice(root=root)
    if executable is None and (executable := discover_ngspice(root)):
        smoke_test(executable, scratch)
        try:
            save_ngspice(root, executable)
        except FileExistsError:
            # Another first launch created settings while the OP was running.
            return resolve_ngspice(root=root)
    return executable


def smoke_test(executable, directory=None, *, environment=None):
    """A real batch OP proves more than successful --version output."""
    with tempfile.TemporaryDirectory(prefix='ngspice-smoke-', dir=directory) as folder:
        path = Path(folder)
        (path / 'probe.cir').write_text(
            'MOS-NDAP simulator smoke test\nV1 in 0 1\nR1 in 0 1000\n'
            '.control\nop\nprint v(in)\nquit\n.endc\n.end\n', encoding='ascii')
        result = subprocess.run([executable, '-b', 'probe.cir'], cwd=path,
                                capture_output=True, text=True, timeout=20,
                                env=environment,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if result.returncode or '1.000000e+00' not in result.stdout.lower():
            raise RuntimeError(f'ngspice batch OP failed: {result.stdout}\n{result.stderr}')
        version = subprocess.run([executable, '--version'], capture_output=True,
                                 text=True, timeout=10,
                                 env=environment,
                                 creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return {'executable': str(executable), 'version': version.stdout.strip(), 'batch_op': True}
