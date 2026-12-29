"""Build the independent client beside Die_Shift_Analyze on Windows or Linux (offline)."""
import importlib.util
import os
import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_dynamic_libs

is_win = (sys.platform == 'win32')
is_linux = sys.platform.startswith('linux')
if not (is_win or is_linux):
    raise SystemExit(f'Unsupported build platform: {sys.platform}. Supported: Windows and Linux.')

root = Path(SPECPATH).parent
sys.path.insert(0, str(root))
from die_shift_studio import __version__

icon_arg = None
if is_win:
    from die_shift_studio.app_icon import write_ico
    icon = Path(workpath) / 'RealDataAnalyse.ico'
    icon.parent.mkdir(parents=True, exist_ok=True)
    write_ico(icon, green=True)
    icon_arg = str(icon)

qt = 'PyQt6' if importlib.util.find_spec('PyQt6') else 'PyQt5'
binaries = collect_dynamic_libs('gdstk')
a = Analysis(
    [str(root / 'RealDataAnalyse' / 'main.py')],
    pathex=[str(root)],
    binaries=binaries,
    datas=[],
    hiddenimports=[
        'openpyxl',
        'shapely.lib',
        'die_shift_studio.startup_config',
        'RealDataAnalyse.headless',
        'RealDataAnalyse.layer_def_common',
        'RealDataAnalyse.progress_model',
        'RealDataAnalyse.live_map',
        'RealDataAnalyse.map_snapshot',
        'RealDataAnalyse.mark_info',
        'RealDataAnalyse.panel_reports',
        'RealDataAnalyse.pose_bin',
        'RealDataAnalyse.theory_coords',
        'RealDataAnalyse.supplement',
        'RealDataAnalyse.ws_policy',
        'RealDataAnalyse.layer_runner',
        'RealDataAnalyse.rigid_backend',
        'RealDataAnalyse.rigid_settings',
        'RealDataAnalyse.boundary_optimizer',
        'RealDataAnalyse.result_geometry',
        'RealDataAnalyse.sealed_oas',
        'RealDataAnalyse.backend_template',
        'RealDataAnalyse.quadrants',
    ],
    excludes=[
        'PyQt5' if qt == 'PyQt6' else 'PyQt6', 'PySide6', 'PySide2',
        'cupy', 'cupyx', 'cupy_backends', 'nvidia', 'torch', 'tensorflow',
        'matplotlib', 'scipy', 'pandas', 'klayout', 'IPython', 'pytest', 'LicenseManager',
    ],
)
exe_name = f'RealDataAnalyse_{__version__}'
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
print(f"EXE ({artifact_name}) size: {artifact_path.stat().st_size / 2**20:.1f} MiB")
