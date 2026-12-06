"""Workspace-only adapter for the pinned SLiCAP project configuration."""
import os
from pathlib import Path
import tempfile
import warnings

from GUI.runtime.settings import atomic_write, ini_bytes, read_ini, validate_workspace

TEMPLATE = Path(__file__).with_name('SLiCAP.defaults.ini')
WORKSPACE_PATHS = {'project': '.', 'lib': 'lib/', 'sch': 'Input_Data/sch/'}
WORKSPACE_PATHS.update({name: f'SLiCAP/{name}/' for name in
                        ('cir', 'csv', 'txt', 'img', 'results', 'html', 'tex', 'sphinx', 'posters')})
WORKSPACE_PATHS.update({f'{kind}_snippets': f"SLiCAP/{'tex' if kind == 'tex' else 'sphinx'}/SLiCAPdata/"
                        for kind in ('tex', 'rst', 'html', 'myst', 'md')})


def prepare_project_config(root):
    """Move a verified byte-for-byte copy, leaving conflicting files intact."""
    root = root.resolve()
    internal = validate_workspace(root)
    legacy = root / 'SLiCAP.ini'
    try:
        original = legacy.read_bytes()
    except FileNotFoundError:
        original = None
    internal.parent.mkdir(parents=True, exist_ok=True)
    if not internal.exists():
        try:
            atomic_write(internal, TEMPLATE.read_bytes() if original is None else original,
                         replace=False)
        except FileExistsError:
            pass
    if original is not None:
        if internal.read_bytes() != original:
            warnings.warn(f'Kept {legacy}: it differs from {internal}. '
                          'The workbench uses the internal copy.', stacklevel=2)
        else:
            try:
                # Check the source again in case an older process edited it.
                if legacy.read_bytes() != original:
                    warnings.warn(f'Kept {legacy}: it changed during migration.', stacklevel=2)
                else:
                    legacy.unlink()
            except FileNotFoundError:
                pass  # Another startup finished migrating the same file.
    return internal


def _read_workspace_config(path):
    config = read_ini(path, strict=False)
    defaults = read_ini(TEMPLATE)
    for section in defaults.sections():
        if not config.has_section(section):
            config.add_section(section)
        for key, value in defaults.items(section):
            if not config.has_option(section, key):
                config.set(section, key, value)
    return config


def import_slicap(root, internal, cache):
    # SLiCAP 6.4.7 rewrites its cwd INI on import. Give it a disposable
    # snapshot so initial globals use the workspace options without losing
    # comments, unknown sections or duplicate legacy keys in the real file.
    validate_workspace(root)
    config = _read_workspace_config(internal)
    config['projectpaths'].update(WORKSPACE_PATHS)
    with tempfile.TemporaryDirectory(prefix='slicap-import-', dir=cache) as folder:
        # Upstream still uses ConfigParser's interpolation at initial import.
        (Path(folder) / 'SLiCAP.ini').write_bytes(ini_bytes(config).replace(b'%', b'%%'))
        try:
            os.chdir(folder)
            import SLiCAP as sl
        finally:
            os.chdir(root)
    return sl


def install_project_routing(ini, root, internal):
    """Redirect core project I/O only at the application workspace root."""
    original_read = ini._read_project_config
    original_write = ini._write_project_config

    def read_project():
        if Path.cwd().resolve() == root:
            return _read_workspace_config(internal)
        return original_read()

    def write_project(config):
        if Path.cwd().resolve() == root:
            validate_workspace(root)
            atomic_write(internal, ini_bytes(config))
        else:
            original_write(config)

    ini._read_project_config = read_project
    ini._write_project_config = write_project
