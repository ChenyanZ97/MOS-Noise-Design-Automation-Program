"""Public runtime entry for source and installed application launches."""
import argparse
import os
from pathlib import Path
import runpy
import sys


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', type=Path)
    parser.add_argument('--ngspice', type=Path)
    parser.add_argument('--module', default='GUI.MOSdesign_GUI')
    args, remaining = parser.parse_known_args(argv)
    app = Path(__file__).resolve().parents[2]
    for name in ('PYTHONHOME', 'VIRTUAL_ENV', 'QT_PLUGIN_PATH', 'QT_QPA_PLATFORM_PLUGIN_PATH'):
        os.environ.pop(name, None)
    sys.path.insert(0, str(app))
    sys.dont_write_bytecode = True
    os.environ['PYTHONPATH'] = str(app)
    os.environ['PYTHONNOUSERSITE'] = '1'
    if args.workspace:
        os.environ['MOSNDAP_WORKSPACE'] = str(args.workspace.expanduser().resolve())
    if args.ngspice:
        from GUI.runtime.simulator import CLI_OVERRIDE
        os.environ[CLI_OVERRIDE] = str(args.ngspice.expanduser().resolve())
    from GUI.runtime.paths import bootstrap
    bootstrap()
    sys.argv = [args.module, *remaining]
    runpy.run_module(args.module, run_name='__main__')


if __name__ == '__main__':
    main()
