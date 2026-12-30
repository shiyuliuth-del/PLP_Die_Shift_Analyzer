"""Standalone source / frozen entry point supporting GUI and completely windowless headless CLI modes."""
import json
import multiprocessing
import os
from pathlib import Path
import sys

if not getattr(sys, 'frozen', False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Tracks whether this process entered windowless headless mode so fatal error
# handlers never pop up a blocking Win32 MessageBoxW dialog.
_HEADLESS_ACTIVE = False

_ENV_HEADLESS_KEYS = ('RDA_HEADLESS', 'REALDATA_HEADLESS', 'PLP_WF_HEADLESS')
_RAW_HEADLESS_FLAGS = frozenset({
    '--headless', '--no-gui', '--no-window', '--cli',
    '--run', '--import-data', '--inspect', '--dump-config', '--version',
    '-h', '--help',
    '--action', '--config', '-c', '--status-file', '--log', '--log-format',
    '--json-events', '--cancel-file', '--resume', '--no-resume', '--result',
    '--quiet', '--no-quiet', '--keep-backends', '--no-keep-backends',
    '--save-project', '--no-save-project', '--no-ws-gate',
})


def _configure_stdio_utf8() -> None:
    """Ensure stdout/stderr are non-None, UTF-8, and line-buffered for real-time workbench log capture."""
    for _stream in ('stdout', 'stderr'):
        stream = getattr(sys, _stream, None)
        if stream is None:
            if getattr(sys, 'frozen', False):
                setattr(sys, _stream, open(os.devnull, 'w', encoding='utf-8'))
        elif hasattr(stream, 'reconfigure'):
            try:
                stream.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)
            except Exception:
                pass


def _quick_is_headless_hint(raw_argv) -> bool:
    """Zero-import fast check used by crash handlers before importing submodules."""
    for key in _ENV_HEADLESS_KEYS:
        raw = os.environ.get(key)
        if raw is not None and str(raw).strip().lower() in ('1', 'true', 'yes', 'on'):
            return True
    for tok in raw_argv:
        if str(tok).split('=', 1)[0] in _RAW_HEADLESS_FLAGS:
            return True
    return False


def _startup_requests_headless() -> bool:
    """Return True if env or startup/config JSON explicitly requests windowless headless mode."""
    from RealDataAnalyse.headless import ENV_CONFIG_PATH, is_env_headless
    if is_env_headless():
        return True
    try:
        from die_shift_studio.startup_config import load_startup_config
        for env_key in (ENV_CONFIG_PATH, 'PLP_WF_STARTUP_CONFIG'):
            env_cfg = (os.environ.get(env_key) or '').strip()
            if env_cfg and '\x00' not in env_cfg:
                p = Path(os.path.expandvars(env_cfg)).expanduser().resolve()
                if p.is_file():
                    cfg = load_startup_config('real_data', config_path=p)
                    return bool(cfg.headless)
        if str(os.environ.get('DIE_SHIFT_WORKBENCH', '')).strip().lower() in ('1', 'true', 'yes', 'on'):
            return False
        from RealDataAnalyse.transport import installation
        cfg = load_startup_config('real_data', base_dir=installation())
        return bool(cfg.headless)
    except Exception:
        return False


def _should_suppress_messagebox(raw_argv) -> bool:
    """Return True if a Windows MessageBoxW popup must be suppressed (fails closed on errors)."""
    if _HEADLESS_ACTIVE or _quick_is_headless_hint(raw_argv):
        return True
    try:
        from RealDataAnalyse.headless import is_headless_argv, is_linux_no_display
        if is_headless_argv(raw_argv) or is_linux_no_display():
            return True
        if _startup_requests_headless():
            return True
    except Exception:
        # If headless detection itself failed during a crash, fail safe and avoid blocking on UI.
        return True
    return False


def _run_legacy_json(args) -> int:
    """Preserve 100% backward compatibility for legacy --import-data / --run JSON invocations."""
    global _HEADLESS_ACTIVE
    _HEADLESS_ACTIVE = True
    from die_shift_studio.jobs import measured_workspace
    from RealDataAnalyse.headless import ensure_stdio_for_headless
    from RealDataAnalyse.storage import configure_logging
    from RealDataAnalyse.transport import installation

    ensure_stdio_for_headless()
    logger = configure_logging(installation())
    try:
        config = json.loads(Path(args.run or args.import_data).read_bytes())
        if args.import_data:
            database = Path(config['database']).resolve()
            log_root = next((p.parent for p in database.parents if p.name == 'Tasks'), database.parent)
            logger = configure_logging(log_root)
            import threading
            from RealDataAnalyse.excel import import_files
            result = import_files(
                **config,
                stop=threading.Event(),
                progress=lambda update: logger.info(
                    '%s',
                    update['text'] if isinstance(update, dict) and update.get('import_summary') else update,
                ),
            )
        else:
            configure_logging(measured_workspace(config['project']))
            if getattr(args, 'no_global_queue', None) is not None:
                config['no_global_queue'] = args.no_global_queue
            from RealDataAnalyse.runner import Runner
            result = Runner(**config).run()
        code = 0 if result.get('state', 'completed') == 'completed' else 1
    except Exception as exc:
        import logging
        logging.getLogger('RealDataAnalyse').exception('自动化任务失败')
        result, code = dict(state='error', message=str(exc)), 1
    finally:
        try:
            from RealDataAnalyse.transport import shutdown_linked_backends
            shutdown_linked_backends(log=logger.info)
        except Exception:
            pass
        try:
            from die_shift_studio.worker_health import cleanup_registered_resources
            cleanup_registered_resources()
        except Exception:
            pass
    if args.result:
        Path(args.result).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf8')
    return code


def main(argv=None):
    global _HEADLESS_ACTIVE
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    _configure_stdio_utf8()
    from RealDataAnalyse.headless import (
        build_parser, ensure_stdio_for_headless, is_headless_argv, is_linux_no_display, run_cli,
    )

    # Route any explicit headless/CLI/help/version/dump-config/inspect, startup-JSON headless,
    # or Linux server without DISPLAY/WAYLAND_DISPLAY strictly without Qt.
    if is_headless_argv(raw_argv) or _startup_requests_headless() or is_linux_no_display():
        _HEADLESS_ACTIVE = True
        # Check legacy --run / --import-data first without losing backward compatibility.
        if any(tok.split('=', 1)[0] in ('--run', '--import-data') for tok in raw_argv):
            ensure_stdio_for_headless()
            parser = build_parser()
            args = parser.parse_args(raw_argv)
            if args.run or args.import_data:
                return _run_legacy_json(args)
        return run_cli(raw_argv)

    # GUI mode: ensure frozen stdio streams are safe before importing Qt.
    _configure_stdio_utf8()

    from RealDataAnalyse.storage import configure_logging
    from RealDataAnalyse.transport import installation
    configure_logging(installation())
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    # NoLock branch: skip all license and MachineID checks in both source and frozen modes.
    from RealDataAnalyse.gui import launch
    return launch(
        project=args.project,
        layer_definition=args.layer_definition,
        no_global_queue=args.no_global_queue,
    )


if __name__ == '__main__':
    if any(arg == '--multiprocessing-fork' or arg.startswith('--multiprocessing-fork') for arg in sys.argv[1:]):
        for _blas_var in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
            if not str(os.environ.get(_blas_var, '')).strip():
                os.environ[_blas_var] = '1'
    multiprocessing.freeze_support()
    # Prevent spawned same-EXE ProcessPoolExecutor workers from re-extracting a fresh _MEI* temp dir.
    os.environ.pop('PYINSTALLER_RESET_ENVIRONMENT', None)
    try:
        raise SystemExit(main())
    except Exception:
        import traceback
        error = traceback.format_exc()
        try:
            from RealDataAnalyse.transport import installation
            log_dir = installation()
        except Exception:
            log_dir = Path(__file__).resolve().parent
        try:
            (log_dir / 'RealDataAnalyse-startup-error.log').write_text(error, encoding='utf8')
            hint = '无法启动实测任务。请查看程序目录的 RealDataAnalyse-startup-error.log。'
        except OSError:
            hint = '无法启动实测任务，也无法保存启动日志。请检查程序目录的写权限。'
        if sys.platform == 'win32' and not _should_suppress_messagebox(sys.argv[1:]):
            try:
                import ctypes
                from die_shift_studio.user_errors import describe
                ctypes.windll.user32.MessageBoxW(None, describe('RealDataAnalyse 启动', error, hint), 'RealDataAnalyse 启动失败', 16)
            except Exception:
                if sys.stderr is not None:
                    print(error, file=sys.stderr, flush=True)
        else:
            if sys.stderr is not None:
                print(error, file=sys.stderr, flush=True)
        raise SystemExit(1)
