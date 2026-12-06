"""Post-install dependency checks and the main-window readiness handshake."""
import json
import os
from pathlib import Path
import sys


def notify_ready():
    path, token = os.environ.get('MOSNDAP_READY_FILE'), os.environ.get('MOSNDAP_READY_TOKEN')
    if path and token:
        destination = Path(path)
        temporary = destination.with_suffix('.tmp')
        temporary.write_text(json.dumps({'token': token, 'pid': os.getpid()}), encoding='utf-8')
        temporary.replace(destination)


def main():
    from GUI.runtime.paths import ROOT, bootstrap
    bootstrap()
    import numpy
    import scipy
    import pymoo
    import pyqtgraph
    from PySide6.QtWidgets import QApplication
    from GUI.MOSdesign_GUI import MOSDesignGUI
    from GUI.BSIM_to_EKV_GUI import BSIMEKVFittingWindow
    from GUI.runtime.simulator import resolve_ngspice, smoke_test
    app = QApplication.instance() or QApplication([])
    window = MOSDesignGUI()
    smoke_test(resolve_ngspice(), ROOT / 'SLiCAP/cache')
    window.close()
    app.processEvents()
    print('MOSNDAP_HEALTH_OK', sys.executable, flush=True)


if __name__ == '__main__':
    main()
