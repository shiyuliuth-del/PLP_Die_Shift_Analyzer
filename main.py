"""Source and PyInstaller windowed entry point."""
import argparse
import multiprocessing
import os
import sys

if __name__=='__main__':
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
    try:
        from die_shift_studio.openssl_compat import disable_legacy_provider
        disable_legacy_provider()
    except Exception:
        # Optional OpenSSL tuning must never prevent the window from opening.
        pass
    source_debug = not getattr(sys, 'frozen', False) and str(os.environ.get('DSA_DEBUG', '')).strip().lower() in ('1', 'true', 'yes', 'on')
    console_mode = source_debug or bool({'--smoke-test', '--gpu-info'}.intersection(sys.argv))
    try:
        from die_shift_studio.frozen_support import prepare_runtime,hide_owned_console,smoke
        from die_shift_studio.reconstruction_workers import enable_spawn
        enable_spawn()
        if not console_mode:hide_owned_console()
        prepare_runtime()
        parser=argparse.ArgumentParser(description='Die Shift Analyze')
        parser.add_argument('--project');parser.add_argument('--measured-output',action='store_true');parser.add_argument('--ipc-endpoint');parser.add_argument('--smoke-test',help=argparse.SUPPRESS)
        parser.add_argument('--gpu-info',metavar='FILE',help='write offline GPU self-test results to a JSON file')
        args=parser.parse_args()
        # NoLock branch: skip all license and MachineID checks in both source and frozen modes.
        authorization=None
        if args.gpu_info:
            import json
            from pathlib import Path
            from die_shift_studio.acceleration import capabilities,graphics_inventory
            report=dict(capabilities(),adapters=graphics_inventory())
            Path(args.gpu_info).write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf8')
            raise SystemExit(0)
        from die_shift_studio.dependencies import verify
        verify(require_klayout=False)
        if args.smoke_test:raise SystemExit(smoke(args.smoke_test))
        from die_shift_studio.gui import launch
        raise SystemExit(launch(args.project,args.measured_output,args.ipc_endpoint,authorization=authorization))
    except Exception:
        import traceback
        from pathlib import Path
        from die_shift_studio.jobs import installation_root
        error=traceback.format_exc()
        try:(installation_root()/'startup-error.log').write_text(error,encoding='utf-8')
        except OSError:pass
        if sys.platform=='win32' and not console_mode:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None,'启动未完成，请查看程序目录 startup-error.log。\n'+str(error[-1800:]),'Die Shift Analyze',16)
        else:print(error,file=sys.stderr)
        raise SystemExit(1)
