# Entry point for the packaged desktop app (PyInstaller builds from this file).
import multiprocessing
import sys

from nl.desktop import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
