"""Run native SLiCAP tools after applying the same workspace/output paths."""
import runpy
import sys

from GUI.runtime.paths import bootstrap


if __name__ == '__main__':
    bootstrap()
    module = sys.argv[1]
    sys.argv = [module, *sys.argv[2:]]
    runpy.run_module(module, run_name='__main__')
