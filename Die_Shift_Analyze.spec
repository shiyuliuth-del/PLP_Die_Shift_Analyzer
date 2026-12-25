# Build on Windows or Linux with the active offline Python environment. No sidecar files.
import importlib.util
import json
import os
import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_dynamic_libs, collect_data_files

is_win = (sys.platform == 'win32')
is_linux = sys.platform.startswith('linux')
if not (is_win or is_linux):
    raise SystemExit(f'Unsupported build platform: {sys.platform}. Supported: Windows and Linux.')

root = Path(SPECPATH)
sys.path.insert(0, str(root))
from die_shift_studio import __version__

icon_arg = None
if is_win:
    from die_shift_studio.app_icon import write_ico
    icon = Path(workpath) / 'Die_Shift_Analyze.ico'
    icon.parent.mkdir(parents=True, exist_ok=True)
    write_ico(icon)
    icon_arg = str(icon)

data = collect_data_files('scipy.stats', includes=['_sobol_direction_numbers.npz'])
data.extend(collect_data_files('ezdxf'))
data.extend((str(root / 'die_shift_studio' / name), 'die_shift_studio') for name in ('native_ops.py', 'klayout_worker.py'))
binaries = collect_dynamic_libs('gdstk')
hidden = [
    'matplotlib.backends.backend_qtagg',
    'matplotlib.backends.backend_agg',
    'scipy.special._ufuncs',
    'shapely.lib',
    'die_shift_studio.native_ui',
    'die_shift_studio.network_ui',
    'die_shift_studio.dxf_straighten',
    'die_shift_studio.drc_cuts',
    'die_shift_studio.startup_config',
    'die_shift_studio.headless',
]
if importlib.util.find_spec('klayout'):
    binaries += collect_dynamic_libs('klayout')
    hidden += ['klayout.db', 'klayout.dbcore', 'klayout.tl', 'klayout.tlcore']
elif is_win:
    raise SystemExit('The Windows build requires klayout.db in the build environment.')
else:
    print('[INFO] klayout Python package not found in Linux build env; runtime will use installed desktop klayout if available.')

qt = 'PyQt6' if importlib.util.find_spec('PyQt6') else 'PyQt5'
exclude = [
    'PyQt5' if qt == 'PyQt6' else 'PyQt6', 'PySide6', 'PySide2', 'tkinter',
    'cupy', 'cupyx', 'cupy_backends', 'nvidia', 'torch', 'torchvision', 'torchaudio', 'tensorflow',
    'jax', 'jaxlib', 'numba', 'pandas', 'sklearn', 'IPython', 'pytest', 'notebook', 'jupyterlab', 'LicenseManager',
]
a = Analysis(
    [str(root / 'main.py')],
    pathex=[str(root)],
    binaries=binaries,
    datas=data,
    hiddenimports=hidden,
    excludes=exclude,
    hooksconfig={'matplotlib': {'backends': ['QtAgg', 'Agg']}},
)
# Report actual analysis inputs, including unexpected libraries from custom build environments.
inputs = [
    dict(name=name, bytes=Path(source).stat().st_size)
    for name, source, _ in (*a.binaries, *a.datas)
    if Path(source).is_file()
]
forbidden = (
    'cublas', 'cufft', 'cudnn', 'cutensor', 'cusolver', 'cusparse', 'curand', 'cudart', 'nvrtc', 'nvcuda',
    'libcuda', 'libcublas', 'libcudart', 'libcudnn', 'libcutensor', 'libcusolver', 'libcusparse', 'libcurand', 'libcufft', 'libnvrtc',
)
unexpected = [
    v['name'] for v in inputs
    if Path(v['name']).name.lower().startswith(forbidden)
    and (
        (is_win and v['name'].lower().endswith('.dll'))
        or (is_linux and ('.so' in Path(v['name']).name.lower()))
    )
]
report_path = Path(workpath) / 'size-report.json'
report = dict(
    input_count=len(inputs),
    input_bytes=sum(v['bytes'] for v in inputs),
    largest_inputs=sorted(inputs, key=lambda v: v['bytes'], reverse=True)[:30],
    unexpected_cuda_dlls=unexpected,
)
report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf8')
if unexpected:
    raise SystemExit(f'Unexpected CUDA SDK/driver libraries: {unexpected}. Build inputs: {report_path}')

exe_name=f'Die_Shift_Analyze_{__version__}'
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
report['exe_name'] = artifact_name
report['exe_bytes'] = artifact_path.stat().st_size
report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf8')
print(f"EXE ({artifact_name}) size: {report['exe_bytes'] / 2**20:.1f} MiB; build inventory: {report_path}")
