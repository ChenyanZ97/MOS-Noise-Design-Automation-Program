"""Workspace settings, separate from SLiCAP and individual design cases."""
import configparser
import io
import os
from pathlib import Path
import tempfile


def validate_workspace(root):
    """Return the project INI path, rejecting collisions with SLiCAP's home INI."""
    root = root.resolve()
    home = Path.home().resolve()
    internal = root / 'SLiCAP/SLiCAP.ini'
    home_config = home / 'SLiCAP/SLiCAP.ini'
    if root == home or internal.resolve() == home_config.resolve():
        raise ValueError(f'Workspace {root} collides with the SLiCAP home configuration '
                         f'({home_config}). Choose a different workspace.')
    return internal


def read_ini(path, *, strict=True):
    config = configparser.ConfigParser(interpolation=None, strict=strict)
    with path.open(encoding='utf-8-sig') as stream:
        config.read_file(stream)
    return config


def ini_bytes(config):
    stream = io.StringIO()
    config.write(stream)
    return stream.getvalue().encode('utf-8')


def atomic_write(path, data, *, replace=True):
    """Publish a complete file; first-time writes must not replace a peer's file."""
    fd, filename = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=path.parent)
    temporary = Path(filename)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            temporary.replace(path)
        elif os.name == 'nt':
            temporary.rename(path)  # On Windows rename refuses an existing destination.
        else:
            os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_settings(root):
    path = root / 'settings.ini'
    try:
        return read_ini(path), True
    except FileNotFoundError:
        return configparser.ConfigParser(interpolation=None), False


def picker_directory(root, key):
    """Read an initial dialog directory without changing workspace or case paths."""
    defaults = {'schematic_dir': 'Input_Data/sch', 'case_ini_dir': 'Input_Data/ini'}
    config, _ = _read_settings(root)
    value = config.get('paths', key, fallback='').strip()
    return (root / Path(value or defaults[key]).expanduser()).resolve()


def saved_ngspice(root):
    config, _ = _read_settings(root)
    return config.get('simulator', 'ngspice', fallback=None)


def save_ngspice(root, executable):
    """Record a validated console executable without replacing a saved selection."""
    validate_workspace(root)
    path = root / 'settings.ini'
    config, exists = _read_settings(root)
    value = Path(executable).as_posix()
    saved = config.get('simulator', 'ngspice', fallback=None)
    if saved is not None:
        if os.path.normcase(saved) != os.path.normcase(value):
            raise ValueError(f'{path} already selects ngspice. Edit that setting to change it.')
        return
    if not config.has_section('simulator'):
        config.add_section('simulator')
    config.set('simulator', 'ngspice', value)
    root.mkdir(parents=True, exist_ok=True)
    atomic_write(path, ini_bytes(config), replace=exists)
