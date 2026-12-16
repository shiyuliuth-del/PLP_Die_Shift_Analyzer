"""Short operator-facing messages. Callers retain raw diagnostics in their log."""
def describe(operation, details, impact=None):
    raw=str(details).strip()
    lines=[s.strip() for s in raw.splitlines() if s.strip()]
    reason=(lines[-1] if lines and 'Traceback (' in raw else ' '.join(lines)) or '没有收到详细错误信息'
    action='' if '启动' in operation else '请查看运行信息中的详细原因后重试。'
    for keys,why,next_step in (
        (('permissionerror','permission denied','winerror 32','winerror 5]'),'文件被占用或当前目录没有读写权限','请关闭占用文件的程序，并检查目录权限。'),
        (('filenotfounderror','no such file or directory'),'找不到需要的文件或目录','请检查工程路径和文件是否已移动。'),
        (('no space left','winerror 112'),'磁盘剩余空间不足','请清理输出和临时目录所在磁盘。'),
        (('memoryerror','cannot allocate memory','winerror 1450','winerror 1455','bad_alloc','out of memory','内存不足'),'系统可用资源不足','请降低最大并行数并关闭其他大型任务。'),
        (('topologyexception','geosexception'),'图形轮廓相交或存在无效几何','请按日志中的坐标检查相应图层和动区边界。'),
        (('connectionrefusederror','brokenpipeerror','timeouterror','无回执','超时','无进展','连接中断'),'服务未响应或通信中断','请检查实测服务状态和任务记录，再决定是否重试。'),
    ):
        if any(k in raw.lower() for k in keys):
            reason=why+'。'+reason
            action=next_step
            break
    if len(reason)>420:reason=reason[:417]+'…'
    return '\n'.join(x for x in (f'{operation}未完成',reason,impact,action) if x)
