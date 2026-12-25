"""Launch a source installation without crossing the CMD code page."""
from pathlib import Path
import subprocess
import sys


def main():
    python=Path(sys.executable)
    windowless=python.with_name('pythonw.exe') if sys.platform=='win32' else python
    entry=Path(sys.argv[1]).resolve()
    kwargs={'creationflags':subprocess.CREATE_NO_WINDOW} if sys.platform=='win32' else {}
    subprocess.Popen([str(windowless if windowless.is_file() else python),str(entry),*sys.argv[2:]],**kwargs)


if __name__=='__main__':
    main()
