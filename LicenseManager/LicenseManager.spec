import importlib.util
import os
import sys
from pathlib import Path

is_win = (sys.platform == 'win32')
is_linux = sys.platform.startswith('linux')
if not (is_win or is_linux):
    raise SystemExit(f'Unsupported build platform for LicenseManager: {sys.platform}')
folder = Path(SPECPATH)
root = folder.parent
sys.path.insert(0, str(root))
from die_shift_studio import __version__

icon_arg = None
if is_win:
    from die_shift_studio.app_icon import write_ico
    icon = Path(workpath) / 'LicenseManager.ico'
    icon.parent.mkdir(parents=True, exist_ok=True)
    write_ico(icon)
    icon_arg = str(icon)

other_qt = 'PyQt5' if importlib.util.find_spec('PyQt6') else 'PyQt6'
a = Analysis(
    [str(folder / 'main.py')],
    pathex=[str(root)],
    binaries=[],
    datas=[],
    hiddenimports=[],
    excludes=[other_qt, 'PySide2', 'PySide6', 'numpy', 'scipy', 'matplotlib', 'gdstk', 'shapely', 'cupy', 'klayout'],
)
exe_name=f'LicenseManager_{__version__}'
exe = EXE(
    PYZ(a.pure), a.scripts, a.binaries, a.datas, [],
    name=exe_name,
    icon=icon_arg,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=(not is_win),
)
artifact_name = f'{exe_name}.exe' if is_win else exe_name
artifact_path = Path(DISTPATH) / artifact_name
if not is_win and artifact_path.is_file():
    os.chmod(artifact_path, 0o755)
