"""Offline preflight; desktop KLayout can supply the native DRC engine."""
import importlib
import re
import sys
MODULES=('numpy','scipy','matplotlib','shapely','gdstk','die_shift_studio.qt_compat','psutil','PIL','cryptography')

def verify(require_klayout=False, *, build=False):
    """Offline preflight; KLayout is optional and checked when a job needs it."""
    failures=[]
    for name in MODULES:
        try:module=importlib.import_module(name)
        except (ImportError,OSError) as exc:failures.append(f'{name}: {exc}')
        else:
            if build and sys.platform == 'win32' and name == 'gdstk':
                version = getattr(module, '__version__', '')
                match = re.match(r'^(\d+)\.(\d+)\.(\d+)', version)
                if not match or tuple(map(int, match.groups())) < (1, 0, 2):
                    failures.append(f'gdstk {version}：Windows 中文图纸路径需要 1.0.2 或更高版本')
    if failures:
        raise RuntimeError('当前 Python 环境缺少应用依赖。不会联网或自动安装；请使用已有完整环境，或已打包的 EXE。\n'
            f'当前解释器：{sys.executable}\n'+'\n'.join(failures))
    return {"required_modules":"ready","klayout":"required" if require_klayout else "checked on demand"}

if __name__=='__main__':
    if '--version' in sys.argv[1:]:
        from . import __version__
        print(__version__)
        raise SystemExit(0)
    try:print(verify(build=True))
    finally:
        native=sys.modules.get(f'{__package__}.native_backend')
        if native is not None:native.close()
