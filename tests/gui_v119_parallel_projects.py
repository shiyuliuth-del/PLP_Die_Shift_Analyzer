"""Run two separate relocated projects concurrently through the same installation."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import os

from gui_unicode_project import run

if __name__ == '__main__':
    with TemporaryDirectory(prefix='dsa-parallel-') as temp:
        root = Path(temp).resolve()
        if os.name != 'nt':
            os.environ['LOCALAPPDATA'] = str(root / '进程状态')
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(run, root / name, relocated=True, share_fixed=share)
                    for name, share in (('副本一', True), ('副本二', False))]
            for job in jobs:
                job.result()
    print('RELOCATED_PARALLEL_PROJECTS_PASS', 'frozen' if os.environ.get('REALDATA_TEST_EXE') else 'source',
          'two independent four-package jobs, fixed RDL switch on and off', flush=True)
