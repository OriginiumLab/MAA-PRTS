# -*- coding: utf-8 -*-
"""MuMu 桌面弹窗。只挂在原生窗口上，读取状态不提权，写操作须明确指定方向。"""
from __future__ import annotations

import ctypes
import subprocess
import sys
import threading
from pathlib import Path

from . import applog

_SERVICES = ('MuMuNxService.exe', 'MuMuPlayerService.exe')
_IFEO = r'SOFTWARE\Microsoft\Windows NT\CurrentVersion\Image File Execution Options'
_OWNER = 'MAA-PRTS.MuMuAds'
_lock = threading.Lock()


def _rule(name):
    """返回（PRTS 标记，拦截规则，存在其他设置）。不把访问失败当作规则不存在。"""
    import winreg
    from System import Environment

    try:
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _IFEO + '\\' + name)
    except FileNotFoundError:
        return False, False, False
    with key:
        try:
            marker, kind = winreg.QueryValueEx(key, _OWNER)
            owned = kind == winreg.REG_DWORD and marker in (1, 2)
        except FileNotFoundError:
            owned = False
        try:
            value, kind = winreg.QueryValueEx(key, 'Debugger')
        except FileNotFoundError:
            return owned, False, False
        stub = Environment.SystemDirectory + r'\systray.exe'
        blocked = kind == winreg.REG_SZ and value.casefold() == stub.casefold()
        return owned, blocked, not blocked


def _supported():
    return sys.platform == 'win32' and not hasattr(ctypes.windll.ntdll, 'wine_get_version')


def status() -> str:
    if not _supported():
        return 'unsupported'
    try:
        rules = [_rule(name) for name in _SERVICES]
        managed = any(owned for owned, _, _ in rules)
        if all(blocked for _, blocked, _ in rules):
            return 'blocked' if managed else 'external'
        if managed:
            return 'partial'  # 仍要能恢复，不能让残留规则无处清理
        return 'conflict' if any(other for _, _, other in rules) else 'clear'
    except Exception as e:
        applog.log('MuMu 弹窗规则读取失败：%s' % e)
        return 'error'


def _start_info(action: str):
    # pywebview 的 Windows 后端已加载 pythonnet。只提权系统 PowerShell，
    # 从包内读完固定脚本再请求 UAC，不经 cmd，也不传入账号、安装目录等数据。
    from System import Environment
    from System.Diagnostics import ProcessStartInfo, ProcessWindowStyle

    script = Path(__file__).with_suffix('.ps1').read_text(encoding='utf-8-sig')
    info = ProcessStartInfo()
    info.WorkingDirectory = Environment.SystemDirectory
    info.FileName = str(Path(info.WorkingDirectory) / 'WindowsPowerShell/v1.0/powershell.exe')
    info.Arguments = subprocess.list2cmdline([
        '-NoProfile', '-NonInteractive', '-Command', '& {\n' + script + '\n} ' + action])
    info.UseShellExecute = True
    info.Verb = 'runas'
    info.WindowStyle = ProcessWindowStyle.Hidden
    return info


def _run(action: str) -> int:
    from System.ComponentModel import Win32Exception
    from System.Diagnostics import Process

    info = _start_info(action)
    try:
        process = Process.Start(info)
    except Win32Exception as e:
        if e.NativeErrorCode == 1223:  # ERROR_CANCELLED
            return -1
        raise
    try:
        # 在桥接工作线程等到退出，避免超时后脚本还在修改系统，界面却允许再次操作。
        process.WaitForExit()
        return process.ExitCode
    finally:
        process.Dispose()


def apply(action: str) -> dict:
    if action not in ('block', 'restore'):
        raise ValueError('无效的 MuMu 弹窗操作')
    if not _lock.acquire(blocking=False):
        return {'ok': False, 'message': '正在处理 MuMu 弹窗，请稍候'}
    try:
        before = status()
        allowed = ('clear',) if action == 'block' else ('blocked', 'partial')
        if before not in allowed:
            return {'ok': False, 'state': before, 'message': '规则状态已变化，请重新确认'}
        code = _run(action)
        state = status()
        applog.log('MuMu 弹窗 %s：%s → %s，退出码 %d' % (action, before, state, code))
        errors = {
            -1: '已取消管理员授权，未更改设置',
            20: '另一个窗口正在处理 MuMu 弹窗，请稍后再试',
            21: '防火墙规则未能清理，请检查 Windows 防火墙服务后重试恢复',
            22: '找不到系统文件 systray.exe，无法移除弹窗',
            23: '规则状态已变化，请重新确认',
        }
        if action == 'restore' and code == 0 and state in ('clear', 'external', 'conflict'):
            msg = '已撤销 MAA-PRTS 的规则，其他工具的设置已保留'
        elif action == 'block' and code in (0, 10, 11, 12) and state == 'blocked':
            firewall = '未添加或未全部写入' if code in (10, 12) else '已添加'
            applog.log('MuMu 广告服务已禁止启动，出站防火墙规则' + firewall)
            msg = '已移除 MuMu 桌面弹窗广告'
            if code in (11, 12):
                msg = '已禁止广告服务启动。当前广告进程未退出，重启电脑后生效'
        else:
            msg = errors.get(code, '未能确认操作成功，请检查系统权限和安全软件提示后重试')
            return {'ok': False, 'state': state, 'message': msg}
        return {'ok': True, 'state': state, 'message': msg}
    except FileNotFoundError as e:
        applog.log('缺少 MuMu 弹窗脚本：%s' % e)
        return {'ok': False, 'message': '缺少 MuMu 弹窗脚本，请重新解压完整的 MAA-PRTS 发布包'}
    except Exception as e:
        applog.log('MuMu 弹窗操作失败：%s' % e)
        return {'ok': False, 'state': status(), 'message': '操作失败，请检查 Windows PowerShell 和管理员权限'}
    finally:
        _lock.release()
