"""Structured four-part operator-facing error messages: stage, cause, impact, and remedy."""


def describe(operation, details, impact=None, *, action=None):
    raw = str(details).strip()
    # Avoid double-wrapping messages already structured by describe().
    if raw.startswith('阶段：') and '\n问题：' in raw and '\n后果：' in raw and '\n解决建议：' in raw:
        return raw
    lines = [s.strip() for s in raw.splitlines() if s.strip()]
    reason = (lines[-1] if lines and 'Traceback (' in raw else ' '.join(lines)) or '未收到详细错误信息'
    default_action = (
        '请确认程序目录、运行环境或可执行文件完整后重试。'
        if '启动' in str(operation)
        else '请根据上方原因排查环境与输入后重新继续运行（已封存封装可直接复用）。'
    )
    resolved_action = action or default_action
    for keys, why, next_step in (
        (('permissionerror', 'permission denied', 'winerror 32', 'winerror 33', 'winerror 5]', 'winerror 5 ', '拒绝访问', '正在使用此文件', '正被其他程序写入'),
         '文件被其他程序占用或当前目录缺少读写权限',
         '请关闭占用目标图纸或缓存文件的软件（如 KLayout/Excel），确认目录可写后点击继续。'),
        (('filenotfounderror', 'no such file or directory', '不存在', '找不到'),
         '所需工程、图纸、测量表或缓存文件不存在',
         '请确认项目文件夹与原图未被移动或删除；若是缓存缺失，请重新导入或重新运行。'),
        (('no space left', 'winerror 112', '磁盘空间'),
         '输出目录或临时缓存所在磁盘剩余空间不足',
         '请清理目标盘空间（建议预留输出体积 3 倍以上）后点击继续，已完成分段会自动复用。'),
        (('memoryerror', 'cannot allocate memory', 'winerror 1450', 'winerror 1455',
          'bad_alloc', 'out of memory', '内存不足', '超过批次共享内存预算'),
         '系统可用内存或虚拟内存不足',
         '请关闭其他高内存程序、适当降低「并发线程」或设置「内存MB」上限后继续计算。'),
        (('topologyexception', 'geosexception', '无效几何', '轮廓相交'),
         '图形轮廓存在自相交或无效几何',
         '请按日志中提示的图层和封装坐标在预演软件中核对对应动区边界与图层图形。'),
        (('connectionrefusederror', 'brokenpipeerror', 'timeouterror', '无回执', '超时', '无进展', '连接中断', '意外退出'),
         '计算后端或子进程长时间无响应、意外退出或通信中断',
         '请等待系统负载回落或重启后端服务，适当降低并发后点击继续，已封存封装无需重算。'),
        (('crc', '校验失败', '校验不符', '已改变'),
         '文件完整性校验未通过或运行期间输入/目标文件被外部修改',
         '请检查磁盘健康与外部同步工具占用，确认输入未被修改后重新核对并继续。'),
        (('其他 realdataanalyse 正在使用', '已有活动任务', '正在计算其他任务'),
         '同一任务、输出路径或后端实例正在被其他窗口占用',
         '请等待占用窗口完成任务，或将不同任务分配到各自独立的项目目录与后端入口。'),
    ):
        if any(k in raw.lower() for k in keys):
            reason = why + '：' + reason
            if action is None:
                resolved_action = next_step
            break
    if len(reason) > 420:
        reason = reason[:417] + '…'
    resolved_impact = impact or '本次操作未全部完成，旧输出图纸已保护未覆盖；已完成且封存的封装进度保留。'
    stage_text = str(operation).strip() or '当前操作'
    header = stage_text if stage_text.endswith('未完成') or stage_text.endswith('失败') else f'{stage_text}未完成'
    return (
        f'阶段：{header}\n'
        f'问题：{reason}\n'
        f'后果：{resolved_impact}\n'
        f'解决建议：{resolved_action}'
    )

