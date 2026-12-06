"""Launch the integrated noise-design workbench from any working directory."""
import sys
sys.dont_write_bytecode = True
from GUI.runtime.paths import bootstrap

bootstrap()

if __name__ == "__main__":
    from GUI.MOSdesign_GUI import main
    main()
