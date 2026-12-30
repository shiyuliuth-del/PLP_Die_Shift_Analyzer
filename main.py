"""Source and PyInstaller entry point (Windows & Linux, GUI and zero-Qt headless)."""
import argparse
import multiprocessing
import os
import sys

_ENV_HEADLESS_KEYS = ('PLP_WF_HEADLESS', 'DSA_HEADLESS', 'DIE_SHIFT_HEADLESS')
_RAW_HEADLESS_FLAGS = frozenset({
    '--headless', '--no-window', '--no-gui', '--cli',
    '--action', '--config', '-c',
    '--status-file', '--result', '--cancel-file', '--log',
    '--output', '-o', '--save-project', '--version',
    '-h', '--help',
})


def _quick_is_headless_hint(raw_argv) -> bool:
    """Zero-import fast check so crash handlers never pop up a blocking Win32 MessageBoxW."""
    for key in _ENV_HEADLESS_KEYS:
        raw = os.environ.get(key)
        if raw is not None and str(raw).strip().lower() in ('1', 'true', 'yes', 'on'):
            return True
    for tok in raw_argv:
        if str(tok).split('=', 1)[0] in _RAW_HEADLESS_FLAGS:
            return True
    if sys.platform.startswith('linux'):
        if (
            not (os.environ.get('DISPLAY') or '').strip()
            and not (os.environ.get('WAYLAND_DISPLAY') or '').strip()
            and not (os.environ.get('QT_QPA_PLATFORM') or '').strip()
        ):
            return True
    return False


if __name__=='__main__':
    if any(arg == '--multiprocessing-fork' or arg.startswith('--multiprocessing-fork') for arg in sys.argv[1:]):
        for _blas_var in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
            if not str(os.environ.get(_blas_var, '')).strip():
                os.environ[_blas_var] = '1'
    try:
        multiprocessing.freeze_support()
    except (PermissionError, OSError, EOFError):
        # On Windows onefile PyInstaller builds, a spawned child process whose
        # parent has already closed/terminated (or hit a handle-duplication
        # access race) raises WinError 5 in multiprocessing.reduction.duplicate.
        # Exit quietly for orphaned --multiprocessing-fork children instead of
        # showing an unhandled-exception popup.
        if any(arg == '--multiprocessing-fork' or arg.startswith('--multiprocessing-fork') for arg in sys.argv[1:]):
            raise SystemExit(0)
        raise
    # Prevent spawned same-EXE ProcessPoolExecutor workers from re-extracting a fresh _MEI* temp dir.
    os.environ.pop('PYINSTALLER_RESET_ENVIRONMENT', None)
    try:
        from die_shift_studio.openssl_compat import disable_legacy_provider
        disable_legacy_provider()
    except Exception:
        # Optional OpenSSL tuning must never prevent the app from starting.
        pass

    raw_argv = list(sys.argv[1:])
    has_measured = any(tok.split('=', 1)[0] in ('--measured-output', '--ipc-endpoint') for tok in raw_argv)
    has_smoke = any(tok.split('=', 1)[0] == '--smoke-test' for tok in raw_argv)
    source_debug = not getattr(sys, 'frozen', False) and str(os.environ.get('DSA_DEBUG', '')).strip().lower() in ('1', 'true', 'yes', 'on')
    hidden_backend = (
        str(os.environ.get('RDA_HIDDEN_BACKEND', '')).strip().lower() in ('1', 'true', 'yes', 'on')
        and str(os.environ.get('RDA_SHOW_BACKEND_GUI', '')).strip().lower() not in ('1', 'true', 'yes', 'on')
    )
    headless_mode = False
    console_mode = source_debug or has_smoke

    try:
        if not has_measured and not has_smoke:
            from die_shift_studio.headless import ensure_stdio_utf8, should_run_headless
            if should_run_headless(raw_argv):
                headless_mode = True
                console_mode = True
                ensure_stdio_utf8()
                from die_shift_studio.reconstruction_workers import enable_spawn
                enable_spawn()
                from die_shift_studio.headless import run_headless
                raise SystemExit(run_headless(raw_argv))

        # On Linux servers without DISPLAY/WAYLAND_DISPLAY (or hidden IPC backend), select Qt offscreen
        # BEFORE importing PyQt so --measured-output and --smoke-test never abort on missing X11.
        if sys.platform.startswith('linux'):
            no_display = (
                not (os.environ.get('DISPLAY') or '').strip()
                and not (os.environ.get('WAYLAND_DISPLAY') or '').strip()
            )
            if no_display or (has_measured and hidden_backend):
                os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

        from die_shift_studio.frozen_support import prepare_runtime, hide_owned_console, smoke
        from die_shift_studio.reconstruction_workers import enable_spawn
        enable_spawn()
        if not console_mode:
            hide_owned_console()
        prepare_runtime()
        parser = argparse.ArgumentParser(description='Die Shift Analyze')
        parser.add_argument('--project')
        parser.add_argument('--measured-output', action='store_true')
        parser.add_argument('--ipc-endpoint')
        parser.add_argument('--smoke-test', help=argparse.SUPPRESS)
        args = parser.parse_args(raw_argv)
        # NoLock branch: skip all license and MachineID checks in both source and frozen modes.
        authorization = None
        from die_shift_studio.dependencies import verify
        verify(require_klayout=False)
        if args.smoke_test:
            raise SystemExit(smoke(args.smoke_test))
        from die_shift_studio.gui import launch
        raise SystemExit(launch(args.project, args.measured_output, args.ipc_endpoint, authorization=authorization))
    except SystemExit:
        raise
    except Exception:
        import traceback
        error = traceback.format_exc()
        try:
            from die_shift_studio.jobs import installation_root
            (installation_root() / 'startup-error.log').write_text(error, encoding='utf-8')
        except Exception:
            hint = '无法打开图纸，也无法写入启动日志。请检查程序目录的写权限。'
        else:
            hint = '无法进入图纸界面。请查看程序目录的 startup-error.log。'
        suppress_popup = (
            console_mode
            or hidden_backend
            or headless_mode
            or _quick_is_headless_hint(raw_argv)
        )
        if not suppress_popup and not has_measured and not has_smoke:
            try:
                from die_shift_studio.headless import should_run_headless
                suppress_popup = bool(should_run_headless(raw_argv))
            except Exception:
                suppress_popup = True
        if sys.platform == 'win32' and not suppress_popup:
            try:
                import ctypes
                from die_shift_studio.user_errors import describe
                ctypes.windll.user32.MessageBoxW(None, describe('Die Shift Analyze 启动', error, hint), 'Die Shift Analyze', 16)
            except Exception:
                if sys.stderr is not None:
                    print(error, file=sys.stderr, flush=True)
        else:
            if sys.stderr is not None:
                print(error, file=sys.stderr, flush=True)
        raise SystemExit(1)
