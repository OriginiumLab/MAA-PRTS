# -*- coding: utf-8 -*-
"""后台任务：跑耗时操作（拉 token、写 MAA）并让前端轮询进度"""
from __future__ import annotations

import os
import re
import threading
import time
import traceback
import uuid

from . import applog
from . import settings

_tasks = {}
_lock = threading.Lock()
_keep = 40

# 创建序号：Windows 上 time.time() 的粒度约 15.6ms，连着建两个任务很可能拿到
# **完全相同**的 startedAt。`_wait_idle` 靠「谁更早」决定谁等谁，光比时间会
# 把同一毫秒建的兄弟任务判成「不比我早」→ 该等的没等（CI 上 B69 就是这样挂的：
# 线程立刻返回 True，一行日志都没有）。序号单调递增，同毫秒也能分出先后。
_seq = 0

# 每个任务的日志同时落一份到 debug/tasks/<tid>.log（2026-11-22 加）：
# 以前只存在内存里，窗口一关就全没了——用户报「多开只有一台在跑」时，
# 5556 那组一行日志都没有，想查也没现场。文件很小（几 KB），顺手就写。
_TASK_LOG_DIR = os.path.join(settings.DEBUG_DIR, 'tasks')


def _open_log(tid, title, path=None):
    try:
        if path:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        else:
            os.makedirs(_TASK_LOG_DIR, exist_ok=True)
            path = os.path.join(_TASK_LOG_DIR, '%s.log' % tid)
        fh = open(path, 'w', encoding='utf-8', newline='')
        fh.write('# %s  %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), title))
        return fh
    except Exception:                           # noqa: BLE001 日志落不下来不能拖垮任务
        return None


def _decorate(text, prefix):
    """给一行日志补 ``[账号]`` 前缀；已有前缀原样，``[组 ...]`` 改写成账号

    多开时两台模拟器的日志会被 tail 到同一个任务里交错显示，前端右栏按账号
    分栏只能靠这个前缀认人。写在 ``log()`` 这一层而不是每个调用点：MAA 的
    「MaaCore 已加载 / 模拟器已连接」是 ``maaplan.run_core`` 直接调
    ``tasks.log_factory`` 写的，包装 worker 的 log 函数根本拦不到它。
    """
    s = str(text)
    if not prefix:
        return s
    m = re.match(r'^\[([^\]]{1,60})\]\s*(.*)$', s, re.S)
    if not m:
        return prefix + ' ' + s
    label, rest = m.group(1), m.group(2)
    if label.startswith('组 '):
        return prefix + ' ' + rest
    return s


def create(title: str, fn=None, owners=None, log_path=None, prefix='') -> str:
    """建一个后台任务，返回 taskId

    ``owners``：这个任务属于哪些账号（账号文件名，单个字符串或列表）。
    前端右栏按账号分栏显示日志，要靠它知道「这个任务的日志该出现在哪个
    tab 里」；不传就当全局任务（所有 tab 都能看到）。

    ``log_path``：日志文件落到别处（默认 ``debug/tasks/<tid>.log``）。多开
    子进程用它把自己的日志写到父进程约定的位置，父进程 tail 文件转发。

    ``prefix``：形如 ``[昵称]``，这个任务的每一行日志自动带上它（多开子
    进程专用，见 :func:`_decorate`）。
    """
    if isinstance(owners, str):
        owners = [owners]
    owners = [str(x) for x in (owners or []) if str(x).strip()]
    tid = uuid.uuid4().hex[:12]
    fh = _open_log(tid, title, log_path)
    global _seq
    with _lock:
        _seq += 1
        _tasks[tid] = {
            'id': tid, 'title': title, 'status': 'running',
            'logs': [], 'result': None, 'error': None,
            'steps': [], 'owners': owners, 'seq': _seq,
            'startedAt': time.time(), 'endedAt': None, '_fh': fh,
            '_prefix': str(prefix or ''),
        }
        # 清理旧任务
        if len(_tasks) > _keep:
            for k in sorted(_tasks, key=lambda x: _tasks[x]['startedAt'])[:len(_tasks) - _keep]:
                if _tasks[k]['status'] != 'running':
                    old = _tasks.pop(k, None)
                    if old and old.get('_fh'):
                        try:
                            old['_fh'].close()
                        except Exception:
                            pass

    if fn is None:
        return tid

    def run():
        try:
            res = fn() if fn else None
            finish(tid, result=res)
        except Exception as e:
            finish(tid, error='%s: %s' % (type(e).__name__, e),
                   result={'traceback': traceback.format_exc()})

    threading.Thread(target=run, daemon=True, name='task-' + tid).start()
    return tid


def finish(tid, result=None, error=None):
    with _lock:
        t = _tasks.get(tid)
        if not t:
            return
        was_running = t['status'] == 'running'
        t['status'] = 'error' if error else 'done'
        t['result'] = result
        t['error'] = error
        t['endedAt'] = time.time()
        # 任务炸了，但 skill 里没来得及收尾（比如预检直接抛「一关都打不了」）：
        # 把链路图上**还挂着「进行中」的最后一个节点**染红并写上原因，前端
        # 才不会留一个一直转圈、也不知道败在哪一步的节点（2026-12-12）。
        if error:
            for s in reversed(t.get('steps') or []):
                if s.get('status') == 'run':
                    s['status'] = 'fail'
                    if not s.get('detail'):
                        s['detail'] = str(error).split('\n')[0][:120]
                    break
        fh = t.get('_fh')
        if fh:
            try:
                fh.write('# %s %s%s\n'
                         % ('失败' if error else '结束',
                            time.strftime('%H:%M:%S'),
                            ('：' + error) if error else ''))
                fh.flush()
            except Exception:
                pass
    if error and was_running:
        # 失败任务此前只存在于内存（前端还能看，重启即没）。摘要 + traceback
        # 落一份到 debug/app.log，排障才有现场——文件 IO 放锁外，别卡任务队列
        tb = ''
        if isinstance(result, dict):
            tb = (result.get('traceback') or '').strip()
        applog.log(('[任务失败] %s：%s' % (t['title'], error))
                   + (('\n' + tb) if tb else ''))


def log(tid, line: str):
    with _lock:
        t = _tasks.get(tid)
        if t is not None:
            text = _decorate(str(line).rstrip('\n'), t.get('_prefix'))
            t['logs'].append(text)
            if len(t['logs']) > 800:
                del t['logs'][:200]
            fh = t.get('_fh')
            if fh:
                try:
                    fh.write(text + '\n')
                    fh.flush()
                except Exception:
                    pass


def log_factory(tid):
    return lambda line: log(tid, line)


# ---------------------------------------------------------------- 链路图（进度节点）
#
# 用户 2026-12-12：「agent 看不见任务进度，右上角日志上方腾一块专门显示进度，
# 唤醒 / 导航 / 挂关卡这些都用链路图显示，通过染绿、出错染红」。
#
# 日志是给人读的流水账，链路图要的是**结构**：谁先谁后、哪一步过了、哪一步
# 炸了。所以不让前端去猜日志文本（改一句话就全失效），改由后端在关键节点
# 主动打点：同一个 key 反复调用只更新状态，不重复插节点——这样「预检」
# 一开始就能先铺成灰的，跑到哪染到哪。
#
# 状态：pending 还没跑到 / run 进行中 / ok 通过 / fail 翻车 / skip 跳过
# （前端按 status 上色：ok 绿、fail 红、run 呼吸、其余灰）
STEP_STATUS = ('pending', 'run', 'ok', 'fail', 'skip')

# 长跑任务（几百关的扫图）节点会有上百个，别无限涨：超了就砍掉中间那段，
# 首节点（通常是「排计划」）和最近的都留着。
_STEP_KEEP = 400


def step(tid, key, label=None, status='run', detail=''):
    """往任务的链路图里打一个节点（幂等：同一个 key 只更新状态）

    ``tid`` 为空（同步调用 / 冒烟里直接跑 skill）时什么都不做，调用方不用
    到处判空。
    """
    if not tid or not key:
        return None
    with _lock:
        t = _tasks.get(tid)
        if t is None:
            return None
        steps = t.setdefault('steps', [])
        node = None
        for s in steps:
            if s.get('key') == str(key):
                node = s
                break
        if node is None:
            node = {'key': str(key), 'label': str(label or key),
                    'status': 'pending', 'detail': '', 'at': 0.0}
            steps.append(node)
            if len(steps) > _STEP_KEEP:
                del steps[1:_STEP_KEEP // 2]
        if label:
            node['label'] = str(label)
        if status:
            node['status'] = str(status)
        if detail:
            node['detail'] = str(detail)
        node['at'] = time.time()
        return dict(node)


def step_factory(tid):
    """``step(tid, ...)`` 的柯里化，跑机层拿着它打点不用到处传 tid"""
    return lambda key, label=None, status='run', detail='': step(
        tid, key, label, status, detail)


# 对外只给这些字段。/api/task 直接把这份 dict 丢给 json.dumps，**绝不能带
# 文件句柄**：2026-11-22 加日志落盘时把 fh 塞进了任务 dict，`dict(t)` 原样
# 带出去 → `TypeError: Object of type TextIOWrapper is not JSON serializable`
# → 接口 500 → 前端每 700ms 收到一次失败，右栏只剩一行任务名、一条日志都
# 没有（用户报「右边日志都消失了」）。内部字段一律下划线开头，这里过滤。
_PUBLIC = ('id', 'title', 'status', 'logs', 'result', 'error',
           'steps', 'owners', 'startedAt', 'endedAt')


def _public(t, since=0):
    out = {k: t.get(k) for k in _PUBLIC}
    logs = t.get('logs') or []
    out['logs'] = logs[since:]
    out['logCount'] = len(logs)
    # 节点每次都给全量（几十个 dict，比日志小得多），前端直接照着重画链路图。
    # 必须复制：json.dumps 和 step() 会在两个线程里同时碰这份 list。
    out['steps'] = [dict(s) for s in (t.get('steps') or [])]
    return out


def get(tid, since=0):
    with _lock:
        t = _tasks.get(tid)
        if not t:
            return None
        return _public(t, since)


def for_owner(file, limit=8):
    """某个账号相关的任务（新的在前，含完整日志）

    前端切账号时要立刻把「这个号自己的日志」摆出来——只在内存里记新写入
    的行不够，切回来得能看到切换前已经跑完的那些。
    """
    f = str(file or '').strip()
    with _lock:
        rows = [_public(t) for t in _tasks.values()
                if not f or not t.get('owners') or f in t['owners']]
    rows.sort(key=lambda r: r.get('startedAt') or 0, reverse=True)
    return rows[:max(1, int(limit or 8))]


def running():
    with _lock:
        return [t for t in _tasks.values() if t['status'] == 'running']


def seq_of(tid):
    """任务的创建序号（同毫秒建的两个任务也能分出谁先谁后）"""
    with _lock:
        t = _tasks.get(tid)
        return (t or {}).get('seq') or 0


def wait_all(timeout=5.0):
    """等所有在跑的任务结束（进程退出前调用）。

    返回超时后仍未结束的任务标题列表；全部跑完则返回 []。
    """
    deadline = time.time() + timeout
    while True:
        left = running()
        if not left:
            return []
        if time.time() >= deadline:
            return [t['title'] for t in left]
        time.sleep(0.1)
