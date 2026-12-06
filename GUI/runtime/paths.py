"""Application resources and owned runtime outputs, independent of launch cwd."""
import os
from pathlib import Path
import shutil
import sys

from GUI.runtime.settings import validate_workspace

APP_ROOT = Path(__file__).resolve().parents[2]


def default_workspace():
    if os.name == 'nt':
        return Path(os.environ.get('LOCALAPPDATA', Path.home() / 'AppData/Local')) / 'MOS-NDAP/workspace'
    return Path(os.environ.get('XDG_DATA_HOME', Path.home() / '.local/share')) / 'MOS-NDAP/workspace'


def workspace_root():
    configured = os.environ.get('MOSNDAP_WORKSPACE')
    if configured:
        path = Path(configured).expanduser()
        if not path.is_absolute():
            raise ValueError('MOSNDAP_WORKSPACE must be an absolute path.')
        return path.resolve()
    return default_workspace().resolve() if (APP_ROOT / 'runtime-build.json').exists() else APP_ROOT


ROOT = workspace_root()
RUNTIME = ROOT / "SLiCAP"
GUI_LOG_DIR = RUNTIME / 'logs/gui'
TEST_LOG_DIR = RUNTIME / 'logs/tests'
INPUT_DIR = ROOT / 'Input_Data'
INI_DIR = INPUT_DIR / 'ini'
SCHEMATIC_DIR = INPUT_DIR / 'sch'
CONFIG = ROOT / "BSIM_to_EKV" / "config" / "EKV_BSIM.ini"
_started = False


def seed_workspace():
    """Copy missing examples/settings once; never replace a user's files."""
    validate_workspace(ROOT)
    ROOT.mkdir(parents=True, exist_ok=True)
    if ROOT == APP_ROOT:
        return
    marker = ROOT / '.mosndap-workspace.json'
    if marker.exists():
        return
    source = APP_ROOT / 'defaults'
    if not source.is_dir():
        source = APP_ROOT
    for relative in ('Input_Data', 'lib', 'BSIM_to_EKV/config'):
        folder = source / relative
        if not folder.is_dir():
            continue
        for path in sorted(folder.rglob('*')):
            if not path.is_file() or path.is_symlink() or any(
                    part in ('ui_state', '__pycache__') or part.endswith('.cache')
                    for part in path.relative_to(folder).parts):
                continue
            target = ROOT / path.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                # Exclusive creation also protects a concurrently starting worker.
                try:
                    with target.open('xb') as stream, path.open('rb') as original:
                        shutil.copyfileobj(original, stream)
                except FileExistsError:
                    pass
    marker.write_text('{"schema": 1}\n', encoding='ascii')


def bootstrap():
    global _started
    if _started:
        return ROOT
    seed_workspace()
    INI_DIR.mkdir(parents=True, exist_ok=True)
    SCHEMATIC_DIR.mkdir(parents=True, exist_ok=True)
    RUNTIME.mkdir(exist_ok=True)
    GUI_LOG_DIR.mkdir(parents=True, exist_ok=True)
    TEST_LOG_DIR.mkdir(parents=True, exist_ok=True)
    cache = RUNTIME / "cache"
    cache.mkdir(exist_ok=True)
    sys.pycache_prefix = str(cache / "python")
    sys.dont_write_bytecode = False
    os.environ["PYTHONPYCACHEPREFIX"] = sys.pycache_prefix
    os.environ['MOSNDAP_WORKSPACE'] = str(ROOT)
    os.environ['PYTHONNOUSERSITE'] = '1'
    os.environ["PYTHONPATH"] = str(APP_ROOT)
    os.environ['MPLCONFIGDIR'] = str(cache / 'matplotlib')
    os.environ['TMPDIR'] = os.environ['TEMP'] = os.environ['TMP'] = str(cache)
    from GUI.runtime.project_config import (WORKSPACE_PATHS, import_slicap,
                                            install_project_routing, prepare_project_config)
    from GUI.runtime.schematic import install_log_routing, install_workspace_routing, run_cli
    from GUI.runtime.simulator import initialize_ngspice
    internal = prepare_project_config(ROOT)
    executable = initialize_ngspice(ROOT, cache)
    sl = import_slicap(ROOT, internal, cache)
    install_project_routing(sl.ini, ROOT, internal)
    attributes = {"cir": "cir_path", "csv": "csv_path", "txt": "txt_path", "img": "img_path",
        "results": "results_path", "html": "html_path", "tex": "tex_path", "sphinx": "sphinx_path",
        "lib": "user_lib_path", "sch": "schematic_path", "posters": "poster_path",
        "project": "project_path"}
    attributes.update({key: key for key in WORKSPACE_PATHS if key.endswith("_snippets")})
    for key, attribute in attributes.items():
        value = ROOT / WORKSPACE_PATHS[key]
        setattr(sl.ini, attribute, value.as_posix().rstrip("/") + "/")
    # SLiCAP 6.4.7 exposes a per-document render-cache resolver. Redirect
    # only generated labels, leaving editable style/symbol sidecars intact.
    from SLiCAP.schematic import project as schematic_project
    schematic_project.cache_path_for = schematic_cache_path
    install_workspace_routing(schematic_project, ROOT, internal)
    import SLiCAP.schematic as schematic
    schematic._run_cli = run_cli
    install_log_routing(GUI_LOG_DIR)
    sl.ini.ngspice = executable or ''
    _started = True
    return ROOT


def worker_arguments(module, *arguments):
    return ["-m", "GUI.runtime.worker", module, *map(str, arguments)]


def schematic_cache_path(path):
    import hashlib
    key = os.path.normcase(str(Path(path).resolve())).encode('utf-8')
    return RUNTIME / 'cache/schematics' / hashlib.sha256(key).hexdigest()[:24]
