"""Source and PyInstaller windowed entry point."""
import argparse
import multiprocessing
import os
import sys

if __name__=='__main__':
    multiprocessing.freeze_support()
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
        debug=None
        if any(str(os.environ.get(name,'')).strip().lower() in ('1','true','yes','on')
               for name in ('DSA_DEBUG','DIESHIFT_SKIP_LICENSE')):
            from die_shift_studio.license_debug import authorization as debug_authorization
            debug=debug_authorization()
        if getattr(sys,'frozen',False):
            if debug is not None:
                authorization=debug
            elif args.smoke_test or args.gpu_info:
                from die_shift_studio.license_core import LicenseError,installed_authorization
                try:authorization=installed_authorization()
                except LicenseError as exc:raise SystemExit(str(exc)) from exc
            else:
                from die_shift_studio.license_ui import require_activation
                app,authorization=require_activation()
                if authorization is None:raise SystemExit(1)
        else:
            authorization=debug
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
