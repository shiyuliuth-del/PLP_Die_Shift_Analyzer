"""Cancellable resource waits and supervision for private compute pools."""
import time

STALL_SECONDS = 300


def wait_memory(stop, report, minimum_mb=512):
    from .resources import resource_profile

    started = last = time.monotonic()
    waiting = False
    while True:
        profile = resource_profile()
        available = profile['available_memory_mb']
        threshold = min(minimum_mb, max(64, profile.get('total_memory_mb', 4096) // 5))
        if available >= threshold:
            if waiting:
                report(f'可用内存已恢复到 {available} MB，继续执行')
            return profile
        now = time.monotonic()
        if not waiting or now - last >= 10:
            report(f'可用内存 {available} MB，低于 {threshold} MB，已等待 {int(now-started)} 秒。'
                   '暂停新任务，释放内存后自动继续，也可安全停止')
            last = now
        waiting = True
        if stop.wait(1):
            raise InterruptedError('等待内存时已安全停止')


def stop_pool(pool):
    """Only terminate workers owned by this disposable pool."""
    if hasattr(pool, 'kill_workers'):
        pool.kill_workers()
        return
    processes = list((getattr(pool, '_processes', None) or {}).copy().values())
    for child in processes:
        if child.is_alive():
            child.kill()
    pool.shutdown(wait=False, cancel_futures=True)


class PoolWatch:
    def __init__(self):
        self.reset()

    def reset(self):
        self.last = self.reported = time.monotonic()

    def check(self, pool, report):
        now = time.monotonic()
        if now - self.last >= STALL_SECONDS:
            stop_pool(pool)
            raise TimeoutError('子进程长时间没有完成回执，已关闭本任务进程池。已封存图纸可继续使用，请降低并发后重试')
        if now - self.reported >= 15:
            report(f'等待子进程回执 {int(now-self.last)} 秒，超过 {STALL_SECONDS} 秒将回收进程并补算')
            self.reported = now
