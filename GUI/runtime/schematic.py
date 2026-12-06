"""Workspace adapter for the subprocess boundary in pinned SLiCAP 6.4.7."""
import os
from pathlib import Path
import subprocess
import sys

from GUI.runtime.paths import worker_arguments
from GUI.runtime.project_config import WORKSPACE_PATHS
from GUI.runtime.settings import read_ini


def install_workspace_routing(project, root, internal):
    """Make native discovery/export recognize the relocated workspace INI."""
    project_paths = project._project_paths
    has_project_ini = project._has_project_ini
    internal_dir = internal.parent.resolve()

    def paths_for(folder):
        if Path(folder).resolve() != root:
            return project_paths(folder)
        config = read_ini(internal, strict=False)
        extra = dict(config['projectpaths']) if config.has_section('projectpaths') else {}
        return {**extra, **WORKSPACE_PATHS}

    def has_ini(folder):
        folder_path = Path(folder).resolve()
        if folder_path == root:
            return internal.is_file()
        if folder_path == internal_dir:
            # The INI is stored here but belongs to the workspace above it.
            return False
        return has_project_ini(folder)

    project.set_app_root(root)
    project._project_paths = paths_for
    project._has_project_ini = has_ini


def install_log_routing(directory):
    """Route the native editor's terminal tee, not simulator logs."""
    from SLiCAP.schematic import logfile
    original = getattr(logfile.set_log_path, '_mosndap_original', logfile.set_log_path)

    def set_log_path(path):
        return original(Path(directory) / Path(path).name if path is not None else None)

    set_log_path._mosndap_original = original
    logfile.set_log_path = set_log_path


def run_cli(command, sch_path, extra=()):
    # makeCircuit/export_images start their own interpreter. It must receive
    # the cache resolver too; changing only the calling process is not enough.
    result = subprocess.run(
        [sys.executable, *worker_arguments('SLiCAP.schematic.cli', command, sch_path, *extra)],
        capture_output=True, text=True, timeout=120,
        env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen'},
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.stdout:
        print(result.stdout, end='')
    if result.returncode:
        raise RuntimeError(f'Schematic export failed:\n{result.stderr or result.stdout}')
