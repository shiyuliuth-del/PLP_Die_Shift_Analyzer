"""Cancellable resource waits and supervision for private compute pools."""
import os
import time

STALL_SECONDS = max(10, int(os.environ.get('REALDATA_STALL_SECONDS', '300') or 300))


def memory_threshold_mb(profile, minimum_mb=512):
    return min(minimum_mb, max(64, profile.get('total_memory_mb', 4096) // 5))


def is_memory_low(minimum_mb=512):
    from .resources import resource_profile
    profile = resource_profile()
    return profile['available_memory_mb'] < memory_threshold_mb(profile, minimum_mb)


def wait_memory(stop, report, minimum_mb=512, *, label=''):
    from .resources import resource_profile

    started = last = time.monotonic()
    waiting = False
    prefix = f'{label} · ' if label else ''
    while True:
        profile = resource_profile()
        available = profile['available_memory_mb']
        threshold = memory_threshold_mb(profile, minimum_mb)
        if available >= threshold:
            if waiting:
                report(f'{prefix}系统可用内存已恢复至 {available} MB（阈值 {threshold} MB），自动继续执行')
            return profile
        now = time.monotonic()
        if not waiting or now - last >= 5:
            report(
                f'{prefix}系统可用内存偏低（剩余 {available} MB < 安全阈值 {threshold} MB，已等待 {int(now - started)} 秒），'
                '暂缓新任务派发，待内存释放后自动继续（可随时安全停止）'
            )
            last = now
        waiting = True
        if stop.wait(1):
            raise InterruptedError('等待系统内存释放时已安全停止')


def stop_pool(pool):
    """Only terminate workers owned by this disposable pool."""
    if hasattr(pool, 'kill_workers'):
        pool.kill_workers()
        return
    processes = list((getattr(pool, '_processes', None) or {}).copy().values())
    for child in processes:
        if child.is_alive():
            try:
                child.kill()
            except Exception:
                pass
    try:
        pool.shutdown(wait=False, cancel_futures=True)
    except Exception:
        pass


def tick_heartbeat(heartbeat):
    """Increment a cross-process monotonic integer heartbeat counter safely."""
    if heartbeat is None:
        return
    try:
        lock = getattr(heartbeat, 'get_lock', None)
        if lock is not None:
            with lock():
                heartbeat.value += 1
        else:
            heartbeat.value += 1
    except Exception:
        pass


class PoolWatch:
    def __init__(self, stall_seconds=None, label='子进程', heartbeat=None):
        self.stall_seconds = STALL_SECONDS if stall_seconds is None else max(1, float(stall_seconds))
        self.label = label
        self.heartbeat = heartbeat
        self._last_hb = None
        self.reset()

    def _read_hb(self):
        if self.heartbeat is None:
            return None
        try:
            return int(self.heartbeat.value)
        except Exception:
            return None

    def reset(self):
        now = time.monotonic()
        self.last = self.reported = now
        self._last_hb = self._read_hb()

    def check(self, pool, report):
        now = time.monotonic()
        hb = self._read_hb()
        if hb is not None and hb != self._last_hb:
            # Refresh using strictly the parent process's own monotonic clock.
            self._last_hb = hb
            self.last = now
        elapsed = now - self.last
        if elapsed >= self.stall_seconds:
            stop_pool(pool)
            raise TimeoutError(
                f'{self.label}已连续 {int(elapsed)} 秒无进展或无回执，已强制终止卡死进程池以便重启重试'
            )
        if now - self.reported >= 15:
            report(
                f'等待{self.label}回执已 {int(elapsed)} 秒'
                f'（超过 {int(self.stall_seconds)} 秒将自动回收重启并续算）'
            )
            self.reported = now

