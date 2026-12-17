# -*- coding: utf-8 -*-
"""挂关流程的 skill 化：把「唤醒 / 导航 / 过剧情 / 自动战斗 / 签到」拆成
可单独调用、也可按周目编排串起来的最小单元。

为什么拆（2026-11-17 用户需求）：
    MN 这种周目流程 = 唤醒 → 导航 → 过 mn-st-1 → 打 mn-1~7 → 过 mn-st-2
    → 打 mn-8 → 导航 EX → 打 mn-ex-1~8。以前这些能力全耦合在
    maaplan.run_core 的一次任务队列里，MAA 一被剧情关卡卡住整条链就停；
    拆开后每步独立执行、失败当场停 + 落日志，上层（助手 / 前端）能
    精确知道卡在哪一步并提醒用户。

每个 skill 都是一个 ``run(params, log) -> dict``，统一由 :func:`run_skill`
调度到后台任务（tasks.py），返回 taskId 给前端 / 助手轮询进度。

  skill        对应能力                                    依托
  ----------  ------------------------------------------  ----------------
  wakeup      唤醒游戏到主界面（按尾号切号）               maaplan StartUp
  navigate    从主界面导航到任意活动 / 主线章节            stagenav.goto_stage_list
              （活动含 EX / S / MO；主线 EP00~17 走 mainnav）
  fight       自动战斗：编队 / 借助战 / 吃理智药 / 开打    maaplan.run_core
  skip_story  过剧情关（mn-st-1 这类 ST 关）               stagenav + 跳幕
  signin      森空岛签到（单号 / 全部）                    signin.run
  weekly      周目编排：把上面几个按关卡顺序串起来         本文件 _plan_cycle
  train       培养干员：唤醒（可切号）→ MAA 干员培养        maaplan.run_core

除 signin 外，每个 skill 起跑前都会先过一次环境闸（``envcheck.ensure``）：
模拟器没开就替用户启动，起来才往下走；见 ``_NEEDS_GAME`` 和 envcheck 的
模块注释。它不是 skill，``/api/skill/list`` 里看不到。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time

from . import accounts
from . import atomicio
from . import envcheck
from . import maacore
from . import maaplan
from . import multiproc
from . import resources
from . import settings
from . import stageplan
from . import stagenav
from . import tasks

#: 用户点名的模拟器地址：``{账号文件名: 'emulator-5556'}``，按线程隔离
#: （多开时每个组一条线程，各连各的）。见 :func:`run_batch`。
_ADDR = threading.local()


def _addr_of(file):
    """这个号这次连哪台：本次点名 > 账号绑定 > 空

    绑定（``maa.adbAddress``）是 2026-11-23 加的：以前只有聊天里临时点名这
    一条路，助手忘一次就把两个号挤到同一台模拟器上。现在钉在账号里，任何
    入口（单个 skill / run_steps / 界面按钮）都读同一份。
    """
    a = (getattr(_ADDR, 'map', None) or {}).get(file, '')
    if a:
        return a
    try:
        from . import acctbind
        return acctbind.addr_of(file)
    except Exception:
        return ''


def _set_addr(file, addr):
    """把「解析后实际要连的那台」钉到本线程，run_core 就照它连"""
    if not file or not addr:
        return
    m = dict(getattr(_ADDR, 'map', None) or {})
    if m.get(file) == addr:
        return
    m[file] = addr
    _ADDR.map = m


def device_of(file, maa_dir=None, profile=None):
    """这个号该连哪台模拟器 → ``(地址, 来源, 拦下原因)``

    2026-11-23 用户报「明明指定 5554 挂活动，结果影响 5556 的」，根因是
    「地址对不上就挑一台在线的」这条兜底：档案里写过期的 5554、实际开着
    5556 时，程序会**悄悄**改连 5556，用户看到的就是任务跑去动了另一台。

    所以这里把「能不能自己改主意」定死：

    ==================  ============================================
    地址来源            那台不在线时
    ==================  ============================================
    点名 / 账号绑定      **绝不换成别的**，原样交出这台（交给 envcheck
                        按它的实例序号去启动；能启动就不算错）
     MAA 档案            只有一台在线才顶上（地址过期很常见，无歧义）
     ==================  ============================================

    返回的 ``原因`` 非空且 ``地址`` 为空时，调用方必须停下任务，别再往下跑。
    """
    from . import acctbind
    d = maa_dir if maa_dir is not None else acctbind.dir_of(file)
    prof = profile if profile is not None else (acctbind.profile_of(file) or None)
    try:
        cfg = envcheck.read_config(d or None, prof)
    except Exception:                           # noqa: BLE001
        cfg = {}
    adb = cfg.get('adb') or 'adb'
    devs = envcheck._devices(adb) or {}
    live = sorted(a for a, s in devs.items() if s == 'device')
    pinned = _addr_of(file)
    from_cfg = str(cfg.get('address') or '')
    want = pinned or from_cfg
    src = '指定' if pinned else ('档案' if from_cfg else '')
    if want and devs.get(want) == 'device':
        return want, src, ''
    if pinned:
        # 钉死的这台没在线：**不换台**，原样交出去让 envcheck 去启动它。
        # 「第二个实例没开」和「地址写错」长得一样：前者该自动开，后者会在
        # ensure 里回一句「没在线，现在在线：…」，比这里直接拦下更准。
        return pinned, src, ''
    if not live:
        # 一台都没开：交给 envcheck 按档案里的实例去启动，启动的正是 want
        return '', src, ''
    if len(live) == 1:
        return live[0], '自动', ''
    return '', src, ('档案里写的是「%s」，它不在线；现在有 %d 台在线（%s），'
                     '分不清这个号该用哪台。请先在设置 → 账号里给它指定一台'
                     % (want or '未填', len(live), '、'.join(live)))


def _addr_kw(file):
    """``{'adbAddress': ...}`` —— 用户点名了模拟器才带这个键"""
    a = _addr_of(file)
    return {'adbAddress': a} if a else {}


def _spec_kw(file):
    """跑机 spec 的公共三件套：``profile`` / ``clientType`` / ``adbAddress``

    另外固定带一个 ``accountFile``：``maaplan.resolve_client`` 拿它回查账号的
    ``channelName``。2026-11-23 的教训是**每多一条跑机入口就多一次漏传**——
    ``skill_fight`` 当初只从 :func:`_profile_kw` 里取了 ``profile``，把
    ``clientType`` 丢了，b 服账号就被按官服包启动。现在 spec 里一律带
    ``accountFile``，漏传 clientType 也能兜回来（见 maaplan.resolve_client）。
    """
    out = dict(_profile_kw(file))
    out.update(_addr_kw(file))
    if file:
        out['accountFile'] = file
    return out


def _profile_kw(file):
    """这个账号跑 MaaCore 要带的两件事：``profile`` / ``clientType``

    ``profile``：不点名的话 MaaCore 用的是 MAA 里「当前档案」（``Current``），
    多开时八份档案可能全指向同一台，b 服那份却在另一台，不点名就永远连错
    设备（2026-11-22 用户实测：5556 那组一行日志都没有）。

    ``clientType``：官服 / b 服是两个**不同包名**的客户端。以前这里只给了
    profile，StartUp 一律按 ``Official`` 跑——b 服那台模拟器上 MAA 去找官服
    包/官服登录，直接卡死，用户看到的就是「另一台一点动静都没有」
    （2026-11-22 用户特别提醒「明日方舟启动分官服和 b 服」）。渠道串来自
    账号文件的 ``account.channelName``（``bilibili服``），要用
    :func:`maaplan.client_type_of` 换成 MaaCore 认的 ``Bilibili``。
    """
    kw = {}
    try:
        from . import acctbind
        p = acctbind.profile_of(file)
    except Exception:
        p = ''
    if p:
        kw['profile'] = p
    channel = _client_of(file)
    if channel:
        try:
            from . import maaplan
            kw['clientType'] = maaplan.client_type_of(channel)
        except Exception:
            pass
    return kw


def _strict_addr(file):
    """这个号的模拟器是「指定过的」吗

    绑了档案或用户点了名 → 地址就是硬要求，连不上就报错，不能让 adb 自检
    自动换成第一台在线设备（那样两个组会同时戳同一台，另一台一动不动）。

    只看**地址来源**（点名的地址 / 账号绑的档案），不看 ``_profile_kw`` 的
    整体真值——它现在还带 ``clientType``，拿它判会把「只填了官服/b 服、
    没绑档案」的号也当成硬指定，单号重开模拟器换了端口就再也连不上。
    """
    if _addr_of(file):
        return True
    try:
        from . import acctbind
        return bool(acctbind.profile_of(file))
    except Exception:
        return False


# ---------------------------------------------------------------- 工具

def _default_maa_dir():
    d = settings.load().get('maaDir') or ''
    if not d:
        raise ValueError('还没设置 MAA 目录（设置里先绑定一次 MAA）')
    return d


def _maa_dir_of(file=''):
    """这个账号该用哪个 MAA

    设置 → MAA 路径里每个账号可以绑自己的目录（多开常见：一个 MAA 连雷电、
    另一个连 MuMu）。绑了就用它，没绑才退回全局默认——以前一律拿全局默认，
    多开时所有账号全挤到同一台模拟器上。
    """
    from . import acctbind
    d = ''
    try:
        d = acctbind.dir_of(file)
    except Exception:
        d = ''
    return d or _default_maa_dir()


def _conn_of(file='', maa_dir=None):
    """这个账号的 adb 连接参数（从它自己那份 MAA 的配置档案里抄）

    如果用户在批量任务里点名了模拟器（``run_batch(emulators=...)``），这里
    用点名的那个地址覆盖档案里的 —— 他那八份档案全指向同一台模拟器时，
    只有这样才能真的多开。
    """
    d = maa_dir or _maa_dir_of(file)
    prof = ''
    try:
        from . import acctbind
        prof = acctbind.profile_of(file)
    except Exception:
        prof = ''
    try:
        conn = maaplan._connection(d, prof or None)
    except Exception:
        # 这个账号绑的 MAA 目录没了 / 档案坏了：别让整批任务崩在这里，
        # 给个空地址让它按目录单独成组，日志里自然会说连不上
        conn = {'adb_path': '', 'address': '', 'config': 'General',
                'touch': 'MiniTouch', 'maa_dir': d}
    addr = _addr_of(file)
    if addr:
        conn = dict(conn, address=addr)
    return conn


def _account_file(name):
    """账号名（用户/助手给 file 或昵称）→ 账号文件名

    ``name`` 为空时取**用户此刻在左侧点开的那个账号**（``settings.lastAccount``），
    没有才退回第一个。用户 2026-11-22 的要求：不点名账号时按他正看着的那个
    来，别动不动就问「你说的是哪个号」。
    """
    if name:
        rows = accounts.list_accounts()
        for r in rows:
            if r['file'] == name:
                return name
        low = str(name).lower()
        for r in rows:
            nick = (r.get('nickName') or '').lower()
            if low and low in nick:
                return r['file']
        raise ValueError('找不到账号：%s' % name)
    rows = [c for c in accounts.list_accounts()
            if (c.get('game') or 'arknights') == 'arknights']
    if not rows:
        raise ValueError('左侧还没有账号')
    try:
        last = settings.load().get('lastAccount') or ''
    except Exception:
        last = ''
    if last and any(r['file'] == last for r in rows):
        return last
    return rows[0]['file']


def _account_name_tail(file):
    """账号的切号名（MAA StartUp 切号用的那个）

    规则只有一份，在 ``acctbind.resolve``：**选了配置文件就读那份档案里的
    AccountName**（用户在 MAA 里已经配过切号，不该再手抄），没选 / 手填过
    就用账号自己存的 ``maa.accountName``。给空串就退回 adb 重启那条路，
    调用方负责提示去设置页填。

    用户口径（2026-11-18 起，2026-11-22 放宽）：agent 模式跑的是**临时配置**
    ——StartUp 任务参数只有「开始唤醒 + 切号名」，MaaCore 按参数自己换号，
    **不读也不改用户的 MAA 配置档案**；读档案只发生在「用户指定了这个账号
    用哪份档案」的时候，而且只读一个字段。

    **昵称绝不能拿来顶**：官服切号认的是手机号，拿昵称 MAA 在账号列表里
    翻不到，acctname.check 会当场拒。
    """
    from . import acctbind
    nm, _src = acctbind.resolve(file)
    return nm


def _client_of(file):
    """账号是官服还是 b 服（``官服`` / ``bilibili服``）

    **渠道名在 ``account`` 段里**（``snapshot['account']['channelName']``），
    不在顶层——2026-11-22 实测：老写法读顶层拿到空串，b 服账号被判成官服，
    于是 b 服那台模拟器上 MAA 去启动官服客户端，登录/切号一直失败重试，
    用户看到的就是「另一台没动静」。顶层两个键留着做旧数据兜底。
    """
    try:
        snap = accounts.get_account(file)
        a = snap.get('account') or {}
        a = a if isinstance(a, dict) else {}
        return str(snap.get('clientType') or a.get('clientType')
                   or snap.get('channelName') or a.get('channelName')
                   or '').strip()
    except Exception:
        return ''


# 关卡代号形态：CW-1 / MN-EX-1 / OF-EX1 / 15-3 / TR-1。**这是唯一能被导航
# 直接消化的形态**，其余写法都要先换（见 norm_stage）。EX 与数字之间那道
# 横杠是可选的：火蓝之心 / 喧闹法则写成 OF-EX1、CB-EX1。
_STAGE_CODE_RE = re.compile(r'^(?:\d{1,2}|[A-Za-z][A-Za-z0-9]*)(?:-[A-Za-z]+)?-?\d+')


def norm_stage(raw, log=None):
    """把各种写法统一成**真实关卡代号**，返回 ``(code, 说明)``

    模型经常把「活动 id」当关卡号传下来（2026-11-17 用户实测：导航愚人号时
    传 act1d3d3，goto_stage_list 认不出就掉进「当期活动」分支去点活动大图，
    必然报「没进到活动地图」）。所以入口统一过一遍：

      中文活动名   孤星 / 愚人号        → CW-1 / SV-1
      活动 id      act25side           → CW-1
      代号前缀     CW / MN              → CW-1 / MN-1
      关卡 id      act25side_01        → CW-1
      关卡代号     CW-1 / MN-EX-1      → 原样

    解析不到返回 ``('', 原因)``——调用方要如实报错，别拿原始串去乱点。
    """
    s = str(raw or '').strip()
    if not s:
        return '', '没给关卡或活动名'
    log = log or (lambda *_: None)

    # 已经是标准代号：直接放行（省一次全表扫描，也避免把 MN-EX-1 展开成别的）
    if _STAGE_CODE_RE.match(s) and re.match(r'^[A-Za-z]', s):
        return s.upper(), ''
    if re.match(r'^\d{1,2}-\d+$', s):
        return s, ''

    # 「最新活动 / 当期活动」这类指代：走当期活动表（用户 2026-11-19 要求，
    # 活动一换就让助手直接挂新的，不用他每次都报代号）
    try:
        from . import eventnav
        hit = eventnav.match_name(s)
        if hit:
            log('「%s」→ %s（当期活动）' % (s, hit))
            return hit, ''
    except Exception:
        pass

    try:
        res = resources.resolve(s)
    except Exception:
        res = {}
    rows = res.get('stages') or []
    if rows:
        code = rows[0]['code']
        title = (res.get('title') or '').strip()
        if code.upper() != s.upper():
            log('「%s」→ %s%s' % (s, code, ('（%s）' % title) if title else ''))
        return code, ''

    # 活动 id / zone id 前缀兜底（act25side、act11sre_zone1 这类）
    low = s.lower()
    for st in resources._stages(True):
        if (st['stageId'].lower().startswith(low)
                or st['zoneId'].lower().startswith(low)):
            code = st['code']
            log('「%s」→ %s' % (s, code))
            return code, ''

    names = []
    try:
        acts = resources.activity_list(40)
        # 复刻活动（当期要刷的那期）排前面，别让用户在一堆老活动里找
        acts.sort(key=lambda r: (not r.get('reprint'),))
        for r in acts[:12]:
            if r.get('name'):
                names.append('%s(%s)' % (r['name'], r.get('prefix') or '?'))
    except Exception:
        pass
    return '', ('认不出「%s」是哪个活动/关卡' % s
                + ('；近期活动有：' + '、'.join(names) if names else ''))


# ---------------------------------------------------------------- wakeup

def _remember_tail(file, raw):
    """用户在对话里报了尾号 → 存进账号设置（下次不用再问）

    只写本程序自己的账号 json（``maa.accountName`` + ``accountNameFrom=manual``），
    MAA 那边一个字段都不动。存不进去（文件被占/没权限）不挡主流程。
    """
    if not str(raw or '').strip():
        return ''
    try:
        from . import acctbind
        nm, _why = acctbind.bind(file, raw, _client_of(file))
        return nm
    except Exception:
        return ''


# ---------------------------------------------------------------- skill 注册
# 加一个新 skill 只要三步（2026-11-22 重构，用户要求「后续添加很方便」）：
#
#   1. 写一个函数，第一个参数叫 ``ctx``（:class:`Ctx` 里有账号、连接、Touch）
#      ```python
#      @skill('fishing', '钓鱼：自动打完今天的鱼')
#      def skill_fishing(ctx):
#          t = ctx.touch()          # 已经按这个号绑的 MAA / 模拟器建好
#          ...
#          ctx.log('钓到了')
#          return {'ok': True}
#      ```
#   2. 不用改 ``SKILLS`` 表、不用改 ``_NEEDS_GAME``、不用碰 /api/skill/list
#      —— 装饰器把描述、要不要环境闸、别名都登记进 :data:`REGISTRY`
#   3. 需要在前端/助手暴露时它会自动出现（/api/skill/list 读 SKILLS）
#
# 老签名 ``(params, log, tid=None)`` 继续支持：:func:`_call_skill` 会看第一个
# 参数名决定怎么调，现有 10 个 skill 不需要重写。

class Skill:
    """一个 skill 的声明：名字、一句话描述、要不要先过环境闸、别名"""

    __slots__ = ('name', 'desc', 'fn', 'needs_game', 'aliases')

    def __init__(self, name, desc, fn=None, needs_game=True, aliases=()):
        self.name = name
        self.desc = desc
        self.fn = fn
        self.needs_game = bool(needs_game)
        self.aliases = tuple(aliases or ())


#: 名字 → Skill。别直接改它，用 :func:`skill` 装饰器登记
REGISTRY = {}

#: 中文/口语别名 → 正式名（_norm_steps 用）
ALIASES = {}


def skill(name, desc, needs_game=True, aliases=()):
    """登记一个 skill（装饰器）

    ``needs_game=False``：跑之前不检查模拟器（签到这种走网页的）。
    ``aliases``：助手/步骤里可能出现的口语名，如 ``('战斗', 'fight')``。
    """
    def deco(fn):
        s = Skill(name, desc, fn, needs_game, aliases)
        REGISTRY[name] = s
        for a in s.aliases:
            ALIASES[str(a).lower()] = name
        return fn
    return deco


class Ctx:
    """一个 skill 跑一次需要的上下文

    把以前每个 skill 开头都抄一遍的四行收敛到这里：账号 → MAA 目录 →
    连接参数 → Touch。多开时 ``_ADDR`` 的线程局部地址也在这里生效。
    """

    def __init__(self, params, log, tid=None):
        self.params = params or {}
        self.log = log or (lambda *_: None)
        self.tid = tid
        self.file = _account_file(self.params.get('account') or '')
        self.maa_dir = _maa_dir_of(self.file)
        self.conn = _conn_of(self.file, self.maa_dir)
        self.client = _client_of(self.file)

    def touch(self, **kw):
        """这个号当前该连的那台模拟器（strict：点名过就不许自愈换设备）"""
        return stagenav.Touch(self.conn['adb_path'], self.conn['address'],
                              self.log, package=stagenav.game_package(self.client),
                              strict=_strict_addr(self.file), **kw)

    def spec(self, **kw):
        """拼一份 run_core 的 spec：带上这个号的档案 / 渠道 / 点名的地址"""
        out = {'maaDir': self.maa_dir,
               'accountName': (self.params.get('accountName')
                               or self.params.get('tail')
                               or _account_name_tail(self.file) or '')}
        out.update(_profile_kw(self.file))
        out.update(_addr_kw(self.file))
        out.update(kw)
        return out


def ensure_home(file, log, tid=None, tail='', wake=False):
    """看一眼现在停在哪一页，**能走回主界面就不重启客户端** → ``dict`` / ``None``

    用户 2026-11-26 的口径：「每个单账号任务的运行前检查当前明日方舟界面的
    位置，必须回到明日方舟主页，再开始导航」。以前单号任务默认先跑一遍 MAA
    的「开始唤醒」（StartUp 会把客户端整个重启，冷启动 40~80 秒），连着跑
    几个任务就白等好几遍——用户的原话是「减小重复自动唤醒的时间」。

    三档，越往下越贵：

      1. 已经在主界面 → 什么都不做（一次截图，1 秒内）；
      2. 游戏在跑、但停在关卡列表 / 基建 / 剧情页 / 登录页 → ``reach_home``
         按返回键走回主页（登录页它会点「开始唤醒」，也不重启客户端）；
      3. 游戏没开、或者走不回去 → 抛 ``RuntimeError``，由调用方决定要不要
         真唤醒（``wake=True`` 时这里直接调 :func:`skill_wakeup`）。

    多账号不归它管：切号必须真重启客户端（否则会在上一个号的账号上跑），
    那条路传 ``switch=True`` 给 :func:`skill_wakeup`，到这里之前就被拦掉了。
    """
    file = _account_file(file or '')
    d = _maa_dir_of(file)
    conn = _conn_of(file, d)
    t = stagenav.Touch(conn['adb_path'], conn['address'], log,
                       package=stagenav.game_package(_client_of(file)),
                       strict=_strict_addr(file))
    alive, detail = t.ready()
    if not alive:
        if wake:
            return {'how': 'wakeup', 'detail': detail,
                    **skill_wakeup({'account': file, 'accountName': tail}, log, tid)}
        raise RuntimeError(detail)
    if not t.game_alive(quiet=True):
        if wake:
            r = skill_wakeup({'account': file, 'accountName': tail}, log, tid)
            return dict(r, how='wakeup', detail='客户端没开，已唤醒')
        raise RuntimeError('游戏没在跑（模拟器连着但客户端没开）')
    if stagenav.at_home(t) and not stagenav.on_login_page(t) \
            and not stagenav.in_story_page(t) and not stagenav.in_story_dialog(t):
        return {'how': 'already-home', 'detail': '当前在明日方舟主界面'}
    log('不在主界面，先走回主页（按返回键，不重启客户端）…')
    ok, why = stagenav.reach_home(t, log)
    if ok:
        return {'how': 'reach-home', 'detail': '从其他页面收回主界面'}
    if wake:
        r = skill_wakeup({'account': file, 'accountName': tail}, log, tid)
        return dict(r, how='wakeup', detail='走不回主界面（%s），已重新唤醒' % why)
    raise RuntimeError('回不到主界面：%s' % why)


@skill("wakeup", "唤醒游戏到主界面（可选按尾号切号）", needs_game=True,
       aliases=("唤醒",))
def skill_wakeup(params, log, tid=None):
    """skill 1：唤醒游戏到主界面

    accountName / tail 有值时走 MAA StartUp（能按切号名换账号，官服填手机号
    后 4 位如 5505，也可以给前 3 位 + 后 4 位如 157****3635）；没给就用 adb
    直连重启（快，且登录页/START 页/弹窗都能自己处理——stagenav.restart_app）。

    **有切号名就直接开始唤醒切号**（2026-12-02 用户口径：「用户如果指定了账号，
    单账号、多账号都算，则也需要运行 MAA 的自动唤醒 + 切号名称，进入主页」）。
    界面停在主页**不代表**登的是目标那个号，所以不再「在家就跳过」。

    只有两种情况下才走「先看界面、不重启客户端」（2026-11-26 的老优化）：
    压根没有切号名（不知道怎么切），或者调用方明确说不用切号
    （``switch=false`` / ``noSwitch=true``）——那时按返回键 / ESC 退回主页。
    """
    file = _account_file(params.get('account') or '')
    given = (params.get('accountName') or params.get('tail') or '').strip()
    if given:
        # 用户亲口报的尾号顺手存进设置：下次挂机 / 换 skill 都不用再问
        saved = _remember_tail(file, given)
        if saved:
            log('切号名 %s 已记到这个账号（设置 → MAA 路径）' % saved)
    tail = (given or _account_name_tail(file)).strip()

    # ---- 先看界面再决定要不要真唤醒（2026-11-26 用户口径）----
    # 单账号跑任务时界面很可能本来就在主界面，这时候跑一遍 MAA 的「开始唤醒」
    # 等于白重启一次客户端（40~80 秒）。所以先 `ensure_home`：在家就直接返回，
    # 在别的页面就按返回键走回来，只有游戏没开 / 走不回去才真唤醒。
    #
    # **多账号切号不能走这条捷径**（switch=True）：界面恰好在主界面不代表登的
    # 是目标那个号，跳过 StartUp 会让第二个号在第一个号的账号上跑。
    # 助手在用户亲口说「切到 X 号」时也会带 switch=true。
    must_switch = _flag(params.get('switch')) or _flag(params.get('force'))
    _sw = params.get('switch')
    # 明确说了「不用切号」：switch=false / noSwitch=true。注意「没传」不等于
    # 「传了 false」——`_flag(None)` 也是 False，得先把「没传」排掉。
    no_switch = ((_sw is not None and _sw != '' and not _flag(_sw))
                 or _flag(params.get('noSwitch')))
    if not must_switch and (no_switch or not tail):
        try:
            r = ensure_home(file, log, tid, tail=tail)
        except Exception as e:                  # noqa: BLE001 检查失败就退回老路
            log('界面检查：%s' % e)
            r = None
        if r:
            log('%s，这次不唤醒（省一次客户端重启）' % r.get('detail'))
            tasks.step(tid, 'wake', '唤醒 / 切号', 'skip',
                       '%s（没重启客户端）' % (r.get('detail') or '已在主界面'))
            return {'ok': True, 'how': r['how'], 'account': file,
                    'detail': r.get('detail')}

    if tail:
        # 临时配置：StartUp 任务参数只有「开始唤醒 + 切号名」，MaaCore 按参数
        # 自己换号——不读也不改用户的 MAA 配置档案
        spec = dict({'tasks': ['startup'], 'accountName': tail,
                     'maaDir': _maa_dir_of(file)},
                    **_spec_kw(file))
        log('临时配置唤醒：只跑开始唤醒，切到 %s' % tail)
        maaplan.run_core(spec, tid=tid, timeout=360)
        return {'ok': True, 'how': 'maa-startup', 'account': file}

    d = _maa_dir_of(file)
    conn = _conn_of(file, d)
    client = _client_of(file)
    t = stagenav.Touch(conn['adb_path'], conn['address'], log,
                       package=stagenav.game_package(client),
                       strict=_strict_addr(file))
    alive, detail = t.ready()
    log('adb：%s' % detail)
    if not alive:
        raise RuntimeError(detail)
    log('这个账号没绑定切号名（设置 → MAA 路径里填手机号后 4 位，'
        '或对话里直接告诉我），只能重启当前账号的游戏')
    if stagenav.at_home(t) and not stagenav.on_login_page(t) \
            and not stagenav.in_story_page(t) and not stagenav.in_story_dialog(t):
        log('已经在主界面，不用唤醒')
        tasks.step(tid, 'wake', '唤醒 / 切号', 'skip', '已在主界面')
        return {'ok': True, 'how': 'already-home', 'account': file}
    if not t.restart_app(log):
        raise RuntimeError('唤醒失败：重启后没回到主界面（看日志排查）')
    tasks.step(tid, 'wake', '唤醒 / 切号', 'ok', '重启客户端回主界面')
    return {'ok': True, 'how': 'adb-restart', 'account': file}


# ---------------------------------------------------------------- navigate

def _ensure_game(t, log, tid=None, file='', timeout=90.0, step=3.0):
    """游戏没在跑就**自己开始唤醒**，不是干等

    用户 2026-11-25 的现场：adb 已经就绪（`adb: adb 正常（emulator-5554）`），
    后面只剩一排「adb 返回 1：」和「游戏还没起来，等一会儿（最多 90 秒）…」，
    MAA 的自动唤醒一直没动 —— 那九十秒纯粹是白等，用户直接问「adb 正常后
    就应该启动 maa 的自动唤醒了，而不是干等」。

    现在的顺序：查一次进程（安静模式，别每三秒刷一行 adb 报错）→ 不在就调
    :func:`skill_wakeup`（有切号名走 MAA 开始唤醒，没有就重启客户端）→ 唤醒
    回来还没起，再给 ``timeout`` 秒宽限 → 真不行才报错。
    """
    if t.game_alive(quiet=True):
        return True
    log('游戏没在跑，开始唤醒（MAA 自动唤醒，不干等）…')
    try:
        r = skill_wakeup({'account': file}, log, tid)
        how = r.get('how') if isinstance(r, dict) else ''
        log('唤醒这一步回来了（%s）' % (how or 'ok'))
    except Exception as e:
        # 唤醒失败不等于没救：有时候 MAA 报错但客户端其实已经被拉起来了，
        # 下面照样看进程。真起不来才由调用方报错。
        log('自动唤醒没成功：%s（继续看客户端起没起）' % e)
    if t.game_alive(quiet=True):
        log('游戏已经起来了')
        return True
    log('客户端还没起来，再等一会儿（最多 %d 秒）…' % int(timeout))
    t0 = time.time()
    while time.time() - t0 < timeout:
        time.sleep(step)
        if t.game_alive(quiet=True):
            log('游戏起来了（等了 %d 秒）' % int(time.time() - t0))
            return True
    return False


@skill("navigate", "从主界面导航到指定活动", needs_game=True,
       aliases=("导航",))
def skill_navigate(params, log, tid=None):
    """skill 2/3：从主界面导航到活动（老活动走曲谱，当期走区域列表）

    stage 支持任意写法：关卡号（MN-1 / MN-EX-1）、中文活动名（孤星 / 愚人号）、
    活动 id（act25side）、代号前缀（CW）。**一律先 norm_stage 换成真实关卡代号
    再导航**，否则活动 id 会被当成当期活动去点大图（用户 2026-11-17 实测）。

    ``difficulty``（主线 9~14 章）：导航到位后顺手把作战环境切过去。以前只能
    另调 skill_difficulty，助手十次有八次忘了切（用户 2026-11-25 报「再让他
    导航，他没切磨难」），走这条路一次就能到「第 13 章磨难险地的关卡列表」。
    """
    raw = (params.get('stage') or params.get('activity')
           or params.get('keyword') or '').strip()
    if not raw:
        raise ValueError('缺 stage（要导航到哪个活动/关卡，中文名也行）')
    stage, why = norm_stage(raw, log)
    if not stage:
        raise ValueError(why)
    file = _account_file(params.get('account') or '')
    d = _maa_dir_of(file)
    conn = _conn_of(file, d)
    client = _client_of(file)
    t = stagenav.Touch(conn['adb_path'], conn['address'], log,
                       package=stagenav.game_package(client),
                       strict=_strict_addr(file))
    alive, detail = t.ready()
    log('adb：%s' % detail)
    if not alive:
        raise RuntimeError(detail)
    # 游戏没开的时候别硬导航：getop 判据全 False，恢复循环会白转一分钟再报
    # 「回不到主界面」，看着像导航坏了。**先自己唤醒**（不干等），真起不来再
    # 说清楚下一步该做什么。
    if not _ensure_game(t, log, tid, file):
        raise RuntimeError('游戏没在跑，自动唤醒也没起来（看上面的唤醒日志）——'
                           '手动开一下客户端或检查模拟器，再让我导航')
    # 链路图：导航是最容易「点半天点不到位」的一步，成败都要留在图上
    _nkey = 'nav:%s' % str(stage).upper()
    tasks.step(tid, _nkey, '导航 · %s' % stage, 'run')
    ok, why = stagenav.goto_stage_list(t, stage, log)
    tasks.step(tid, _nkey, None, 'ok' if ok else 'fail',
               '' if ok else str(why or '导航没到位')[:60])
    if not ok:
        raise RuntimeError('导航失败：%s' % why)
    out = {'ok': True, 'stage': stage, 'input': raw, 'why': why}

    # 主线 9~14 章：导航到位后顺手切档（一次调用搞定，省得助手忘了另调一个）
    raw_mode = str(params.get('difficulty') or params.get('mode')
                   or params.get('env') or '').strip()
    if not raw_mode:
        return out
    from . import mainnav
    key = mainnav.norm_mode(raw_mode)
    if not key:
        raise ValueError('难度只认 剧情 / 标准 / 磨难（收到「%s」）' % raw_mode)
    ep = mainnav.episode_of(stage)
    if ep is None:
        raise ValueError('「%s」不是主线关卡，没有作战环境可切' % stage)
    if not mainnav.modes_of(ep):
        log('第 %02d 章只有普通 / 突袭，没有作战环境，difficulty 忽略' % ep)
        out['modeNote'] = '第 %02d 章没有作战环境（只有 9~14 章有）' % ep
        return out
    ok, why = mainnav.set_mode(t, key, log)
    if not ok:
        raise RuntimeError('导航到位了，但作战环境没切成：%s' % why)
    out['difficulty'] = key
    out['mode'] = mainnav.MODES[key]
    return out


@skill("difficulty", "切换主线 9~14 章的作战环境（剧情 / 标准 / 磨难）",
       needs_game=True, aliases=("难度", "作战环境", "切换难度"))
def skill_difficulty(params, log, tid=None):
    """skill：把主线某一章的作战环境切到指定档

    只有 **第 9~14 章**有这条栏（用户 2026-11-24 说的）：
    第 9 章两档（剧情体验 / 标准实战），第 10~14 章三档（多一档磨难险地）；
    0~8 和 15~17 章只有普通 / 突袭，调它会直接报错，别乱点。

    参数：``difficulty``（剧情 / 标准 / 磨难，也认 story / normal / hard）、
    ``stage``（可选：先导航到这一关所在的章节列表再切；不给就假设界面已经
    停在目标章节的关卡列表上）、``account``。
    """
    from . import mainnav
    raw = (params.get('difficulty') or params.get('mode')
           or params.get('env') or params.get('keyword') or '').strip()
    key = mainnav.norm_mode(raw)
    if not raw:
        raise ValueError('缺 difficulty（要切到哪一档：剧情 / 标准 / 磨难）')
    if not key:
        raise ValueError('难度只认 剧情 / 标准 / 磨难（收到「%s」）' % raw)
    file = _account_file(params.get('account') or '')
    d = _maa_dir_of(file)
    conn = _conn_of(file, d)
    t = stagenav.Touch(conn['adb_path'], conn['address'], log,
                       package=stagenav.game_package(_client_of(file)),
                       strict=_strict_addr(file))
    alive, detail = t.ready()
    if not alive:
        raise RuntimeError(detail)
    if not _ensure_game(t, log, tid, file):
        raise RuntimeError('游戏没在跑，自动唤醒也没起来——先手动开一下客户端再切难度')
    stage = ''
    raw_stage = (params.get('stage') or '').strip()
    if raw_stage:
        code, why = norm_stage(raw_stage, log)
        if not code:
            raise ValueError(why)
        ep0 = mainnav.episode_of(code)
        if ep0 is None:
            raise ValueError('「%s」不是主线关卡；作战环境只在主线 9~14 章有'
                             % raw_stage)
        if not mainnav.modes_of(ep0):
            raise ValueError('第 %02d 章没有作战环境（只有主线 9~14 章有），'
                             '这几关只有普通 / 突袭之分' % ep0)
        ok, why = stagenav.goto_stage_list(t, code, log)
        if not ok:
            raise RuntimeError('导航失败：%s' % why)
        stage = code
    ok, why = mainnav.set_mode(t, key, log)
    if not ok:
        raise RuntimeError(why)
    return {'ok': True, 'difficulty': key, 'label': mainnav.MODES[key],
            'stage': stage, 'why': why}


# ---------------------------------------------------------------- fight

#: 作战环境 key → 作业站/资源包里的 difficulty 字段
DIFF_OF_MODE = {'story': 'easy', 'normal': 'normal', 'hard': 'tough'}
_DIFF_CN = {'easy': '剧情体验', 'normal': '标准实战', 'tough': '磨难险地'}

#: 反过来：资源包的 difficulty → 作战环境 key
MODE_OF_DIFF = {v: k for k, v in DIFF_OF_MODE.items()}
#: 难易排序（拿更难的那档顶替才算安全）
_DIFF_LVL = {'easy': 0, 'normal': 1, 'tough': 2}


def _diff_of(row):
    """作业站一行 → 它的 difficulty（easy / normal / tough / ''）"""
    return str(((row or {}).get('stage') or {}).get('difficulty') or '')

_VARIANT_ALIASES = {
    'raid': 'raid', '突袭': 'raid', 'only': 'raid', 'onlyraid': 'raid',
    'normal': 'normal', '普通': 'normal',
    'both': 'both', 'all': 'both', '都要': 'both', 'allraid': 'both',
}


def _parse_stages(raw):
    """stages 支持逐关指定难度：``'SV-EX-1'`` / ``'SV-EX-1@raid'`` /
    ``'SV-EX-1@both'`` / ``{'stage': 'SV-EX-1', 'raid': 'both'}``

    返回 ``(codes, wants)``；wants 只收明确标注过的关卡（大写代号 → 难度），
    没标注的走全局 ``raid`` 参数。用户 2026-11-19 明确要求的用法：同一个
    计划里「EX-1~5 只打突袭、EX-6/7 普通+突袭」，没有逐关标注就做不到。
    """
    codes, wants = [], {}
    for it in raw or []:
        if isinstance(it, dict):
            code = str(it.get('stage') or it.get('code')
                       or it.get('name') or '').strip()
            w = it.get('raid', it.get('variant'))
            if isinstance(w, bool):
                w = 'both' if w else 'normal'
        else:
            code = str(it or '').strip()
            w = None
            if '@' in code:
                code, w = code.rsplit('@', 1)
                code, w = code.strip(), w.strip().lower()
        if not code:
            continue
        codes.append(code)
        key = _VARIANT_ALIASES.get(w) if w else None
        if key:
            wants[code.upper()] = key
    return codes, wants


def _select_ops(stages, file, log, raid='auto', wants=None, fixed=None,
                depth=3, strict=False, prereq=None, diff=''):
    """挑选每关要用的作业 → ``(picks, pool)``

    ``picks`` 是首轮要排的 ``[{'copilotId','stageCode','variant'}]``；
    ``pool`` 是同一关同一档的**备选作业** ``{'SV-EX-1@raid': [41623, 41624]}``，
    给 ``maaplan.run_core`` 在翻车后换一份重挂用（2026-11-19 用户需求 3：
    「某关战斗失败了，换其他作业自动挂这关」）。

    ``depth`` 是每关备选几份（默认 3：首轮 + 两轮重挂）；
    ``strict=True`` 时只排指定档位（``wants`` 里写 normal 就不拿突袭作业顶），
    扫图 skill 用它保证「普通段只打普通、突袭段只打突袭」。

    mode=copy：把关卡代号列表变成 MaaCore 的 copilotList

    每个 stage 按代号搜作业站，挑**这号能抄的**那份下载落盘（prepare_copilot）。
    以前直接拿 ``ops[0]``——那是按评分排的，不管练度，于是经常挑到「缺三个
    干员」的作业，MAA 编队阶段就失败，用户只看到「跑了 8 分钟 0/1」。
    现在优先 ready（可直接抄）→ borrow（借一人）→ 其它，并如实告警。

    **默认每关只排真正要打的那一档**：

    - ``raid='auto'``（默认）：活动 **EX / S 关排普通+突袭**（2026-12-10 用户
      口径：这两档突袭必打，首通奖励都在突袭那档，漏了白丢）；其余关卡只排
      普通。突袭本来要先通关普通才解锁，所以 both 的顺序一定是普通在前。
    - ``raid='both'`` → 所有关都普通 + 突袭两条。
    - ``raid=False`` / ``'normal'`` → 只排普通（用户明说普通 / 刷材料）。
      说了普通就绝不能升成突袭（2026-11-23 事故：说「普通 1 到 5」实际全排了突袭）。
    - ``raid='raid'`` → 只排突袭。
    - 单关可以用 ``stages=['SV-EX-1@raid', 'SV-EX-6@both']`` 覆盖全局（见
      ``_parse_stages``）。

    主线「磨难 / 险地」不是突袭（用户 2026-11-19 明确），它们是独立关卡 id，
    各排一条、不展开。

    ``diff`` 是主线第 9~14 章的**作战环境**（``easy`` 剧情 / ``normal`` 标准 /
    ``tough`` 磨难）。作业站把这三档当成同一代号的三行，以前只挑「第一行
    非突袭」，结果点了「标准」却拿磨难那份作业去抄（2026-11-24 实测：
    12-2 排在第一位的就是 tough_12-01）。给了 ``diff`` 就只认这一档；
    这一档没有作业时如实报警，不悄悄换档。

    没有 copilotList 的 spec 里 Copilot 任务会被 core_tasks 直接 continue——
    队列就只剩强制补的 StartUp，noNav 一摘就「没有可执行的任务」
    （2026-11-17 用户实测：直跑模式报 ValueError）。
    """
    from . import copilot
    snap = None
    try:
        snap = accounts.get_account(file)
    except Exception:
        pass
    band = {'ready': 0, 'borrow': 1, 'train': 2, 'blocked': 3}
    if isinstance(raid, bool):
        gw = 'both' if raid else 'normal'
    else:
        # ``auto``（没指定）先按普通，活动 EX / S 关在循环里再升成 both
        # （2026-12-10：这两档突袭必打）。其余关卡保持「只打普通」——
        # 2026-11-23 事故的教训：用户没明说要突袭就别替所有关都升级。
        gw = {'auto': 'normal', 'raid': 'raid', 'true': 'both', 'both': 'both',
              'normal': 'normal', 'false': 'normal', '0': 'normal',
              'no': 'normal'}.get(str(raid).strip().lower(), 'normal')
    # 没明说难度（'' / None / 'auto'）：下面活动 EX / S 关要升成 both
    auto_mode = str(raid).strip().lower() in ('', 'auto', 'none')
    wants = {str(k).upper(): v for k, v in (wants or {}).items()}
    fixed = {str(k).upper(): int(v) for k, v in (fixed or {}).items() if v}
    prereq = {str(k).upper() for k in (prereq or ()) if k}
    picks, pool = [], {}

    def _ranked(row):
        """这一行里能抄的作业，按「可直接抄 → 借一人 → 练度不足」排好"""
        if not row:
            return []
        cands = sorted(list(row.get('ops') or []),
                       key=lambda o: (band.get(o.get('mode'), 9),
                                      -(o.get('rating') or 0)))
        usable = [o for o in cands if (o.get('mode') or '') != 'blocked']
        return usable or cands

    def _add(st, variant, cands):
        """首轮用 cands[0]，其余存进 pool 当重挂的备选"""
        if not cands:
            return
        key = '%s@%s' % (st.upper(), variant)
        ids = []
        for o in cands[:max(1, depth)]:
            cid = o.get('copilotId')
            if cid and int(cid) not in ids:
                ids.append(int(cid))
        if ids:
            pool[key] = ids
        picks.append({'copilotId': cands[0]['copilotId'], 'stageCode': st,
                      'variant': variant})

    def _note(st, op):
        mode = op.get('mode')
        if mode not in ('ready', 'borrow'):
            log('注意：%s 只搜到「%s」的作业（%s），照排有可能打不过'
                % (st, {'train': '练度不足', 'blocked': '缺干员'}.get(mode, mode),
                   '、'.join((op.get('missing') or []) + (op.get('training') or []))[:40]))

    for st in stages:
        # 用户点名「用 41624 那份」：直接钉住作业 id，不再去作业站重挑。
        # 以前没有这个入口，助手嘴上说换了、实际每次重新搜索都搜回同一份
        # （2026-11-19 02:59 用户：「切换作业它并没有成功，而是反复用这个」）。
        cid = fixed.get(st.upper())
        if cid:
            w = wants.get(st.upper()) or gw
            if w == 'both':
                _add(st, 'normal', [{'copilotId': cid, 'mode': 'ready'}])
                _add(st, 'raid', [{'copilotId': cid, 'mode': 'ready'}])
                log('%s：按指定作业 #%s 打普通 + 突袭' % (st, cid))
            else:
                _add(st, 'raid' if w == 'raid' else 'normal',
                     [{'copilotId': cid, 'mode': 'ready'}])
                log('%s：按指定作业 #%s 打%s'
                    % (st, cid, '突袭' if w == 'raid' else '普通'))
            continue
        try:
            res = copilot.search(st, snap or {}, pages=1, limit=6)
        except Exception as e:                  # noqa: BLE001 一关搜不到别拖垮整批
            log('跳过 %s：搜作业失败（%s）' % (st, type(e).__name__))
            continue
        packeds = [p for p in (res.get('stages') or [])
                   if ((p.get('stage') or {}).get('code') or '').upper()
                   == st.upper()]
        if not packeds:
            packeds = [p for p in (res.get('stages') or []) if p.get('ops')]
        plain = [p for p in packeds
                 if (p.get('stage') or {}).get('variant') != 'raid']
        # 先只看「确实带了作业」的行：同一档可能有好几行，第一行 0 份作业
        # 会被判成「这关没作业」直接跳过（12-2 的标准档就是 0 份）。
        withops = [p for p in plain if p.get('ops')]
        if withops:
            plain = withops
        if diff and plain:
            lvl = _DIFF_LVL.get(diff, 1)
            same = [p for p in plain if _diff_of(p) == diff]
            if same:
                plain = same
            else:
                # 没有这一档的作业：优先拿**更难**的那档顶上（磨难作业的编队
                # 拿去打标准基本能过；反过来拿标准作业打磨难一定翻车），
                # 再不行就拿路上有的，日志里点名用的是哪一档。
                harder = [p for p in plain
                          if _DIFF_LVL.get(_diff_of(p), 1) > lvl]
                pool2 = harder or plain
                got = _diff_of(pool2[0])
                if got and got != diff:
                    log('%s：作业站没有「%s」这档的作业，先拿「%s」那份顶上'
                        % (st, _DIFF_CN.get(diff, diff),
                           _DIFF_CN.get(got, got)))
                plain = pool2
        normal_row = plain[0] if plain else None
        raid_row = next((p for p in packeds
                         if (p.get('stage') or {}).get('variant') == 'raid'), None)
        n_cands = _ranked(normal_row)
        r_cands = _ranked(raid_row)
        n_op = n_cands[0] if n_cands else None
        r_op = r_cands[0] if r_cands else None
        if not (n_op or r_op):
            # 作业站没有这关的作业（或被黑名单滤空）：跳过它比整批报错好，
            # 别的关照打；最后一份都没有才报错
            log('跳过 %s：没搜到能用的作业（可换 mode=fight 纯刷关）' % st)
            continue

        # 磨难 / 险地 / 简单是主线自己的难度（独立关卡 id），不展开成两条
        st_info = (raid_row or normal_row or {}).get('stage') or {}
        mainline = st_info.get('difficulty') in ('easy', 'tough', 'risky')
        want = wants.get(st.upper()) or gw
        # 2026-12-10 用户口径：**新活动的 EX / S 关突袭是必打的**（首通奖励
        # 都在突袭那档），所以没明说难度（raid='auto'）时这两档排「普通+突袭」，
        # 不再只排普通。用户明说「普通」（raid='normal'）仍然只排普通——
        # 2026-11-23 事故的教训不变：说了普通就绝不能升成突袭。
        if (want == 'normal' and auto_mode
                and stageplan.kind_of(st) in ('ex', 's')):
            want = 'both'
        # 补进来的前置关只为「打通解锁下一关」，打突袭是白白多烧一倍理智
        # （2026-11-19 用户实测：只点了 S-3/S-4，S-1、S-2 也按突袭打了一遍）
        if st.upper() in prereq and st.upper() not in wants:
            want = 'normal'
            log('%s 是补的前置关，只打普通（打通就解锁）' % st)
        if mainline:
            want = 'normal'
        # 「这关的突袭作业到底有没有」和「抄不抄得动」是两件事：
        # 2026-11-19 用户实测「不会选突袭」——突袭作业练度要求比普通高，被判
        # 「缺干员」后程序自己默默改打普通，用户看到的就是「我要突袭它打普通」。
        # 现在只要**有**突袭作业就照排（`_note` 会如实告警），不偷偷降级；
        # 真要降级是「这关压根没有突袭作业」。
        has_raid = r_op is not None
        raid_ok = (has_raid
                   and (r_op.get('mode') or 'blocked') in ('ready', 'borrow',
                                                           'unknown'))

        def _alt(n):
            return '（另有 %d 份备选，翻车会自动换）' % (n - 1) if n > 1 else ''

        if want == 'raid':
            if has_raid:
                _note(st, r_op)
                log('%s：只打突袭（作业 #%s《%s》）%s'
                    % (st, r_op.get('copilotId'),
                       (r_op.get('title') or '')[:30], _alt(min(len(r_cands), depth))))
                _add(st, 'raid', r_cands)
                continue
            if n_op is None:
                log('跳过 %s：这关没有突袭作业，也没有普通版' % st)
                continue
            if strict:
                log('跳过 %s：这关没有突袭作业（这一轮只要突袭）' % st)
                continue
            log('%s：作业站这关没有突袭作业，只打普通' % st)
        elif want == 'both':
            if has_raid and n_op is not None:
                log('%s：普通 + 突袭（作业 #%s → #%s）'
                    % (st, n_op.get('copilotId'), r_op.get('copilotId')))
                _note(st, n_op)
                _add(st, 'normal', n_cands)
                _note(st, r_op)
                _add(st, 'raid', r_cands)
                continue
            if has_raid and n_op is None:
                _note(st, r_op)
                log('%s：只打突袭（没有普通版作业）%s'
                    % (st, _alt(min(len(r_cands), depth))))
                _add(st, 'raid', r_cands)
                continue
            if n_op is None:
                log('跳过 %s：这轮要普通+突袭，但两份都没有' % st)
                continue
            if strict:
                log('跳过 %s：这关没有突袭作业（这一轮只要突袭）' % st)
                continue
            log('%s：作业站这关没有突袭作业，只排普通' % st)
        # 走到这里就是「打普通」
        if n_op is None:
            # ``want == 'normal'`` 也当 strict：用户要的是普通，拿突袭作业顶上
            # 等于**偷偷把难度升级成突袭**（MAA 会去点「切换突袭难度」）。这正是
            # 2026-11-23 用户投诉的那类事，宁可跳过并说明，也不能打错档。
            if strict or want == 'normal':
                log('跳过 %s：作业站没有这关的普通作业（真要打突袭就说「打突袭」）'
                    % st)
                continue
            _note(st, r_op)
            log('%s：没有普通版作业，改用突袭作业 #%s《%s》'
                % (st, r_op.get('copilotId'), (r_op.get('title') or '')[:30]))
            _add(st, 'raid', r_cands)
            continue
        _note(st, n_op)
        log('%s：用作业 #%s《%s》%s'
            % (st, n_op.get('copilotId'), (n_op.get('title') or '')[:36],
               _alt(min(len(n_cands), depth))))
        _add(st, 'normal', n_cands)
    if not picks:
        raise ValueError('这几关一份能用的作业都没搜到（换 mode=fight 纯刷关，'
                         '或自己去作业站挑一份）')
    return picks, pool


def _pad_chain(stages, mode, log):
    """整图活动补解锁链 → ``(活动前缀, 补进来的关)``

    DS 的关卡散在活动地图上（「美梦时间」的珍珠链），MAA 的 Copilot 认得地图
    上的关卡标签，所以整包交给它比我们一关一关点稳得多。但**作业集必须从
    TR-1 开始**：TR-1 不打掉，DS-1 在地图上还是灰的，MAA 的第一行就导航失败、
    整条任务链报错（用户 2026-12-02 原话：「如果没有 DS-TR-1，MAA 的这个作业
    集会报错」）。

    用户说「挂 DS-1 到 8」时不会提 TR-1，所以这里替他补上，并在日志里说明为
    什么多了一关。已有就不重复补；``mode='fight'``（纯刷理智，没有作业集）
    和 OS 那种只把 S 关浮在图上、其余关照常在列表里的活动都不补。

    **只在点名的关里有基础区（珍珠链）的关时才补**（2026-12-09 用户报「让它
    打 EX 关卡，他死都要加上 TR-1，打完 TR-1 就去切号了」）：TR-1 解锁的是
    基础区那串珍珠，EX / S 在活动主页另一个分区，通没通 TR-1 跟它们没关系。
    之前无条件补，用户只点 EX-1~8 也会先排一条 TR-1，白烧 9 理智、还多切一次
    分区；TR-1 打完那一段结束，看着就像「打完 TR-1 就切号」。
    """
    if mode != 'copy' or not stages:
        return '', []
    from . import eventnav
    from . import scatter as _sc
    pre = eventnav.prefix_of(str(stages[0]))
    if not _sc.handoff_of(pre):
        return '', []
    zones = [maaplan.zone_of(str(s)) for s in stages]
    if zones and 'base' not in zones:
        log('%s 点名的关全在 %s 分区，不在珍珠链上：不补解锁链（%s 只解锁'
            '基础区）' % (pre, '/'.join(sorted(set(zones))),
                         '、'.join('%s-%s' % (pre, k) for k in _sc.chain_of(pre))))
        return pre, []
    have = {str(x).upper() for x in stages}
    added = []
    for key in _sc.chain_of(pre):
        code = '%s-%s' % (pre, key)
        if code.upper() in have:
            continue
        stages.insert(0, code)
        have.add(code.upper())
        added.append(code)
    if added:
        log('补解锁链：%s（不打掉它，后面的关在地图上还没解锁，MAA 的作业集'
            '第一行就会报错）' % '、'.join(added))
    log('%s 是整图活动：整包交给 MAA 的作业集，它自己在地图上点关卡' % pre)
    return pre, added


def _copilot_opts(params):
    """抄作业的四个开关：``formation`` / ``support`` / ``sanityPotion`` / ``addTrust``

    两种传法都要认：助手走 ``skill_fight`` 是**扁平传参**（键在顶层），直连 API
    那边可能给 ``copilot`` 子字典。不并的话「用户明确说不要补低信赖干员」传了
    也不生效——和 2026-11-23「说了突袭却排普通」是同一类坑。

    默认值不在这里定（``maaplan._copilot_params`` 兜底为全开）：这里只负责
    「显式传了的要能进去」。
    """
    cop = dict(params.get('copilot') or {})
    for k in ('formation', 'support', 'sanityPotion', 'addTrust'):
        if k in params and k not in cop:
            cop[k] = params[k]
    return cop


def _warn_maa_res(rows, maa_dir, log):
    """挂作业集**之前**提醒：MAA 资源旧版时这几关会被整条拒收

    MaaCore 的 ``CopilotTask::set_params`` 拿作业里的 ``stage_name`` 去
    ``resource/Arknights-Tile-Pos/overview.json`` 查，查不到就整条任务拒收
    （``AppendTask`` 返回 0）。新活动刚放出来的 EX 关、当天加的突袭，MAA 那边
    的 resource 常常还没同步——等到 append 报错再讲，前面的段已经白打了。

    只在**判断得出**缺关时提醒（读不到资源文件就闭嘴，交给 MaaCore 判）；
    不改变排程，用户可能就想先把已有的关跑掉。返回缺的关（便于测试）。
    """
    miss = maaplan._unknown_stages(rows or [], maa_dir)
    if miss:
        log('注意：当前 MAA 资源里没有 %s —— MAA 的 resource 停在旧版（新开的'
            '关卡还没同步进 Arknights-Tile-Pos），MaaCore 会整条拒收这条作业集。'
            '先去 MAA 里把资源更新到最新再挂，否则这几段一定失败；实在要在旧'
            '资源上跑，就把这几关去掉' % '、'.join(miss))
    return miss


def _tidy_stage_list(stages, asked, log):
    """预检后的名单核对：只留「用户点名的关 + 游戏内前置关」

    2026-11-19 用户实测：他说「SV-EX-1 ~ SV-EX-6」，助手排的是
    ``SV-EX-2 ~ SV-EX-7``（跳掉 EX-1 之后又往后补了一关凑数），白烧一整轮
    理智。这里按白名单过滤，名单外的一律剔掉并写日志；用户点名却没排进去的
    （预检判定打不了）也点名说明。

    白名单**先用代号规则自己算**（同活动同分区的序号 ≤ 点名最大序号），再
    并上 ``stageplan.expand`` 的链：资源包里没有当期活动 EX / S 关时 expand
    认不出前置，只靠它会漏。
    """
    asked = [str(s).upper() for s in (asked or []) if s]
    if not asked or not stages:
        return stages
    allow = set(asked)

    def _key(code):
        m = re.match(r'^([A-Za-z][A-Za-z0-9]{0,11})-(EX|HX|MO|S|F)-?(\d{1,2})$',
                     str(code or '').upper())
        return (m.group(1), m.group(2), int(m.group(3))) if m else None

    top = {}
    for a in asked:
        k = _key(a)
        if k:
            top[(k[0], k[1])] = max(top.get((k[0], k[1]), 0), k[2])
    if top:
        for s in stages:
            k = _key(s)
            if k and k[2] <= top.get((k[0], k[1]), 0):
                allow.add(str(s).upper())
    try:
        allow |= {x['code'].upper()
                  for x in stageplan.expand(list(asked), with_prereq=True,
                                            fill_base=True)}
    except Exception:
        pass
    extra = [s for s in stages if str(s).upper() not in allow]
    if extra:
        log('名单核对：%s 不在用户点名的关卡里（也不是前置关），已剔除'
            % '、'.join(str(x) for x in extra))
        stages = [s for s in stages if str(s).upper() in allow]
        if not stages:
            raise ValueError('名单核对后一关都不剩（用户点名的是 %s）'
                             % '、'.join(asked))
    got = {str(x).upper() for x in stages}
    missed = [s for s in asked if s not in got]
    if missed:
        log('名单核对：用户点名的 %s 没在计划里（预检判定打不了，见上面说明）'
            % '、'.join(missed))
    return stages


def _prepare_ops(stages, file, log, raid='auto', wants=None, fixed=None,
                 depth=3, strict=False, prereq=None, diff=''):
    """``_select_ops`` + 落盘 → ``(copilotList, retry, raid_missing)``

    ``retry`` 直接塞进 ``spec['retry']``，run_core 据此在翻车后换作业重挂。
    每关只有一份候选时不给 retry（没得换，省一轮空转）。

    ``raid_missing`` 是「用户点名要突袭、但作业站只有普通」的那几关。以前这种
    降级只写一行日志，助手看不到，就照着用户的说法继续回「打的是突袭」——
    2026-11-23 用户投诉「说突袭、两个号导入的都是普通 EX-8」。现在把它当成
    返回值的一部分，助手必须如实转告。
    """
    picks, pool = _select_ops(stages, file, log, raid=raid, wants=wants,
                              fixed=fixed, depth=depth, strict=strict,
                              prereq=prereq, diff=diff)
    rows = maaplan.prepare_copilot(picks, _maa_dir_of(file), log=log)
    retry = {}
    if any(len(v) > 1 for v in pool.values()):
        retry = {'pool': pool, 'maxRounds': max(2, min(4, depth))}
    # 实际排下去的档位 vs 用户点名要的档位
    asked = {str(k).upper() for k, v in (wants or {}).items()
             if str(v).lower() == 'raid'}
    if str(raid).strip().lower() == 'raid':
        asked |= {str(s).upper() for s in stages}
    got = {str(r.get('stage_name') or '').upper()
           for r in rows if r.get('is_raid')}
    return rows, retry, sorted(a for a in asked if a and a not in got)


@skill("fight", "自动战斗：默认唤醒+切号+导航 → 预检练度/前置 → 编队/借人/"
                 "开打（失败自动换作业）", needs_game=True, aliases=("战斗",))
def skill_fight(params, log, tid=None):
    """skill 5：自动战斗——开打前预检 / 编队 / 借助战 / 吃理智药 / 开打

    stages 是关卡列表；mode：
      copy   按作业站作业逐关抄（缺作业的关报错）
      fight  纯刷关（MAA 自己的编队/理智，不抄作业）
    编队（formation）/ 借助战（support）/ 吃理智药（sanityPotion）默认全开。

    **开打前先预检**（``precheck=True``，默认开，见 stageplan）：把关卡按游戏
    顺序排，再拿作业要求比对账号练度。练度不够 / 缺干员 / 没作业的关卡
    **不排队**，只在日志和返回值里说明原因——用户实测过的坑：练度不够还硬挂
    S1~S4，MAA 跑 8 分钟第一关就过不去。

    **默认不补前置**（``autoPrereq=False``，2026-11-19 用户口径：「我让他挂
    的关卡就是他点名的关」）：要打 S-3 就只排 S-3，不会顺手把 S-1、S-2 也打
    一遍。确实没解锁、要一起补时传 ``autoPrereq=true``（或 'auto' = 只补
    EX/S/MO 的前置）；补进来的前置关**只打普通**（打通就解锁，不打突袭）。

    **默认走「开始唤醒 + 切号 → 导航 → 开打」全套**（2026-12-02 用户口径：
    指定了账号就该走 MAA 的自动唤醒切号回主页）。只有用户明说「不用切号 /
    直接跑 / 我已经在关卡列表」时才直跑：传 ``assumeStageList`` / ``noSwitch``
    / ``noNav``，或 ``wakeup=false``。

    **突袭（raid）**：``raid='auto'``（默认）时活动 **EX / S 关排普通+突袭**
    （2026-12-10 用户口径：这两档突袭必打，首通奖励都在突袭那档），其余关卡
    只打普通；``raid='raid'`` 只打突袭；``raid='both'`` 普通+突袭两条。
    **用户说「普通」就一定是普通**，程序不许替他升级到突袭（2026-11-23 用户
    报障：说「S 关 1 到 5 普通」，实际全排成突袭）。
    单关可以写 ``stages=['SV-EX-1@raid', 'SV-EX-6@both']`` 逐关覆盖。
    主线磨难 / 险地不是突袭，各排一条。
    """
    stages, wants = _parse_stages(params.get('stages'))
    if not stages:
        raise ValueError('缺 stages（要打哪些关）')
    # 链路图第一节点：预检 + 挑作业要跑好几秒到十几秒（要连作业站），不给
    # 个节点用户会以为「点了没反应」（2026-12-12 右栏任务进度）
    tasks.step(tid, 'plan', '排计划（识别关卡 / 预检练度）', 'run')
    # 用户点名某份作业（「用 41624 那份」「换成令的单核」）时钉住作业 id。
    # 以前没有这个入口，助手只能重新搜，排序总是回到同一份（评分最高的），
    # 用户就看到「换作业没生效，还是同一份」。
    fixed = {}
    for it in (params.get('ops') or []):
        if not isinstance(it, dict):
            continue
        code = str(it.get('stage') or it.get('stageCode')
                   or it.get('code') or '').strip()
        try:
            cid = int(it.get('copilotId') or it.get('id') or 0)
        except (TypeError, ValueError):
            cid = 0
        if not (code and cid):
            continue
        fixed[code.upper()] = cid
        w = _VARIANT_ALIASES.get(str(it.get('raid') or it.get('variant')
                                     or '').strip().lower())
        if w:
            wants[code.upper()] = w
        if code.upper() not in {s.upper() for s in stages}:
            stages.append(code)
    file = _account_file(params.get('account') or '')
    mode = (params.get('mode') or 'copy').strip()
    if mode not in ('copy', 'fight'):
        raise ValueError('mode 只能是 copy / fight')
    tail = (params.get('accountName') or params.get('tail')
            or _account_name_tail(file) or '').strip()
    cop = _copilot_opts(params)
    # **默认走「开始唤醒 + 切号 → 导航 → 开打」全套**（2026-12-02 用户口径）：
    # 「用户指定了账号（单账号、多账号都算），也需要运行 MAA 的自动唤醒 + 切号
    # 名称，进入主页；如果用户指定不需要切号，则可以不开启自动唤醒」。
    # 以前这里是「显式传 wakeup 才走全套」，助手忘一次就变成「界面停在哪就在
    # 哪开打」——打到别人号上、或者在地图上瞎点（2026-11-24 / 12-02 都报过）。
    # 这里要分清两件事（2026-12-02 用户口径）：
    #   noSwitch       不用切号 → **不跑 StartUp**，但还是要 ESC 回主页 + 导航
    #   assumeStageList 人已经在关卡列表 → 连导航都不做，原地开打
    # 以前两者混成一个 assume_list，用户说「不用切号」就变成「连导航都不做」，
    # 于是 Copilot 在不知道什么界面上瞎点。
    assume_list = bool(params.get('assumeStageList') or params.get('noNav')
                       or params.get('direct'))
    no_switch = bool(params.get('noSwitch'))
    _wk = params.get('wakeup')
    _off = (_wk is False) or (isinstance(_wk, str)
                              and _wk.strip().lower() in ('false', '0', 'no', 'off'))
    with_nav = not assume_list and not _off

    # ---- 开打前预检：能打哪几关、哪几关打不了、为什么 ----
    # 用户点名的关（预检会往里补前置关，比对时要用原样的这一份）
    asked = [s.upper() for s in stages]
    plan = None
    prereq = set()
    with_pre = False
    if params.get('precheck', True):
        # autoPrereq：**默认「不补」**（2026-11-19 用户实测口径）。
        # 以前默认把前置关一起补进计划，用户只点名 S-3/S-4，结果 S-1、S-2
        # 也从头打了一遍（还按突袭打，白烧一倍理智）。他明确要求「我让他挂
        # 的关卡就是他点名的关」，所以补前置改成显式开关：
        #   'auto'（老行为，S/EX/MO 的前置一起补）/ True 全补 / False 不补
        auto = params.get('autoPrereq', False)
        with_pre = (auto is not False) and (mode == 'copy' or auto is True)
        try:
            plan = stageplan.review(
                stages, file, mode=mode, log=log,
                with_prereq=with_pre, fill_base=auto is True)
        except Exception as e:                  # noqa: BLE001 预检不能拖垮开打
            log('预检没做成（%s），按原计划直接打' % e)
            plan = None
        else:
            stageplan.log_report(plan, log)
            if not plan['playable']:
                # 「缺干员」不等于打不了：MAA 会借助战（support_unit_usage=1），
                # 而作业站最新的作业常常用当期新干员，预检拿它一比就全判缺人，
                # 于是这号明明手动能打，程序却一关都不排（2026-11-19 用户口径：
                # 「我手动跑 MAA 都能正常打」）。只要**全都是缺人**就照排；
                # 练度不足（train）/ 这关没作业 仍然拒绝。
                lack = [b for b in plan['blocked']
                        if '缺' in (b.get('reason') or '')
                        and '练度' not in (b.get('reason') or '')]
                if lack and len(lack) == len(plan['blocked']):
                    log('预检说这几关缺干员（%s），但缺人可以借助战，照排试试'
                        % '、'.join(b['code'] for b in lack))
                    stages = [b['code'] for b in lack]
                else:
                    raise ValueError('这号一关都打不了：\n' + '\n'.join(
                        stageplan.details(plan)) + '\n' + '\n'.join(plan['notes']))
            else:
                stages = plan['playable']
            prereq = {str(i['code']).upper()
                      for i in (plan.get('plan') or []) if i.get('prereq')}
            if prereq:
                log('补前置：%s（只打普通，打通就解锁；不想补就说「只挂我'
                    '点名的关」）' % '、'.join(sorted(prereq)))

    # ---- 关卡名单核对：只能比用户点名的多「前置关」，不能冒出别的编号 ----
    stages = _tidy_stage_list(stages, asked, log)

    # ---- DS 这类「整图活动」：补上解锁链，然后把整包交给 MAA ----
    # 2026-12-02 用户口径（当天下午改过一次，以这版为准）：**不替他点剧情关**，
    # 导航到位就把 TR-1 + 点名的关整包交给 MaaCore 的作业集，MAA 自己在地图上
    # 点关卡（DS-ST-1 没过它也会自己点过去，只是开头可能停一分钟左右，用户
    # 实测后要求「先不帮用户手动点了」）。
    # **作业集必须从 TR-1 开始**：TR-1 不打掉，DS-1 在地图上还是灰的，MAA 的
    # 第一行就导航失败、整条任务链报错（用户原话：「如果没有 DS-TR-1，MAA 的
    # 这个作业集会报错」）。所以用户没点名也补上，并在日志里说明为什么多一关。
    handoff_pre, chain_added = _pad_chain(stages, mode, log)
    if handoff_pre:
        # 作业集按推图顺序排（ST → TR → 普通关 → EX → S）。预检 / 作业站给的
        # 顺序都不可靠：2026-12-02 用户报「过了 TR-1 直接跳 DS-3」，就是预检
        # 排序拿错了同名代号（老活动 act1dp 也有 DS-1/DS-2）。MAA 的多作业链
        # 是按顺序跑的，顺序错了会先点没解锁的关、在那一关反复重试。
        from . import scatter as _sc
        stages = _sc.sort_codes(stages)

    # 没让补前置时提醒一句：EX-3 / S-4 这类在游戏里要先通前面的关，点不开
    # 关卡时用户能对上原因（不自动补，是因为默认「点名的关就是全部」）
    if not with_pre:
        need = [a for a in asked
                if stageplan.kind_of(a) in ('ex', 's', 'mo')
                and not re.search(r'-1$', a)]
        if need:
            log('不补前置：%s 在游戏里要先通同分区前面的关；要一起补就说'
                '「把前置一起补」' % '、'.join(need))

    # ---- 主线 9~14 章的「作战环境」（2026-11-24 用户讲的三档）----
    # 0~8 章只有普通/突袭，导航到位就能开作业集；9~14 章多一层难度，而且三档
    # 是**同一个关卡列表的不同档**（磨难那档是独立关卡 id），界面停在别的档上
    # 打下去就是打错关。所以用户点名了难度就显式切，别指望界面的残留状态。
    story_mode = ''
    try:
        from . import mainnav
        raw_mode = (params.get('difficulty') or params.get('storyMode') or '')
        story_mode = mainnav.norm_mode(raw_mode)
        if str(raw_mode or '').strip() and not story_mode:
            log('认不出难度「%s」（只认 剧情 / 标准 / 磨难），按界面当前档跑'
                % raw_mode)
        if story_mode:
            eps = {mainnav.episode_of(s) for s in stages} - {None}
            good = sorted(e for e in eps if mainnav.modes_of(e))
            if not good:
                log('这几关不在主线 9~14 章，没有作战环境可切，忽略难度「%s」'
                    % raw_mode)
                story_mode = ''
            else:
                log('作战环境：%s（第 %s 章，导航到位后自动切）'
                    % (mainnav.MODES[story_mode],
                       '、'.join('%02d' % e for e in good)))
    except Exception as e:                      # noqa: BLE001 别拖垮开打
        log('难度参数没解析成（%s），按界面当前档跑' % e)
        story_mode = ''

    spec = dict({
        'tasks': ['startup', 'copilot' if mode == 'copy' else 'fight'],
        'stages': stages,
        'accountName': tail,
        'maaDir': _maa_dir_of(file),
        'noNav': not with_nav,
        # 不用切号：StartUp 整个不排（MaaCore 会自己走 NavigateToStage），
        # 但导航照做（上面的 with_nav 还是 True）
        'noStartUp': no_switch and with_nav,
        'storyMode': story_mode,
        'copilot': {
            'formation': cop.get('formation', True),        # 自动编队
            'support': cop.get('support', True),            # 借助战（缺人时借）
            'sanityPotion': cop.get('sanityPotion', True),  # 理智不够吃药
            # 补充低信赖干员：默认开（2026-12-10 用户口径，有用户要靠它刷信赖），
            # 只有用户明确说不要才传 addTrust=false
            'addTrust': cop.get('addTrust', True),
        },
    }, **_spec_kw(file))
    # 显式点名的档案优先于账号绑的那份
    # 2026-11-23 修：以前这里只把 `_profile_kw()['profile']` 抄进来，同一份字典
    # 里的 clientType 被丢掉，于是 b 服账号的 StartUp 永远按 Official 跑——MAA
    # 去启动官服包、在官服账号列表里找 b 服号，用户看到的就是「认成官服了」。
    if params.get('profile'):
        spec['profile'] = params['profile']
    # 抄作业必须有作业文件：按 stages 现搜（预检那轮已经拉过作业站，这里命中
    # 缓存，不再发请求）。**不能拿预检挑好的那一条直接用**——预检每关只挑
    # 一份，而且不看要打普通还是突袭（`@both` 那种要两条），得在这里按变体拆。
    # 不给 copilotList 的话队列里 Copilot 会被 core_tasks 跳过（见
    # _prepare_ops 注释），noNav 模式下直接空队列报错。
    raid_missing = []
    if mode == 'copy':
        if params.get('copilotList'):
            spec['copilotList'] = params['copilotList']
        else:
            # 每关多挑几份备选：翻车时 run_core 会自动换下一份重挂
            # （2026-11-19 需求 3），不用整轮重来、也不重打已成功的关
            spec['copilotList'], retry, raid_missing = _prepare_ops(
                stages, file, log, raid=params.get('raid', 'auto'),
                wants=wants, fixed=fixed,
                depth=int(params.get('swapDepth') or 3),
                prereq=prereq,
                diff=DIFF_OF_MODE.get(story_mode, ''))
            if retry:
                spec['retry'] = retry
            if raid_missing:
                log('这几关要的是突袭，但作业站只有普通版，实际排的是普通：%s'
                    '（要严格只打突袭就传 raid="raid" 并把这几关去掉）'
                    % '、'.join(raid_missing))
    # 直跑（noNav）没有导航那一步，难度就在这儿就地切：调用方说界面已经停在
    # 关卡列表上了，而那条栏只在关卡列表上有。
    if story_mode and not with_nav:
        try:
            conn0 = _conn_of(file, _maa_dir_of(file))
            t0 = stagenav.Touch(conn0['adb_path'], conn0['address'], log,
                                package=stagenav.game_package(_client_of(file)),
                                strict=_strict_addr(file))
            okm, whym = mainnav.set_mode(t0, story_mode, log)
        except Exception as e:                  # noqa: BLE001
            raise RuntimeError('切作战环境出错：%s: %s'
                               % (type(e).__name__, e))
        if not okm:
            raise RuntimeError('作战环境没切过去：%s。界面不在第 9~14 章的关卡'
                               '列表上，就带 wakeup=true 让程序导航过去' % whym)

    log('自动战斗（%s）：%s' % (mode, ' '.join(stages)))

    # 把**实际要打的难度**单独打成一行。用户 2026-11-23 报障：「说普通 1 到 5，
    # 日志里却在打突袭」——那时只有逐关一行「用作业 #xxx（突袭）」，看不出全局
    # 排的是哪一档。这一行是给他的对照锚点。
    if mode == 'copy':
        rows = spec.get('copilotList') or []
        if rows:
            grp = {}
            for r in rows:
                grp.setdefault(bool(r.get('is_raid')), []).append(
                    str(r.get('stage_name') or ''))
            bits = []
            if grp.get(False):
                bits.append('普通 %s' % '、'.join(grp[False]))
            if grp.get(True):
                bits.append('突袭 %s' % '、'.join(grp[True]))
            log('难度：%s（一共 %d 趟）' % (' + '.join(bits), len(rows)))
        # 挂之前就查一遍 MAA 资源：新开的关（活动刚放出来的 EX/突袭）在 MaaCore
        # 那份 ``resource/Arknights-Tile-Pos/overview.json`` 里常常还没有，这时
        # 整条作业集会被**拒收**（asst.log: ``append_task | invalid params``），
        # 表现是前面几段白打、然后直接切号。等 append 报错再说已经晚了（TR-1
        # 那 9 理智已经烧掉了），所以这里提前把风险说清楚，让人先去更新资源。
        # 2026-12-09 用户报的就是这个：MAA 资源停在 12-02，DS-EX-1~8 全被拒。
        _warn_maa_res(rows, spec.get('maaDir') or '', log)
    # 计划定稿：几关、几趟（普通+突袭算两趟）。链路图上的「排计划」到这里收绿，
    # 后面唤醒 / 导航 / 逐关由跑机层打点（见 maaplan._planned_steps）。
    _rows = spec.get('copilotList') or []
    tasks.step(tid, 'plan', None, 'ok',
               '%d 关 / %d 趟' % (len(stages), len(_rows) or len(stages)))
    if with_nav:
        log('带唤醒+导航的全套流程')
    else:
        log('直跑模式：不唤醒不导航，从当前界面直接接手'
            '（要全套流程就说「带唤醒」）')
        tasks.step(tid, 'wake', '唤醒 / 切号', 'skip', '直跑模式，不唤醒')
        tasks.step(tid, 'nav', '导航', 'skip', '直跑模式，界面已在关卡列表')
    if with_nav and no_switch:
        tasks.step(tid, 'wake', '唤醒 / 切号', 'skip', '按用户要求不切号')
    if tail:
        log('切号名：%s' % tail)
    else:
        log('没找到切号名，唤醒不切号（要切号去设置 → MAA 路径里给账号填'
            '手机尾号）')
    # 兜底超时：MAA 卡在编队/加载界面时不会自己停（用户实测挂过 480 分钟），
    # 两小时还没跑完就停下，别让整个任务僵尸化。
    # 散点关卡（OS-S-* 这种浮在活动地图上的按钮）走另一条路：MaaCore 的
    # ClickStageName 是在**关卡列表**里整屏 OCR 找关卡名，这种界面它一个都认
    # 不出（用户 2026-11-23：「MAA 无法识别 S 关卡」）。所以我们自己点到干员
    # 编队页，再一关排一个 Copilot 任务（单作业模式，不做导航）。
    from . import scatter
    # 判据要连「形状」一起看：只查前缀的话，挂 OS-EX-1 也会被认成散点关卡
    # （OS 有 layout）。2026-12-02 起改用 cell_key——DS 的 DS-1 / DS-ST-1
    # 用 cell_index（只认 -S-<数字>）会被判成 0，分派退回 MaaCore，结果就是
    # 在地图上一直找不到关卡、干等到超时（用户报「MAA 作业集卡住」）。
    use_scatter = bool(mode == 'copy' and stages
                       and all(scatter.has(x) and scatter.cell_key(x)
                               for x in stages))
    if use_scatter and handoff_pre:
        # 整图活动（DS）：地图上的关我们一关都点不出来，直接把**整个作业集**
        # 交给 MAA——它自己 NavigateToStage + ClickStageName，认得珍珠链上的
        # 关卡标签。2026-12-02 用户实测：DS-ST-1 没过它也会自己点过去（开头
        # 可能停一分钟左右），所以**不再替他点剧情关**——那套手动过剧情的代码
        # 留着（scatter.run_stories / run_scatter(stories_only=True)），以后
        # 要「先帮我把 ST-1 点过去」直接调，别删。
        # 这里只做两件事：确认作业集里真有解锁链（缺 TR-1 整链会报错），
        # 然后整包扔给 MAA。
        got = {str(x.get('stage_name') or '').upper()
               for x in (spec.get('copilotList') or [])}
        miss = [c for c in chain_added if c.upper() not in got]
        if miss:
            raise ValueError(
                '作业站没有 %s 的作业，这一关不打掉后面的关在地图上还没解锁，'
                'MAA 的作业集会直接报错。请先手动打过它，或换一份带 %s 的作业'
                % ('、'.join(miss), miss[0]))
        log('整图活动：整包交给 MAA 的作业集（多作业模式：%s）'
            % '、'.join(str(x.get('stage_name')) for x in
                        (spec.get('copilotList') or [])))
        # 只补了基础区解锁链的作业集才谈得上「ST-1 没过」（2026-12-09）：
        # 打 EX / S 分区时 _pad_chain 根本不补，这时再提示「开头可能停一分钟」
        # 只会让人以为程序又在往基础区跑。
        if chain_added:
            log('提醒：DS-ST-1 还没过的话，MAA 会自己在剧情上点过去，开头可能停'
                '一分钟左右，别急着停任务')
        r = maaplan.run_core(spec, tid=tid,
                             timeout=params.get('timeout') or 2 * 60 * 60)
    elif use_scatter:
        log('这些是散点关卡（不在关卡列表里），走单作业模式：一关一关点进去打')
        r = maaplan.run_scatter(spec, tid=tid,
                                timeout=params.get('timeout') or 2 * 60 * 60)
    else:
        r = maaplan.run_core(spec, tid=tid,
                             timeout=params.get('timeout') or 2 * 60 * 60)

    # ---- 收尾结算：只说**确定的**事，不猜逐关成败 ----
    # 2026-11-22 用户口径：「不能稳定识别出是否战斗成功……如果判断不出来就把
    # 这个去掉」。MaaCore 在 Copilot 里只报「换了哪份作业」和任务链成败，
    # 没有逐关结果（asst.log 里一条 StageDrops 都没有），所以这里：
    #   · 跑过哪些关 = trail（换作业的真实顺序，可靠）
    #   · 翻车/卡住 = 任务链报错（可靠）
    #   · 成功几关 = 不统计，绝不写「一关都没挂」
    got_bad = (r or {}).get('stages_failed') or []
    swaps = (r or {}).get('swaps') or []
    failed = (r or {}).get('failed_stage') or ''
    trail = [str(x) for x in ((r or {}).get('stage_trail') or [])]
    bad_u = {str(x.get('stage') or '').upper() for x in got_bad}
    trail_u = {x.upper() for x in trail}
    rest = [s for s in stages
            if str(s).upper() not in bad_u | trail_u]
    ok_chain = bool((r or {}).get('ok', True))
    if trail:
        log('跑过的关：%s' % '、'.join(trail))
    if got_bad:
        for x in got_bad:
            log('翻车：%s —— %s'
                % (x.get('stage'), (x.get('why') or 'MAA 没给原因')[:60]))
    if swaps:
        log('这次自动换过 %d 次作业（换哪份都记在上面）' % len(swaps))
    if failed:
        why = stageplan.explain_failure((r or {}).get('failed_why') or '')
        log('卡在 %s：%s' % (failed, why or 'MAA 没给原因，看上面的报错'))
    user_stop = (r or {}).get('paused') == '手动停止'
    if user_stop and rest:
        log('你按了停止，剩下的关没打：%s（说一声「接着挂」就从这些关继续）'
            % '、'.join(rest))
    elif rest and (got_bad or failed):
        log('没打的关：%s（前面卡住了，这些关排不进去）' % '、'.join(rest))
    elif rest and not (r or {}).get('timed_out') and ok_chain:
        log('这些关没见到开打记录，可能被跳过了：%s' % '、'.join(rest))
    elif (r or {}).get('timed_out'):
        log('跑满 %d 分钟还没结束，已停下%s'
            % (int((params.get('timeout') or 2 * 60 * 60) // 60),
               ('；最后一关是 %s' % trail[-1]) if trail else ''))
    if user_stop:
        pass                      # 上面已经说了「你按了停止」，别再说「正常结束」
    elif ok_chain and not got_bad:
        log('本轮任务链正常结束%s'
            % ('；MAA 不提供逐关结果，成功几关不统计' if trail else ''))
    elif not ok_chain:
        log('本轮没正常结束：%s'
            % ((r or {}).get('error') or (r or {}).get('failed_why')
               or '看上面的报错')[:120])
    # 链路图收尾节点：一句话交代这轮到底成没成（右栏最后那个节点）
    if user_stop:
        tasks.step(tid, 'settle', '收尾结算', 'skip',
                   '你按了停止，跑到 %d 关' % len(trail))
    elif ok_chain and not got_bad:
        tasks.step(tid, 'settle', '收尾结算', 'ok', '全部跑完（%d 关）' % len(trail))
    else:
        tasks.step(tid, 'settle', '收尾结算', 'fail',
                   (failed and ('卡在 %s' % failed))
                   or ('翻车 %d 关' % len(got_bad)) or '任务链报错')
    # 实际排下去的难度（逐关）。助手回复里说到难度**只能引用这个**：以前它
    # 照着「EX 关默认突袭」那句描述回话，排进去的却是普通，用户以为是程序坏了。
    diff = {}
    for row in (spec.get('copilotList') or []):
        code = str(row.get('stage_name') or '')
        if not code:
            continue
        one = '突袭' if row.get('is_raid') else '普通'
        if code in diff and diff[code] != one:
            diff[code] = '普通+突袭'
        else:
            diff[code] = one
    return {'ok': ok_chain, 'mode': mode, 'stages': stages,
            'account': file, 'noNav': not with_nav,
            'stopped': bool(user_stop),
            'prereq': sorted(prereq),
            'played': trail, 'failed': failed,
            'failedReason': stageplan.explain_failure((r or {}).get('failed_why') or ''),
            'stagesFailed': [{'stage': x.get('stage'), 'why': x.get('why')}
                             for x in got_bad],
            'swaps': swaps,
            'difficulties': diff,
            'raidMissing': raid_missing,
            'notPlayed': rest,
            'blocked': (plan or {}).get('blocked') or [],
            'precheck': plan,
            'summary': (plan or {}).get('summary') or '',
            'stageNote': 'MAA 只报跑过哪些关和任务链成败，不报逐关成功数。'
                         '回复里说难度只能引用 difficulties 字段；'
                         'raidMissing 非空时必须如实说这几关只有普通作业'}


# ---------------------------------------------------------------- skip_story

@skill("skip_story", "过剧情关卡（ST 关）", needs_game=True)
def skill_skip_story(params, log, tid=None):
    """skill 6：过剧情关卡（mn-st-1 这类 ST 关）

    ST 关没战斗、作业站没作业，MAA 抄作业流程到这里必卡。做法：
      1) 先自己导航到该活动关卡列表（复用 goto_stage_list）；
      2) 让 MAA 的关卡导航/OCR 把 ST 关点开（走一次 fight 单关任务，
         MAA 找不到战斗界面时我们接管）；
      3) 检测到剧情播放页就连续跳幕（stagenav._skip_story_replay），
         跳完 = 该关完成，停掉 MAA。
    """
    stage = (params.get('stage') or '').strip()
    if not stage:
        raise ValueError('缺 stage（要过哪个剧情关）')
    file = _account_file(params.get('account') or '')
    d = _maa_dir_of(file)
    conn = _conn_of(file, d)
    client = _client_of(file)
    tail = (params.get('accountName') or params.get('tail')
            or _account_name_tail(file) or '').strip()

    # 第 2) 步用 MAA 的 fight 单关当「点关探针」：StageNavigation 点进 ST 关
    # 后剧情自动播，MAA 等不到战斗界面会失败——无所谓，剧情已经在播了，
    # 我们的跳幕线程接管（失败驱动的关键：别等 MAA 报错才开始跳）
    probe_done = threading.Event()

    def probe():
        spec = dict({'tasks': ['startup', 'fight'], 'stages': [stage],
                     'accountName': tail, 'maaDir': d},
                    **_spec_kw(file))
        try:
            maaplan.run_core(spec, tid=tid, timeout=900)
        except Exception as e:
            log('MAA 点关结束（%s），跳幕线程接管' % e)
        probe_done.set()

    th = threading.Thread(target=probe, daemon=True)
    th.start()

    # 第 3) 步：等剧情页出现（最多 8 分钟），然后连续跳幕
    t = stagenav.Touch(conn['adb_path'], conn['address'], log,
                       package=stagenav.game_package(client),
                       strict=_strict_addr(file))
    alive, detail = t.ready()
    log('adb：%s' % detail)
    if not alive:
        raise RuntimeError(detail)
    t0 = time.time()
    jumped = False
    while time.time() - t0 < 480:
        time.sleep(3)
        if stagenav.in_story_dialog(t):
            log('检测到剧情播放，连续跳幕…')
            r = stagenav._skip_story_replay(t, log)
            jumped = r != 'stuck'
            if r == 'stuck':
                log('剧情循环重播，跳幕失败——重启回主界面并报失败')
                t.restart_app(log)
            break
        if probe_done.is_set():
            # MAA 那边已经收工还没见剧情页：多半是关卡没点开（未解锁/导航失败）
            log('MAA 已结束但没等到剧情页')
            break
    if not jumped:
        raise RuntimeError('没检测到剧情播放页（关卡可能没点开，或剧情已看完）。'
                           '如果 ST 关有解锁条件没满足，先打前面的主线关再试。')
    return {'ok': True, 'stage': stage, 'account': file}


# ---------------------------------------------------------------- train

# 账号快照里的职业（中文）→ MaaCore 的 battle::Role。
# 带上职业能让 MAA 少翻一遍干员列表（它按职业 tab 过滤后再 OCR 找名字），
# 同名不同职业的干员（无人机 / 召唤物）也不会认错。
_TRAIN_ROLE = {
    '先锋': 'Pioneer', '近卫': 'Warrior', '重装': 'Tank', '狙击': 'Sniper',
    '术师': 'Caster', '医疗': 'Medic', '辅助': 'Support', '特种': 'Special',
}

_CN_NUM = {'零': 0, '一': 1, '二': 2, '两': 2, '三': 3,
           '0': 0, '1': 1, '2': 2, '3': 3}


def _flag(v, default=False):
    """工具参数里的开关 → bool

    助手的模型经常把布尔写成字符串（``"true"`` / ``"0"`` / ``"false"``），
    ``bool("false")`` 是 True，直接当真会「说不切号反而切了」。
    """
    if v is None or v == '':
        return default
    if isinstance(v, str):
        return v.strip().lower() not in ('0', 'false', 'no', 'off', 'none', '不')
    return bool(v)


def _to_int(v):
    """'2' / 'Lv.7' / '精二' / 7 → int；认不出返回 None"""
    if v is None or v == '' or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v)
    s = str(v).strip()
    m = re.search(r'\d+', s)
    if m:
        return int(m.group())
    for k, n in _CN_NUM.items():
        if k in s:
            return n
    return None


def _norm_mastery(v):
    """专精目标 → ``[技1, 技2, 技3]``（0~3，是**绝对等级**不是增量）

    用户/模型给法五花八门，这里统一吃下：
        [0, 3, 0]                        列表（最标准）
        {"2": 3} / {"技能2": 3}           字典：技能号 → 专精等级
        "2:3" / "技能2专精3" / "二技能专三"
    """
    if v is None or v == '' or v == [] or v == {}:
        return None
    arr = [0, 0, 0]
    if isinstance(v, dict):
        for k, lv in v.items():
            i = _to_int(k)
            n = _to_int(lv)
            if not i or i < 1 or i > 3:
                raise ValueError('专精技能号只能 1/2/3（收到 %s）' % k)
            if n is None or n < 0 or n > 3:
                raise ValueError('专精等级只能 0~3（收到 %s）' % lv)
            arr[i - 1] = n
        return arr if any(arr) else None
    if isinstance(v, (list, tuple)):
        for i, lv in enumerate(list(v)[:3]):
            n = _to_int(lv) or 0
            if n < 0 or n > 3:
                raise ValueError('专精等级只能 0~3（收到 %s）' % lv)
            arr[i] = n
        return arr if any(arr) else None
    s = str(v)
    pairs = re.findall(r'([123一二三])\D{0,6}?([0-3零一二三])', s)
    for a, b in pairs:
        arr[_CN_NUM[a] - 1] = _CN_NUM[b]
    if not any(arr):
        raise ValueError('看不懂专精目标「%s」，写成 [0,3,0]（技能2 专三）这种' % v)
    return arr


def _train_rows(params):
    """把入参摊平成 ``[{name, elite, skillLevel, mastery}]``

    支持三种写法：
      operators: [{name, elite, skillLevel, mastery}, …]   ← 标准
      operators: ["泥岩", "银灰"]                          ← 只给名字
      operator: "泥岩" + 顶层 elite/skillLevel/mastery     ← 单个干员简写
    顶层字段会兜底给每个没写目标的干员（同名批量培养时省事）。
    """
    raw = params.get('operators')
    if raw is None:
        raw = params.get('opers')
    if isinstance(raw, str):
        raw = [x for x in re.split(r'[,，、;；\s]+', raw) if x]
    rows = []
    for it in (raw or []):
        rows.append({'name': it} if isinstance(it, str) else dict(it or {}))

    if not rows and params.get('operator'):
        rows = [{'name': params.get('operator')}]

    fallback = {k: params.get(k) for k in
                ('elite', 'skillLevel', 'skill_level', 'mastery', 'skillMastery')
                if params.get(k) not in (None, '')}
    out = []
    for row in rows:
        for k, v in fallback.items():
            if row.get(k) in (None, ''):
                row[k] = v
        name = str(row.get('name') or '').strip()
        if not name:
            continue
        out.append({
            'name': name,
            'elite': row.get('elite'),
            'skillLevel': row.get('skillLevel', row.get('skill_level')),
            'mastery': row.get('mastery', row.get('skill_mastery')),
        })
    return out


def _train_plans(rows, file, log):
    """入参 + 账号练度 → MaaCore 的 plans（只留还没达标的项）

    「导入用户需要培养的练度」实际做的是：拿账号快照对一遍，已经达标的项
    直接从计划里删掉——MAA 会自己在档案页现场识别，但让它跑一遍「已精二
    的干员升精二」纯属浪费时间，日志里还会多一条看不懂的「失败」。
    """
    snap = None
    try:
        snap = accounts.get_account(file)
    except Exception:
        pass
    chars = (snap or {}).get('chars') or []
    out = []
    for row in rows:
        raw_name = str(row.get('name') or '').strip()
        if not raw_name:
            continue
        char = next((c for c in chars
                     if str(c.get('name') or '') == raw_name), None)
        if char is None:
            char = next((c for c in chars
                         if raw_name and raw_name in str(c.get('name') or '')), None)
        if char is None and chars:
            raise ValueError('账号快照里没有「%s」——名字写错了？还是这号没这个干员'
                             '（先在设置里同步一次账号）' % raw_name)
        name = str((char or {}).get('name') or raw_name)
        plan = {'name': name}
        role = _TRAIN_ROLE.get(str((char or {}).get('profession') or '').strip())
        if role:
            plan['role'] = role

        cur_e = int((char or {}).get('elite') or 0)
        cur_sl = int((char or {}).get('skillLevel') or 0)
        cur_m = [int((s or {}).get('mastery') or 0)
                 for s in ((char or {}).get('skills') or [])] + [0, 0, 0]

        elite = _to_int(row.get('elite'))
        if elite:
            if elite not in (1, 2):
                raise ValueError('%s 的精英化目标只能填 1 或 2（0 / 不填 = 不升精英化）'
                                 % name)
            if char and cur_e >= elite:
                log('%s 已经是精%s，跳过精英化'
                    % (name, '二' if elite == 2 else '一'))
            else:
                plan['elite'] = elite

        sl = _to_int(row.get('skillLevel')
                     if row.get('skillLevel') is not None else row.get('skill_level'))
        if sl:
            if sl < 2 or sl > 7:
                raise ValueError('%s 的技能基础等级只能 2~7（MAA 的下限是 2，收到 %s）'
                                 % (name, sl))
            if char and cur_sl >= sl:
                log('%s 技能已经是 %d 级，跳过' % (name, cur_sl))
            else:
                plan['skill_level'] = sl

        arr = _norm_mastery(row.get('mastery')
                            if row.get('mastery') is not None
                            else row.get('skill_mastery'))
        if arr:
            for i in range(3):
                if arr[i] and cur_m[i] >= arr[i]:
                    log('%s 技能%d 已经专%s，跳过' % (name, i + 1, arr[i]))
                    arr[i] = 0
            if any(arr):
                plan['skill_mastery'] = arr

        if len(plan) <= (2 if role else 1):
            log('%s 的目标都已达标，不用培养' % name)
            continue
        out.append(plan)
    return out


def _remain_plans(plans, done):
    """计划 − 已完成 → 还没做完的部分（也用来续跑）"""
    out = []
    for p in plans:
        rec = (done or {}).get(p['name']) or {}
        left = {'name': p['name']}
        if p.get('role'):
            left['role'] = p['role']
        if p.get('elite') and int(rec.get('elite') or 0) < int(p['elite']):
            left['elite'] = int(p['elite'])
        if p.get('skill_level') and int(rec.get('skill_level') or 0) < int(p['skill_level']):
            left['skill_level'] = int(p['skill_level'])
        arr = list(p.get('skill_mastery') or [0, 0, 0]) + [0, 0, 0]
        got = list(rec.get('skill_mastery') or [0, 0, 0]) + [0, 0, 0]
        rem = [0, 0, 0]
        for i in range(3):
            if arr[i] and int(got[i] or 0) < int(arr[i]):
                rem[i] = int(arr[i])
        if any(rem):
            left['skill_mastery'] = rem
        if len(left) > 1:
            out.append(left)
    return out


def _train_plan_path():
    return os.path.join(settings.CONFIG_DIR, 'train-plan.json')


def _load_train_plan():
    """上次没做完的培养计划；没有/坏了都返回 None"""
    p = _train_plan_path()
    try:
        with open(p, encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not (data.get('plans') or []):
        return None
    return data


def _save_train_plan(file, plans):
    """没做完就落盘（材料不足暂停后「继续培养」要用）；做完了删掉"""
    p = _train_plan_path()
    if not plans:
        try:
            os.remove(p)
        except OSError:
            pass
        return
    atomicio.dump_json(p, {
        'account': file,
        'savedAt': time.strftime('%Y-%m-%d %H:%M:%S'),
        'plans': plans,
    })


@skill("train", "培养干员：精英化/技能/专精，材料不足暂停", needs_game=True)
def skill_train(params, log, tid=None):
    """skill 7：培养干员——升精英化 / 技能等级 / 专精（MAA 的 OperProgress）

    流程：开始唤醒（可选，切号可选）→ MAA 干员培养 → 材料不足就暂停

    - ``operators``：``[{name, elite, skillLevel, mastery}, …]``；``mastery``
      是**绝对专精等级**（``[0,3,0]`` = 技能2 专三），也吃 ``"2:3"`` 这种写法
    - 只给 ``name`` 也行（只补专精 / 只升精英化时另传 elite / skillLevel）
    - ``wakeup`` 默认 true；``switchAccount`` 默认「给了切号名才切」，用户说
      不用切号就传 false——StartUp 仍然跑，只是不开切号开关
    - ``resume``：接着上次没做完的做（材料不足暂停后用它）
    """
    saved = None
    if params.get('resume'):
        saved = _load_train_plan()
        if not saved:
            raise ValueError('没有没做完的培养计划（上次的都已经做完了）')
        if not params.get('account') and saved.get('account'):
            params = dict(params, account=saved['account'])
    file = _account_file(params.get('account') or '')
    given = (params.get('accountName') or params.get('tail') or '').strip()
    if given:
        _remember_tail(file, given)   # 用户报了尾号就存进设置，别下次再问
    tail = (given or _account_name_tail(file) or '').strip()
    switch = params.get('switchAccount')
    if switch is None:
        switch = bool(tail)          # 只有显式给了切号名才切号
    switch = bool(switch) and bool(tail)
    wakeup = params.get('wakeup', True)
    if isinstance(wakeup, str):
        wakeup = wakeup.strip().lower() not in ('0', 'false', 'no', 'off')

    rows = saved['plans'] if saved else _train_rows(params)
    if not rows:
        raise ValueError('缺 operators（要培养谁、升到什么程度）')

    # 单账号先看界面（2026-11-26）：已经在主界面就不用跑 StartUp——培养这条路
    # 以前每次都要重启一遍客户端，连跑几个号/几次就是白等。要切号（switch）
    # 或多账号批量（params.switch）时照旧，切号必须真重启。
    if wakeup and not (switch or _flag(params.get('switch'))):
        try:
            r = ensure_home(file, log, tid, tail=tail)
            if r:
                log('%s，跳过开始唤醒' % (r.get('detail') or '界面检查通过'))
                wakeup = False
        except Exception as e:                  # noqa: BLE001
            log('界面检查：%s（照旧走开始唤醒）' % e)
    plans = _train_plans(rows, file, log)
    if not plans:
        _save_train_plan(file, [])
        log('没有需要培养的目标（都已经达标了）')
        return {'ok': True, 'account': file, 'plans': [], 'skipped': True,
                'remaining': []}

    if saved:
        log('续跑上次没做完的计划（%s 保存，%d 名）'
            % (saved.get('savedAt') or '', len(plans)))
    log('培养计划（%d 名）：' % len(plans))
    for p in plans:
        log('  · %s %s' % (p['name'], maaplan.plan_brief(p)))
    if not wakeup:
        log('不唤醒：直接从当前界面进干员列表（游戏得开着）')
    elif switch:
        log('先开始唤醒，切到 %s' % tail)
    else:
        log('先开始唤醒（不切号%s）' % ('；要切号去设置 → MAA 路径里给账号'
            '填手机号后 4 位' if not tail else ''))

    spec = dict({
        'tasks': (['startup', 'operprogress'] if wakeup else ['operprogress']),
        'plans': plans,
        'accountName': tail,
        'switchAccount': switch,
        'noStartUp': not wakeup,
        'maaDir': _maa_dir_of(file),
    }, **_spec_kw(file))
    r = maaplan.run_core(spec, tid=tid,
                         timeout=params.get('timeout') or 3 * 60 * 60)
    done = r.get('trained') or {}
    summary = r.get('trainSummary') or {}
    remaining = _remain_plans(plans, done)
    _save_train_plan(file, remaining)

    if summary:
        log('成绩：成功 %s，失败 %s，跳过 %s'
            % (summary.get('success'), summary.get('failed'),
               summary.get('skipped')))
    if r.get('paused'):
        log('暂停原因：%s%s' % (r['paused'], r.get('pauseDetail') or ''))
    if remaining:
        log('还没做完 %d 项：' % len(remaining))
        for p in remaining:
            log('  · %s %s' % (p['name'], maaplan.plan_brief(p)))
        log('补齐材料后说一声「继续培养」，会接着做这些（不用重新报练度）')
    else:
        log('培养计划全部完成')
    return {'ok': bool(r.get('ok')), 'account': file, 'plans': plans,
            'paused': r.get('paused') or '', 'summary': summary,
            'trained': done, 'remaining': remaining,
            'wakeup': wakeup, 'switchAccount': switch}


# ---------------------------------------------------------------- signin

@skill("signin", "森空岛签到（单号/全部）", needs_game=False)
def skill_signin(params, log, tid=None):
    """skill 4：森空岛签到（file 空 = 全部账号）"""
    from . import signin
    file = (params.get('account') or '').strip()
    res = signin.run(file or '', log=log)
    return {'ok': res.get('counts', {}).get('fail', 0) == 0,
            'counts': res.get('counts', {}), 'day': res.get('day', '')}


# ---------------------------------------------------------------- weekly 编排

def _cycle_sort_key(code):
    """周目排序键：ST-N 最前，然后 TR 教学 → 普通关按号 → EX → S → MO
    （MN-ST-1 < MN-1…7 < MN-ST-2 < MN-8 < MN-EX-1…，正好是用户给的周目顺序；
    S / MO 排在 EX 之后，BB 这种「EX 打完开 S、最后 MO」的活动才不会乱序）"""
    up = (code or '').upper()
    m = re.match(r'^[A-Z0-9]+-ST-(\d+)$', up)
    if m:
        return (0, int(m.group(1)))
    m = re.match(r'^[A-Z0-9]+-TR-?(\d+)$', up)
    if m:
        return (1, 0)
    m = re.match(r'^[A-Z0-9]+-EX-?(\d+)$', up)
    if m:
        return (3, int(m.group(1)))
    m = re.match(r'^[A-Z0-9]+-S-?(\d+)$', up)
    if m:
        return (4, int(m.group(1)))
    m = re.match(r'^[A-Z0-9]+-MO-?(\d+)$', up)
    if m:
        return (5, int(m.group(1)))
    m = re.match(r'^[A-Z0-9]+-(\d+)$', up)
    if m:
        return (2, int(m.group(1)))
    return (6, 0)


def _cycle_rows(prefix):
    """活动全部关卡（含 ST 剧情关）：代号按周目顺序排好

    resolve() 的默认视图不含剧情关（story=True 的 208 条），周目编排必须
    看见 ST 关，所以直接用带剧情关的完整视图按代号前缀取，口径和搜索一致。
    """
    kw = prefix.strip().rstrip('-').lower()
    if not kw:
        raise ValueError('缺活动代号')
    rows, seen = [], set()
    for st in resources._stages(True):
        code = (st.get('code') or '').strip()
        low = code.lower()
        if not low.startswith(kw) or not re.search(r'\d', code):
            continue
        if st.get('difficulty') == 'easy' or code in seen:
            continue
        seen.add(code)
        rows.append({'code': code, 'story': bool(st.get('story'))})
    if not rows:
        raise ValueError('找不到活动关卡：%s（先确认活动代号）' % prefix)
    rows.sort(key=lambda r: _cycle_sort_key(r['code']))
    return rows


@skill("weekly", "周目编排：剧情+战斗按序全自动", needs_game=True)
def skill_weekly(params, log, tid=None):
    """周目编排：唤醒 → （过剧情 → 打一段）× N → 导航 EX → 打 EX

    ST 关自动过剧情，连续的战斗关合并成一次 fight 批次；任何一步失败
    立即停 + 报告卡在哪关，由上层提醒用户。
    """
    prefix = (params.get('stage') or params.get('keyword') or '').strip()
    if not prefix:
        raise ValueError('缺 stage（活动代号，如 MN / TL）')
    file = _account_file(params.get('account') or '')
    rows = _cycle_rows(prefix)
    log('周目计划（%d 关）：%s' % (len(rows), ' '.join(r['code'] for r in rows)))

    done, batch = [], []
    cur_kind = None
    for r in rows:
        if maacore.stop_requested(file):
            log('用户按了停止，周目剩下的关不跑了')
            break
        code, story = r['code'], r['story']
        if story:
            # 冲掉攒着的战斗批次，先过剧情
            if batch:
                _run_fight_batch(batch, params, file, log, done, tid)
                batch = []
            log('—— 过剧情关 %s ——' % code)
            tasks.step(tid, 'story:%s' % code, '过剧情 · %s' % code, 'run')
            try:
                skill_skip_story({'stage': code, 'account': file,
                                  'accountName': params.get('accountName')}, log,
                                 tid=tid)
            except Exception as e:              # noqa: BLE001
                tasks.step(tid, 'story:%s' % code, None, 'fail', str(e)[:60])
                raise
            tasks.step(tid, 'story:%s' % code, None, 'ok')
            done.append(code)
        else:
            # **跨分区必须断批**：基础关和 EX 是两张地图，MAA 的 Copilot 只认
            # 当前地图上的关卡名，中间不重新导航就会「找不到 BB-EX-1」。
            # 以前只按 ST 关断批，活动没有 ST 时整个活动挤成一批，EX 全废。
            k = stageplan.kind_of(code)
            if batch and k != cur_kind:
                _run_fight_batch(batch, params, file, log, done, tid)
                batch = []
            batch.append(code)
            cur_kind = k
    if batch:
        _run_fight_batch(batch, params, file, log, done, tid)
    return {'ok': True, 'stages': done, 'account': file}


def _run_fight_batch(batch, params, file, log, done, tid=None):
    # **周目必须先自己走到位**：老的常驻活动 MAA 资源里没有寻路配置，Copilot
    # 的 ClickStageName 只在「已经在正确分区的地图上」时才 OCR 得到关卡名；
    # 直跑的话 EX / S 批次会一直报「找不到关卡」。所以每个批次开打前导航一次
    # （navigate 内部会连带切分区，见 stagenav.goto_subzone）。
    if params.get('nav', True):
        log('—— 导航到 %s ——' % batch[0])
        try:
            skill_navigate({'stage': batch[0], 'account': file,
                            'accountName': params.get('accountName')}, log,
                           tid=tid)
        except Exception as e:
            raise RuntimeError('周目导航到 %s 失败：%s' % (batch[0], e))
    log('—— 自动战斗 %s ——' % ' '.join(batch))
    r = skill_fight({'stages': batch, 'account': file,
                     'mode': params.get('mode') or 'copy',
                     'noNav': True,          # 导航已经由上面做过
                     'accountName': params.get('accountName')}, log, tid=tid)
    done.extend(r.get('stages') or [])
    # 打不了就停，别把后面的批次继续排下去：周目是按解锁顺序走的，这一关
    # 过不去，后面同活动的 EX / S 全是灰的，排了也是白跑（用户实测 8 分钟
    # 0/1）。原因原样抛给上层，助手要把「哪几关打不了、为什么」讲清楚。
    blocked = r.get('blocked') or []
    if blocked:
        raise RuntimeError('这些关打不了，周目停下：' + '；'.join(
            '%s %s' % (b['code'], b['reason']) for b in blocked))
    if r.get('failed'):
        raise RuntimeError('卡在 %s，后面的关没打（%s）'
                           % (r['failed'], '、'.join(r.get('notPlayed') or []) or '无'))


# ---------------------------------------------------------------- sweep

_SWEEP_TIER_CN = {'base': '普通关', 'ex': 'EX 关', 's': 'S 关',
                  'mo': 'MO 关', 'f': 'F 关'}


def _stage_no(code):
    """``DS-EX-8`` / ``OF-EX1`` → 尾部编号；认不出返回 0（排序用）"""
    m = re.search(r'(\d+)\s*$', str(code or ''))
    return int(m.group(1)) if m else 0


def _sweep_segments(keyword, log, tiers=None, raid='both', s_raid=True,
                    reprint_done=False):
    """活动 → 分段计划：普通关 / EX 普通+突袭 / S 普通+突袭 …

    为什么要分段（用户 2026-11-19 需求 4：「挂完普通导航到突袭，再挂突袭的
    作业集合，再导航到 S，再挂 S 关卡」）：EX 和 S 是活动地图里不同的分区，
    MAA 的 Copilot 只认**当前分区**上的关卡名，中间不重新导航就会「找不到
    关卡」（见 ``_run_fight_batch`` 的注释）。同一段内换难度（普通 ↔ 突袭）
    不用重导航——MaaCore 拿到 ``is_raid=true`` 自己点「切换突袭难度」。

    **2026-12-17 用户口径（修正 2026-12-10 的复刻口径）**：

    - 新活动 / 复刻「去年没打过」：全套——
      · 普通关**含 TR 教学关**（UR-1、UR-TR-1、UR-2~8）；
      · EX 每关普通+突袭；S 每关普通+突袭（``s_raid=True`` 默认，用户明说
        「S 不要突袭 / 只要普通」才传 ``s_raid=False``）。
    - 复刻「去年打过」（``reprint_done=True``）：**普通照打，只省掉重复的
      突袭**——
      · 普通关（**不含 TR 教学关**，去年已过）：UR-1~8 普通；
      · EX 全部普通（UR-EX-1~7 普通）+ **最后一关 EX 普通+突袭**
        （UR-EX-8 普通+突袭）；
      · S 关不排。
      用户明说「只要普通」传 ``raid='normal'`` 时最后一关的突袭也不排；
      明说「只打突袭」（``raid='raid'``）时 EX 整段只排突袭。
      不是复刻活动时忽略这个参数并打一行日志（照新活动全套）。

    ``raid='both'`` 时 EX 不再拆「8 关普通一段 + 8 关突袭一段」，而是**合成
    一段、按关卡交错**（EX-1 普 → EX-1 突 → EX-2 普 …）：两档的编队阵容
    常常一模一样，先全普通再全突袭等于把同一套编队来回重做一遍。
    复刻「去年打过」例外：最后一关单独一段（普通+突袭），前几关只普通。
    """
    from . import eventnav, resources
    res = resources.resolve(keyword)
    stages = [s for s in (res.get('stages') or []) if not s.get('story')]
    if not stages:
        raise ValueError('认不出「%s」有哪些关（说活动名或代号前缀，如 覆潮之下 / SV）'
                         % keyword)
    groups = {}
    for s in stages:
        groups.setdefault(stageplan.kind_of(s.get('code')), []).append(s)
    # 普通关段含 TR 教学关（2026-12-17：没打过的人要清 UR-TR-1；顺序照资源
    # 包的流程顺序，UR-TR-1 落在 UR-1 和 UR-2 之间）
    base_rows = [s for s in stages
                 if stageplan.kind_of(s.get('code')) in ('base', 'tr')]
    title = res.get('title') or keyword

    # ---- 复刻活动判定（两处来源，同一份事实，别在别处再造一个）----
    #   · 导航条目的 ``reprint``（要能挂就必须标导航，主路径）
    #   · ``resources.RERUN_ACTS``（包里没有「是不是复刻」字段，只能按 id 记）
    prefix = eventnav.prefix_of(stages[0].get('code'))
    ent = eventnav.ENTRIES.get(prefix) or {}
    reprint = bool(ent.get('reprint')) or prefix in resources.RERUN_ACTS
    if reprint_done:
        if not reprint:
            log('「%s」不是复刻活动，「去年打过」按不适用处理：照新活动全套排'
                % title)
        else:
            # 去年打过：普通照打（不含 TR 教学关）+ EX 全部普通 + 最后一关
            # EX 普通+突袭；S 关不排（2026-12-17 口径，UR 为例：UR-1~8 普通
            # + UR-EX-1~7 普通 + UR-EX-8 普通+突袭）
            exs = groups.get('ex') or []
            last_ex = (max(exs, key=lambda s: _stage_no(s.get('code')))
                       if exs else None)
            last_up = str((last_ex or {}).get('code') or '').upper()
            out = []
            for k in (tiers or ['base', 'ex', 's']):
                label = _SWEEP_TIER_CN.get(k, k.upper())
                if k == 'base':
                    # 去年打过的人 TR 教学关已经过完，不再排
                    rows = groups.get('base') or []
                    if rows:
                        codes = [s['code'] for s in rows]
                        out.append({'name': label, 'codes': codes,
                                    'nav': codes[0], 'variant': 'normal'})
                elif k == 'ex':
                    if not exs:
                        continue
                    codes = [s['code'] for s in exs]
                    if raid in ('normal', 'raid'):
                        # 用户明说只要普通 / 只要突袭：整段照原话走，别替他加档
                        out.append({'name': label if raid == 'normal'
                                            else label + '·突袭',
                                    'codes': codes, 'nav': codes[0],
                                    'variant': raid})
                        continue
                    others = [s['code'] for s in exs
                              if s['code'].upper() != last_up]
                    if others:
                        out.append({'name': label, 'codes': others,
                                    'nav': others[0], 'variant': 'normal'})
                    if last_ex is not None:
                        out.append({
                            'name': (label + '·末关普通+突袭' if others
                                     else label + '·普通+突袭'),
                            'codes': [last_ex['code']],
                            'nav': last_ex['code'], 'variant': 'both'})
                elif k == 's':
                    if groups.get('s'):
                        log('复刻活动：去年打过，S 关不排（要补请单独点名）')
                else:
                    rows = groups.get(k) or []
                    if rows:
                        codes = [s['code'] for s in rows]
                        out.append({'name': label, 'codes': codes,
                                    'nav': codes[0], 'variant': 'normal'})
            bits = ['普通关（不含 TR 教学关）照打']
            if exs:
                if raid == 'normal':
                    bits.append('EX 只打普通（用户明说要普通，不补突袭）')
                elif raid == 'raid':
                    bits.append('EX 只打突袭（用户原话）')
                else:
                    bits.append('EX 全部普通 + %s 再补突袭' % last_ex['code'])
            if groups.get('s'):
                bits.append('S 关不排')
            log('复刻活动：去年打过 → ' + '；'.join(bits))
            return out, title

    out = []
    for k in (tiers or ['base', 'ex', 's']):
        rows = (base_rows if k == 'base' else groups.get(k)) or []
        if not rows:
            continue
        codes = [s['code'] for s in rows]
        label = _SWEEP_TIER_CN.get(k, k.upper())
        if k == 'ex':
            if raid == 'normal':
                out.append({'name': label, 'codes': codes, 'nav': codes[0],
                            'variant': 'normal'})
            elif raid == 'raid':
                out.append({'name': label + '·突袭', 'codes': codes,
                            'nav': codes[0], 'variant': 'raid'})
            else:
                # 同一关的普通 + 突袭连着打（先普通再突袭）：两档作业阵容
                # 往往一样，``variant='both'`` 让 _select_ops 每关自己排两条。
                out.append({'name': label + '·普通+突袭', 'codes': codes,
                            'nav': codes[0], 'variant': 'both'})
        elif k == 's':
            # 2026-12-10：S 突袭必打（首通奖励在突袭那档）。只有用户明确
            # 不要（s_raid=False）或整轮只要普通（raid='normal'）才不排。
            if s_raid and raid != 'normal':
                variant = 'raid' if raid == 'raid' else 'both'
                name = label + ('·突袭' if variant == 'raid' else '·普通+突袭')
            else:
                variant, name = 'normal', label
            out.append({'name': name, 'codes': codes, 'nav': codes[0],
                        'variant': variant})
        else:
            out.append({'name': label, 'codes': codes, 'nav': codes[0],
                        'variant': 'normal'})
    return out, title

@skill("sweep", "一键扫图：普通→突袭→S 逐段导航挂机（失败自动换作业）",
       needs_game=True, aliases=("扫图",))
def skill_sweep(params, log, tid=None):
    """一键扫图：普通关 → EX（每关普通+突袭连着打）→ S（普通+突袭）

    用户 2026-11-19 的期望 4：「skill 联动可以做到挂完普通导航到突袭，再挂
    突袭的作业集合，再导航到 S，再挂 S 关卡」。三件事这里一起做掉：

    1. **分段**：每段开始前重新导航（EX / S 是不同分区，不导航 MAA 认不出关卡）
    2. **逐段作业池**：每关多挑几份，翻车自动换一份重挂该关，已成功的关不重打
    3. **逐关播报**：``✔ X 战斗成功`` / ``✘ X 翻车：原因``，最后一段结算

    段落可以用 ``tiers`` 挑（base / ex / s / mo / f），``raid`` 控制 EX / S 段：
    ``both``（默认，普通 + 突袭）/ ``raid``（只突袭）/ ``normal``（只普通）。

    **S 段默认也打突袭**（2026-12-10 用户口径：新活动 EX / S 的突袭必打，
    首通奖励都在那档）；只有用户明说「S 不要突袭」才传 ``sRaid=false``。

    **复刻活动**（导航标了 ``reprint``）：用户说去年打过 → 传
    ``reprintDone=true``——普通照打（不含 TR 教学关）+ EX 全部普通 + 最后
    一关 EX 再补突袭（UR：UR-1~8 普通 + UR-EX-1~7 普通 + UR-EX-8 普通+
    突袭；S 不排）；去年没打过 → 不传，和新活动一样全套（含 TR 教学关）。
    """
    raw = (params.get('stage') or params.get('keyword') or '').strip()
    if not raw:
        raise ValueError('缺 stage（活动名或代号前缀，如 覆潮之下 / SV）')
    tasks.step(tid, 'plan', '识别活动 / 分段', 'run')
    file = _account_file(params.get('account') or '')
    d = _maa_dir_of(file)
    tiers = params.get('tiers')
    if isinstance(tiers, str):
        tiers = [x.strip() for x in tiers.replace('，', ',').split(',')
                 if x.strip()]
    segs, title = _sweep_segments(raw, log, tiers=tiers,
                                  raid=str(params.get('raid') or 'both'),
                                  s_raid=_flag(params.get('sRaid'), True),
                                  reprint_done=_flag(params.get('reprintDone')))
    if not segs:
        raise ValueError('「%s」里没有可挂的关卡' % title)
    log('扫图计划（%s）：%d 段' % (title, len(segs)))
    tasks.step(tid, 'plan', '识别活动 / 分段', 'ok',
               '%s · %d 段' % (title, len(segs)))
    for i, seg in enumerate(segs, 1):
        more = (' 等 %d 关' % len(seg['codes']) if len(seg['codes']) > 8 else '')
        log('  %d) %s：%s%s' % (i, seg['name'],
                               '、'.join(seg['codes'][:8]), more))

    tail = (params.get('accountName') or params.get('tail')
            or _account_name_tail(file) or '').strip()
    if params.get('wakeup', True):
        # switch 跟着上层走：多账号批量时这一步必须真切号，不能走「已在
        # 主界面就跳过」的捷径（2026-11-26）
        skill_wakeup({'account': file, 'accountName': tail,
                      'switch': _flag(params.get('switch'))}, log, tid=tid)

    done, bad, all_swaps = [], [], []
    total = params.get('timeout') or 3 * 60 * 60
    for i, seg in enumerate(segs, 1):
        log('=' * 32)
        log('第 %d/%d 段：%s（%d 关）'
            % (i, len(segs), seg['name'], len(seg['codes'])))
        if maacore.stop_requested(file):
            # 用户按了停止：段与段之间必须收手，否则就是「第 1 段停了、
            # 第 2 段又自己开打」（2026-11-24 用户报的现象）
            log('用户按了停止，剩下的 %d 段不跑了' % (len(segs) - i + 1))
            break
        want = {c.upper(): seg['variant'] for c in seg['codes']}
        # 链路图：一段一个节点（段里的关由 run_core 铺在后面）
        skey = 'seg:%d:%s' % (i, seg['name'])
        tasks.step(tid, skey, '第 %d 段 · %s' % (i, seg['name']), 'run',
                   '%d 关' % len(seg['codes']))
        try:
            # 这一段只要这一档：普通段不会拿突袭作业顶，反之亦然
            picks, pool = _select_ops(seg['codes'], file, log, wants=want,
                                      strict=True, depth=3)
        except ValueError as e:
            log('这一段跳过：%s' % e)
            tasks.step(tid, skey, None, 'skip', str(e)[:60])
            continue
        rows = maaplan.prepare_copilot(picks, d, log=log)
        if params.get('nav', True):
            # 段与段之间必须重新导航：EX / S 在活动地图里是不同分区
            try:
                skill_navigate({'stage': seg['nav'], 'account': file,
                                'accountName': tail}, log, tid=tid)
            except Exception as e:
                log('导航没成功（%s），这一段先跳过' % e)
                tasks.step(tid, skey, None, 'skip', '导航没成功，这一段跳过')
                continue
        spec = {'tasks': ['copilot'],
                'copilotList': rows,
                'noNav': True,          # 导航已经由上面做过
                'maaDir': d,
                'accountName': tail,
                'copilot': {'formation': params.get('formation', True),
                            'support': True, 'sanityPotion': True,
                            'addTrust': params.get('addTrust', True)},
                'retry': {'pool': pool, 'maxRounds': 3}}
        # 渠道 / 档案 / 模拟器 / accountFile 一次带全（clientType 由
        # _profile_kw 映射成 Bilibili 这种 MaaCore 认的写法）
        spec.update(_spec_kw(file))
        # 每段分一份时间预算（段数不定，均分最稳；单段至少 10 分钟）
        share = max(600, int(total / max(1, len(segs))))
        try:
            r = maaplan.run_core(spec, tid=tid, timeout=share)
        except Exception as e:
            log('第 %d 段失败：%s: %s' % (i, type(e).__name__, e))
            bad.append({'stage': '、'.join(seg['codes'][:3]) + '…',
                        'why': '%s: %s' % (type(e).__name__, e),
                        'segment': seg['name']})
            tasks.step(tid, skey, None, 'fail', str(e)[:60])
            continue
        # 逐关成败不统计（MAA 在 Copilot 里不报），只收「跑过哪几关」和真失败
        ran = [str(x) for x in (r.get('stage_trail') or [])]
        fail = r.get('stages_failed') or []
        done.extend(ran)
        bad.extend([{'stage': x.get('stage'), 'why': x.get('why'),
                     'segment': seg['name']} for x in fail])
        all_swaps.extend(r.get('swaps') or [])
        log('第 %d 段结束：跑到 %d 关%s'
            % (i, len(ran), ('，翻车 %d 关' % len(fail)) if fail else ''))
        tasks.step(tid, skey, None, 'ok' if not fail else 'fail',
                   '跑到 %d 关%s' % (len(ran),
                                    ('，翻车 %d 关' % len(fail)) if fail else ''))
        if str((r or {}).get('paused') or '') == '手动停止':
            log('已停止（你按了停止），剩下的段不跑了')
            break

    log('=' * 32)
    log('扫图结束：共跑到 %d 关%s'
        % (len(done), ('，翻车 %d 关' % len(bad)) if bad else ''))
    if done:
        log('跑过的关：%s' % '、'.join(done))
    for x in bad:
        log('翻车：%s（%s）—— %s'
            % (x.get('stage'), x.get('segment'),
               (x.get('why') or 'MAA 没给原因')[:50]))
    if all_swaps:
        log('全程自动换过 %d 次作业' % len(all_swaps))
    log('注：MAA 只报「跑到哪一关」和任务链成败，逐关成功数不统计')
    tasks.step(tid, 'settle', '收尾结算',
               'ok' if (done and not bad) else 'fail',
               ('跑到 %d 关' % len(done)) + (('，翻车 %d 关' % len(bad)) if bad else ''))
    return {'ok': bool(done) and not bad, 'title': title,
            'segments': len(segs),
            'stagesRan': done, 'stagesFailed': bad, 'swaps': all_swaps,
            'account': file,
            'stageNote': 'stagesRan 是跑过的关，不代表每关都打赢了'}


# ---------------------------------------------------------------- 小工具（牛杂）

@skill("tool", "MAA 牛杂小工具：战时新闻委员会 / 喀兰贸易技术研发部 / 活动商店 / "
               "绿票商店 / 黄票商店",
       needs_game=True, aliases=("商店", "小工具"))
def skill_tool(params, log, tid=None):
    """跑 MAA「小工具 → 牛杂」里的功能

    这里有两类，到位方式完全不同（怎么调见 :mod:`maatools` 顶部注释）：

      - **活动里的入口**（战时新闻委员会 / 喀兰贸易技术研发部 / 活动商店）：
        入口在当期活动地图上，先 adb 导航到地图、点节点，再交给 MaaCore；
      - **常驻商店**（绿票 / 黄票商店，2026-11-26）：任务自己从主界面走到
        「终端 → 仓库 → 凭证交易所」，这边只要保证**人在主界面**
        （:func:`stagenav.reach_home`），不要再去活动地图上找入口。

    黄票商店是**高危**（258 黄票换 38 抽，不可撤销）：没带 ``confirm`` 就直接
    返回 ``need_confirm``，连模拟器都不碰——上层必须先让用户亲口确认，再调一次。

    用户 2026-11-19 的原话：「然后运行 MAA 中小工具牛杂中的这个，并告诉用户
    如果被教程卡住，手动过一下教程再挂一遍」。所以卡住时不能只报失败。
    """
    from . import acctbind, eventnav, maatools

    # 先认名字：高危闸门要在**碰账号和模拟器之前**就拦住，否则「没有账号」
    # 这种无关错误会把「请先确认」的提示顶掉。
    prefix = (params.get('prefix') or params.get('activity') or '').strip().upper()
    key, ent = maatools.resolve(params.get('name') or params.get('tool') or '',
                                prefix=prefix or None)
    # 工具自己登记了活动代号（喀兰贸易技术研发部只在 OS 的地图上），用户没说
    # 活动时就用它，别去当期活动地图上瞎找
    prefix = prefix or str(ent.get('prefix') or '').upper()

    # ---- 0) 高危闸门：在连模拟器、切号之前就拦住 ----
    # 黄票商店一次点下去就是 258 黄票，且黄票没有别的来源补回来。这里不做
    # 「先跑再说」，也不看 autoApply——那种开关是给「写入 MAA 配置」用的。
    if ent.get('confirm') and not _flag(params.get('confirm')):
        risk = ent.get('risk') or '这一步不可撤销'
        log('「%s」是高危操作，先等用户确认：%s' % (ent.get('name'), risk))
        return {'ok': False, 'need_confirm': True, 'tool': key,
                'name': ent.get('name'),
                'account': params.get('account') or '',
                'risk': risk,
                'summary': '%s：%s' % (ent.get('name'), risk),
                'hint': '把 summary 原样告诉用户；他亲口同意后再调一次，'
                        '参数带 confirm=true'}

    file = _account_file(params.get('account') or '')
    d = _maa_dir_of(file)
    log('小工具：%s（MAA 牛杂里的同名项）' % ent.get('name'))
    if ent.get('note'):
        log(ent['note'])

    # 可选前置：唤醒 + 切号。单号、或用户明说不用切号时**不要传**，直接回主页跑
    if _flag(params.get('wakeup')):
        tail = (params.get('accountName') or params.get('tail')
                or _account_name_tail(file) or '').strip()
        log('先唤醒%s…' % ('（切到 %s）' % tail if tail else ''))
        _call_skill('wakeup', {'account': file, 'accountName': tail,
                               'switch': _flag(params.get('switch'))}, log, tid)

    # ---- 1) 到位：活动入口 → 活动地图；常驻商店 → 主界面 ----
    conn = _conn_of(file, d)
    client = _client_of(file)
    t = stagenav.Touch(conn['adb_path'], conn['address'], log,
                       package=stagenav.game_package(client),
                       strict=_strict_addr(file))
    alive, detail = t.ready()
    log('adb：%s' % detail)
    if not alive:
        raise RuntimeError(detail)
    if not t.game_alive():
        raise RuntimeError('游戏没在跑（模拟器连着但客户端没开）——这次传 wakeup=true，'
                           '或先调 skill_wakeup 唤醒，再挂')

    if ent.get('nav'):
        # 「小游戏」这种泛称已经按 prefix 选好了具体那一项（maatools.resolve），
        # 导航这边用同一个 prefix 找对应的活动地图
        ok, why = eventnav.run_tool(t, ent.get('nav'), prefix=prefix or None,
                                    log=log)
        if not ok:
            raise RuntimeError('导航没到位：%s' % why)
        log(why)
    elif ent.get('home'):
        ok, why = stagenav.reach_home(t, log)
        if not ok:
            raise RuntimeError('回不到主界面：%s' % why)
        log('已确认在主界面，剩下的交给 MAA 自己点进商店')

    # ---- 2) 交给 MAA ----
    bl = params.get('blacklist')
    if isinstance(bl, str):
        bl = [x for x in re.split(r'[,，;；、\s]+', bl) if x]
    task = maatools.build_params(key, blacklist=bl if bl else None)
    if key == 'event_shop':
        log('黑名单：%s（这些不买，无限池也不碰）'
            % '、'.join(task['params']['event_shop']['blacklist']))
    if ent.get('tutorial'):
        log('提醒：%s' % ent['tutorial'])

    spec = dict({'maaDir': d, 'title': ent.get('name'),
                 'task': task, 'tutorial': ent.get('tutorial') or '',
                 # 连接参数按这个账号绑的档案走（多开时每份档案连各自的模拟器）
                 'profile': params.get('profile') or acctbind.profile_of(file)},
                **_spec_kw(file))
    if params.get('profile'):
        spec['profile'] = params['profile']      # 显式点名的档案优先
    r = maaplan.run_custom(spec, tid=tid, timeout=int(ent.get('timeout') or 1800))

    out = {'ok': bool(r.get('ok')),
           'tool': key, 'name': ent.get('name'),
           'account': file,
           'stuck': r.get('stuck') or '',
           'timed_out': bool(r.get('timed_out')),
           'tutorial': r.get('tutorial') or '',
           'why': r.get('error') or ''}
    if not out['ok']:
        if r.get('stuck') or r.get('timed_out'):
            out['hint'] = ('看起来卡住了：%s'
                           % (r.get('tutorial') or '手动看一眼模拟器现在停在哪一页'))
            log('没跑完。%s' % out['hint'])
        else:
            out['hint'] = 'MAA 报错了，看上面几行日志'
            log('没跑完：%s' % (out['why'] or 'MAA 报错'))
    return out


# ---------------------------------------------------------------- 领奖

@skill("claim", "领取活动奖励（活动奖励页一键领取）", needs_game=True,
       aliases=("领奖", "领奖励"))
def skill_claim(ctx):
    """领取活动奖励（活动奖励页 → 一键领取）

    用户 2026-11-22 要求把「活动奖励」也做成 skill：OS 的活动地图上有个
    「神谕谜题」入口，进去是任务奖励页，页面上有个「一键领取」，点一下把
    已完成的任务奖励一次收掉。

    纯 adb 导航 + 点一下，不经过 MaaCore（MAA 没有「领活动奖励」这个任务）。
    已经领完的时候按钮还在，点了没反应——所以这里不校验结果，点完就回。
    没写 ``claim`` 那条导航的活动会明确报「进了奖励页但要手动点」。

    **新式写法示范**：第一个参数是 :class:`Ctx`，账号 / MAA 目录 / 连接 /
    Touch 都不用自己拼（见文件顶部「skill 注册」那段）。
    """
    from . import eventnav

    p = ctx.params
    log = ctx.log
    prefix = (p.get('prefix') or p.get('activity') or '').strip().upper()

    # 可选先唤醒：用户说「把这个号的奖励领了」时游戏可能还停在登录页/主界面
    if p.get('wakeup'):
        tail = (p.get('accountName') or p.get('tail')
                or _account_name_tail(ctx.file) or '').strip()
        _call_skill('wakeup', {'account': ctx.file, 'accountName': tail,
                               'switch': _flag(p.get('switch'))},
                    log, ctx.tid)

    t = ctx.touch()
    alive, detail = t.ready()
    log('adb：%s' % detail)
    if not alive:
        raise RuntimeError(detail)
    if not t.game_alive():
        raise RuntimeError('游戏没在跑（模拟器连着但客户端没开）——先调 skill_wakeup '
                           '唤醒，再领奖励')

    log('去活动奖励页领奖励%s' % ('（%s）' % prefix if prefix else '（当期活动）'))
    ok, why = eventnav.claim_reward(t, prefix=prefix or None, log=log)
    if not ok:
        raise RuntimeError('领奖没成功：%s' % why)
    log(why)
    return {'ok': True, 'account': ctx.file, 'prefix': prefix, 'why': why}


# ---------------------------------------------------------------- 批量编排

def _norm_steps(steps):
    """``[{skill: 'sweep', stage: 'OS'}, ...]`` → ``[(名字, 参数)]``"""
    out = []
    for i, st in enumerate(steps or [], 1):
        if isinstance(st, str):
            name, p = st, {}
        elif isinstance(st, dict):
            p = dict(st)
            name = p.pop('skill', '') or p.pop('step', '')
        else:
            raise ValueError('第 %d 步格式不对（要是 {skill: ...}）' % i)
        name = str(name or '').strip().lower()
        # 口语别名由 @skill(aliases=...) 登记，别再在这里维护第二份
        name = ALIASES.get(name, name)
        if name not in SKILLS:
            raise ValueError('第 %d 步的 skill 不认识：%s（可选：%s）'
                             % (i, name or '空', ' '.join(sorted(SKILLS))))
        out.append((name, p))
    if not out:
        raise ValueError('没给任何步骤（steps 是空的）')
    return out


def _nav_first(step_list, many):
    """把 ``fight`` 改成「先唤醒 + 导航」再打（单号也一样，2026-12-02 起）

    用户原话：「用户如果指定了账号（单账号、多账号都算），则也需要运行 MAA
    的自动唤醒 + 切号名称，进入主页」。以前只有多账号才补，单号靠助手自己
    记得传 wakeup；忘一次就打到界面上那个号身上。

    用户 2026-11-22 的口径：只要不是只跑一个号，界面停在哪根本无从判断
    （上一个号可能停在关卡列表、主页、基建、甚至结算页），**默认走导航**。
    两种例外由调用方显式声明：

      - ``assumeStageList``：用户说自己已经停在关卡列表了
      - ``noSwitch``：用户说不要切号、直接开始
    """
    out = []
    for name, p in step_list:
        if name == 'fight' and not p.get('assumeStageList') \
                and not p.get('noSwitch'):
            if not (p.get('wakeup') or p.get('navigate')):
                p = dict(p, wakeup=True, navigate=True)
        out.append((name, p))
    return out


def _wakes_itself(step_list):
    """第一步会不会自己「开始唤醒」切号

    多账号时程序要给每个号补一步 ``wakeup``，但第一步本来就带唤醒的
    （sweep / weekly / train 默认 ``wakeup=true``，fight 显式传了）再补一次
    就是白等一两分钟——MAA 的 StartUp 每次都要重启一遍客户端。
    """
    if not step_list:
        return False
    name, p = step_list[0]
    p = p or {}
    if name == 'wakeup':
        return True
    if name in ('sweep', 'weekly', 'train'):
        return p.get('wakeup', True) is not False
    if name == 'fight':
        return bool(p.get('wakeup')) and not p.get('noSwitch') \
            and not p.get('assumeStageList')
    if name == 'claim':
        # 领奖也能带 wakeup（游戏停在登录页时先唤醒）
        return bool(p.get('wakeup'))
    if name == 'tool':
        # 小工具/商店本身不唤醒：传了 wakeup 才算（商店单号时不该白等一次
        # 客户端重启，2026-11-26 口径）
        return _flag(p.get('wakeup'))
    return False


def _with_auto_wake(step_list, many, switch=None):
    """多账号时给每个号补第一步 ``wakeup``（返回 ``(步骤表, 补了没有)``）

    2026-11-25 用户口径：任务一涉及多账号，**一个账号的流程开始必须是
    「开始唤醒」切号**——界面停在哪、登的是谁，从上一个号身上推不出来。
    第一步自己会唤醒的（``_wakes_itself``）不重复补；用户明说不用切号时
    传 ``switch=False``。

    补进来的这一步带 ``switch=True``：**切号必须真跑 StartUp**，不能因为
    界面恰好在主界面就跳过（2026-11-26 加的单账号「先看界面」捷径在这里
    必须让路，否则第二个号会在第一个号的账号上跑）。
    """
    if not (many and switch is not False and not _wakes_itself(step_list)):
        return step_list, False
    return [('wakeup', {'switch': True})] + list(step_list), True


def _mark_switch(step_list, many):
    """多账号：给每一步盖 ``switch=True``——这台号必须**真切号**

    2026-11-26 单账号加了「已经在主界面就不重启客户端」的捷径（见
    :func:`ensure_home`），这条捷径在多账号下会让第二个号直接在前一个号的
    账号上开打。所以多账号统一在这里下死命令：skill 自己带的唤醒（sweep /
    weekly / train 默认 wakeup=true）也走真 StartUp。
    """
    if not many:
        return step_list
    return [(n, dict(p, switch=True)) for n, p in step_list]


def _norm_addr(addr):
    """设备地址归一（实现只有一份：:func:`maaplan.addr_key`）

    雷电的控制台口比 adb 口大 1（``127.0.0.1:5557`` 就是 ``emulator-5556``），
    两种写法在档案里都出现过；大小写和空白也统一掉。
    """
    return maaplan.addr_key(addr)


def _emulator_key(file, address=''):
    """账号 → 它在哪台模拟器上 ``(设备, MAA目录, 连接参数)``

    同一台模拟器同一时间只能登一个号，所以同 key 的账号只能串行；不同 key
    的可以并行（各连各的 adb，互不抢截图）。

    **key 只认设备地址，不带 MAA 目录**（2026-11-26 现场）：用户的账号分别
    绑在 ``MAA-v6.20.1-win-x64`` 和它的 ``…-1`` 副本上，key 里带上目录就把
    emulator-5554 拆成了两组、emulator-5556 也拆成两组，于是同一台模拟器上
    有两个独立进程同时在点账号列表——MAA 报「点登录 没成功」→ ``Login failed,
    entering game-restart loop`` → 反复关掉并重启游戏，8 个号一个没成。
    用哪个 MAA 目录是「这个号怎么跑」，不是「它占着哪台设备」，不能进 key。

    ``address`` 是**用户点名的模拟器**（``emulator-5556`` / ``127.0.0.1:16384``），
    给了就用它覆盖档案里的地址——用户的 MAA 里八份档案全指向 ''emulator-5554''
    （2026-11-22 实测），光看档案永远分不出两台，得让他能直接说「这个号用
    第二台」。
    """
    d = _maa_dir_of(file)
    conn = _conn_of(file, d)
    # 「这台号用哪台」的优先级：批量点名 > 账号绑定 > 档案
    addr = str(address or _addr_of(file) or conn.get('address') or '')
    return _norm_addr(addr), d, dict(conn, address=addr)


def online_devices(maa_dir=None):
    """现在 adb 上有哪些设备在线（``['emulator-5554', 'emulator-5556']``）

    给助手用：两个号都被算成同一台时，它得知道「其实还有第二台在线」，
    才能问用户「哪个号用哪台」。读不到就返回空列表，不抛。
    """
    try:
        from . import envcheck
        cfg = envcheck.read_config(maa_dir or None)
        devs = envcheck._devices(cfg.get('adb') or 'adb')
        return sorted(a for a, s in (devs or {}).items() if s == 'device')
    except Exception:
        return []


def _run_group(g, step_list, names, log, results, lock, tid=None):
    """在一台模拟器上按顺序跑完 ``g['files']`` 里的号 → 写 ``results``

    模块级函数（原来嵌在 run_batch 里当闭包）：多开时每个**组**要搬到独立
    子进程里跑，父子两边必须共用同一份实现，否则「单开能跑、多开跑不同步」
    这类鬼故事永远查不完。

    为什么必须子进程（2026-11-22 真机实测）：同一进程里同时建两个 MaaCore
    实例，第二个 ``AsstConnect`` 一定失败，asst.log 里是

        CreateOverlappablePipe failed, err 231
        Call `adb.exe devices` failed
        Cannot connect: address appears to be serial number but device not found

    err 231 是「所有管道实例都忙」——MaaCore 起 adb 子进程时用命名管道收
    输出，两个实例撞同一个名字就其中之一直接失败。这跟档案、地址、adb 路径
    都无关（5556 单独跑一切正常）。所以一台模拟器一个进程，别在进程内并发。
    """
    # 这个组里的号都连同一台模拟器：把地址钉在线程上，skill 里的
    # _conn_of / run_core 都按它连（用户点名覆盖时才有值）
    if g.get('override'):
        _ADDR.map = {f: g['address'] for f in g['files']}
    # 组一开跑就把「连的是谁」写清楚：以前第二组不动时，日志里连它是
    # 哪份 MAA、哪个档案、哪台设备都查不到
    log('[组 %s] 开始：MAA %s / 档案 %s / %d 个号%s'
        % (g.get('address') or '默认模拟器',
           g.get('dir') or '默认', g.get('profile') or '当前档案',
           len(g['files']),
           '（用户点名）' if g.get('override') else ''))
    for i, f in enumerate(g['files'], 1):
        nm = ''
        try:
            snap = accounts.get_account(f)
            # 昵称在 account 段里（顶层没有 nickName），以前直接
            # snap.get('nickName') 拿到 None，日志前缀全是文件名
            a = snap.get('account') or {}
            nm = (a.get('nickName') or a.get('alias')
                  or snap.get('alias') or f)
        except Exception:
            nm = f
        tail = (names.get(f) or names.get(nm)
                or _account_name_tail(f) or '').strip()
        pre = '[%s]' % (nm or f)

        def plog(msg, _p=pre):
            log('%s %s' % (_p, msg))

        plog('=== 第 %d/%d 个号（%s %s）==='
             % (i, len(g['files']), g['address'] or '默认模拟器',
                ('切号 ' + tail) if tail else '不切号'))
        ns_lab = '[%s] ' % (nm or f)
        with tasks.namespace('acct:%s' % f, ns_lab):
            tasks.step(tid, 'acct', '开跑（%s）' % (nm or f), 'run',
                       '模拟器 %s' % (g.get('address') or '默认'))
            if maacore.stop_requested(f):
                # 用户已经叫停这个号（还没轮到它）：别叫醒它，也别占着模拟器
                with lock:
                    results[f] = {'ok': False, 'name': nm, 'error': '用户停止'}
                tasks.step(tid, 'acct', None, 'skip', '用户停止')
                plog('这个号已经被叫停，跳过')
                continue
            if any(n in _NEEDS_GAME for n, _ in step_list):
                # 按这个号自己的档案判断模拟器开没开（多开时每份档案
                # 连的是不同的模拟器，不能一律看全局那份）。
                # 组只保证「同一台设备串行」，组里可能混着绑不同 MAA 目录的号
                # （2026-11-26），所以目录/档案也按号取，别用组的。
                mine = _maa_dir_of(f) or g['dir']
                prof = g.get('profile') or ''
                try:
                    from . import acctbind
                    prof = acctbind.profile_of(f) or prof
                except Exception:
                    pass
                # 地址先按「绑定 > 点名 > 档案」定下来：钉死的地址不在线直接
                # 判这个号失败，**不许**换成在线的那台（否则会串到隔壁那台）。
                addr, _src, bad = device_of(f, mine, prof or None)
                if bad:
                    with lock:
                        results[f] = {'ok': False, 'name': nm,
                                      'error': '模拟器不对：%s' % bad}
                    tasks.step(tid, 'acct', None, 'fail',
                               '模拟器不对：%s' % str(bad)[:50])
                    plog('跳过这个号：%s' % bad)
                    continue
                _set_addr(f, addr)
                if addr:
                    plog('模拟器 %s' % addr)
                ok, why = envcheck.ensure(
                    plog, maa_dir=mine,
                    profile=prof or None,
                    address=addr or None)
                if not ok:
                    with lock:
                        results[f] = {'ok': False, 'name': nm,
                                      'error': '环境没准备好：%s' % why}
                    tasks.step(tid, 'acct', None, 'fail',
                               '环境没准备好：%s' % str(why)[:50])
                    continue
            acc_res = []
            for j, (name, p) in enumerate(step_list, 1):
                if maacore.stop_requested(f):
                    # 「停这一个号」只停它自己的步骤，后面排队等着的号照跑
                    plog('用户按了停止，这个号剩下的 %d 步不跑了'
                         % (len(step_list) - j + 1))
                    acc_res.append({'skill': name, 'ok': False, 'why': '用户停止'})
                    break
                p = dict(p or {})
                p.setdefault('account', f)
                if tail:
                    p.setdefault('accountName', tail)
                plog('---- %d/%d %s ----' % (j, len(step_list),
                                             SKILLS[name][0]))
                # 单账号批量也走同一条前置：界面不在主页就按返回键走回来（多账号
                # 的步骤被盖了 switch=true，_home_check_on 直接返回 False）
                if _home_check_on(name, p):
                    try:
                        hr = ensure_home(f, plog, tid, tail=tail)
                        plog('%s（不会整段重启客户端）'
                             % (hr.get('detail') or '界面检查通过'))
                    except Exception as e:          # noqa: BLE001
                        plog('界面检查没做成（%s），这一步自己处理界面' % e)
                try:
                    r = _call_skill(name, p, plog, tid)
                    acc_res.append({'skill': name, 'ok': True,
                                    'result': _digest(r)})
                except Exception as e:              # noqa: BLE001
                    plog('这一步没成功：%s: %s' % (type(e).__name__, e))
                    acc_res.append({'skill': name, 'ok': False,
                                    'why': '%s: %s' % (type(e).__name__, e)})
                    # 唤醒失败 / 领奖失败不该拖垮整条链，但打关失败之后的
                    # 领奖、搬商店往往也没意义——继续跑，结果里如实标红
            with lock:
                results[f] = {'ok': all(x['ok'] for x in acc_res),
                              'name': nm, 'steps': acc_res}
            bad = [x for x in acc_res if not x['ok']]
            tasks.step(tid, 'acct', None, 'ok' if not bad else 'fail',
                       ('跑了 %d 步' % len(acc_res)) if not bad
                       else '有 %d 步没成功' % len(bad))


def _run_group_proc(tid, idx, g, step_list, names, results, lock, log):
    """把一组账号丢进**独立进程**跑（同进程两个 MaaCore 会抢命名管道）"""
    got, _rep, stopped = multiproc.run_group(
        'skill', tid, idx,
        {'group': {'dir': g.get('dir') or '',
                   'profile': g.get('profile') or '',
                   'address': g.get('address') or '',
                   'override': bool(g.get('override')),
                   'files': list(g.get('files') or [])},
         'steps': [list(x) for x in step_list],
         'names': {str(k): v for k, v in (names or {}).items()}},
        log, who=g.get('address') or '默认模拟器')
    with lock:
        for f, v in (got or {}).items():
            results[f] = v
    if stopped:
        # 用户点名停了这一组：不是失败，别在汇总里记成「子进程异常」
        with lock:
            for f in g.get('files') or []:
                results.setdefault(f, {'ok': False, 'name': f, 'stopped': True,
                                       'error': '你手动停止了这一组'})
        return
    if not got:
        with lock:
            for f in g.get('files') or []:
                results.setdefault(f, {'ok': False, 'name': f,
                                       'error': '子进程异常（没交回结果）'})



def run_batch(accounts_list, steps, names=None, emulators=None, switch=None):
    """按账号跑同一组 skill：**同一模拟器串行，不同模拟器并行**

    用户 2026-11-22 的口径：
      - 五个号共用一个 MAA / 一台模拟器 → 切号 → 普通关 → 突袭 → S 关 →
        领奖励 → 搬商店 → 再切下一个号，一个号一个号来；
      - 两个号在两个不同的模拟器上 → 直接多开，两边同时跑。

    所以这里按「MAA 目录 + adb 地址」分组：组内串行，组间各开一条线程。
    每步都复用 :data:`SKILLS` 里的实现（不重写业务），日志统一加
    ``[账号名]`` 前缀，多开时也能看出哪一行是哪个号。

    ``emulators`` 是 ``{账号文件名: 'emulator-5556'}``：用户说「这个号用第二台」
    时传进来，覆盖档案里的地址（分组和实际连接都用它）。不传就看档案。

    ``switch`` 是「每个号开跑前要不要切号」：多账号时**默认要**（2026-11-25
    用户口径：任务一涉及多账号，一个号的流程开始就必须是自动唤醒切号），
    用户明说「不用切号 / 都是同一个号 / 已经切好了」才传 ``False``。

    返回 taskId（后台跑，进度进任务日志）。
    """
    step_list = _norm_steps(steps)
    names = {str(k): v for k, v in (names or {}).items()}
    emus = {str(k): str(v or '').strip() for k, v in (emulators or {}).items()}
    files = []
    for x in (accounts_list or []):
        f = _account_file(str(x))
        if f not in files:
            files.append(f)
    if not files:
        f = _account_file('')
        if not f:
            raise ValueError('没有可跑的账号')
        files.append(f)

    # 多账号 → 每个号都从「未知界面」开始，fight 一律先唤醒 + 导航
    # （2026-11-22 用户要求：没有明确说「已经在关卡列表」就走导航）
    before = [dict(p) for _, p in step_list]
    step_list = _nav_first(step_list, len(files) > 1)
    nav_added = [n for (n, p), b in zip(step_list, before)
                 if p.get('wakeup') and not b.get('wakeup')]

    # 多账号：**每个号的流程开始必须是「开始唤醒」切号**（2026-11-25 用户
    # 口径）。界面停在哪、现在登的是谁，从上一个号身上根本推不出来——上一个
    # 号可能停在关卡列表、主页、基建、结算页，甚至是别人的号。第一步自己
    # 会唤醒的（wakeup / sweep / weekly / train / fight 带 wakeup）就不重复
    # 补，免得白等一遍客户端重启；用户明说「不用切号」时传 switch=False。
    step_list, auto_wake = _with_auto_wake(step_list, len(files) > 1, switch)
    # 多账号：每个号都必须**真的切号**（不能因为界面恰好在主界面就跳过
    # StartUp——那样第二个号会在第一个号的账号上跑，2026-11-26）
    step_list = _mark_switch(step_list, len(files) > 1)

    # 分组：同模拟器的号必须排队
    groups = {}
    for f in files:
        key, d, conn = _emulator_key(f, emus.get(f) or '')
        prof = ''
        try:
            from . import acctbind
            prof = acctbind.profile_of(f)
        except Exception:
            prof = ''
        g = groups.setdefault(key, {'dir': d, 'conn': conn, 'profile': prof,
                                    'address': conn.get('address') or '',
                                    # 「钉死的地址」= 批量点名或账号里绑定过；
                                    # 这两种都不许 adb 自检自己换一台
                                    'override': bool(emus.get(f) or _addr_of(f)),
                                    'files': []})
        g['files'].append(f)
        if emus.get(f) or _addr_of(f):
            g['address'] = emus.get(f) or _addr_of(f)

    plan = ', '.join('%s（%s 个号）' % (g['address'] or '默认',
                                        len(g['files'])) for g in groups.values())


    def job():
        tid2 = threading.current_thread().name.replace('task-', '', 1)
        log = tasks.log_factory(tid2)
        tasks.step(tid2, 'batch', '批量任务', 'run',
                   '%d 个号 / %d 组' % (len(files), len(groups)))
        log('步骤：' + ' → '.join(SKILLS[n][0].split('：')[0] for n, _ in step_list))
        log('模拟器分组：' + plan)
        if auto_wake:
            log('多账号：每个号开跑前先「开始唤醒」切号'
                '（用户说不用切号时传 switchAccount=false）')
        if nav_added:
            log('多账号：%s 默认先唤醒 + 导航（界面状态未知；用户说'
                '「已在关卡列表」才直跑）' % '、'.join(nav_added))
        results = {}
        lock = threading.Lock()
        for f in files:                     # 新的一轮，清掉旧的「叫停」标记
            maacore.clear_stop([f])

        if len(groups) == 1:
            g = next(iter(groups.values()))
            log('只有一组（%s）：%d 个号排队切号'
                % (g.get('address') or '默认模拟器', len(g['files'])))
            need_game = any(n in _NEEDS_GAME for n, _ in step_list)
            # 单组默认在本进程跑（省一个进程的启动开销）。但**本进程已经有
            # 另一路在跑 MaaCore 时必须换独立进程**：同进程第二个实例会把
            # 前一个正在跑的任务链无声打断（2026-11-23 用户报「多开另一个号，
            # 他把我前面的停了」）。
            inproc = (not need_game) or maacore.claim_inproc()
            try:
                if inproc:
                    if need_game:
                        log('本进程开跑（这一步只用本进程这一个 MaaCore）')
                    _run_group(g, step_list, names, log, results, lock, tid=tid2)
                else:
                    log('本机已经有一路在跑模拟器，这一组改用独立进程'
                        '（同一进程里两个 MaaCore 会互相把任务打断）')
                    _run_group_proc(tid2, 1, g, step_list, names, results,
                                    lock, log)
            except Exception as e:                  # noqa: BLE001
                log('[%s] 这一组出错，后面的号没跑：%s: %s'
                    % (g.get('address') or '默认模拟器', type(e).__name__, e))
                for f in g.get('files') or []:
                    results.setdefault(f, {'ok': False, 'name': f,
                                           'error': '%s: %s'
                                           % (type(e).__name__, e)})
            finally:
                if inproc and need_game:
                    maacore.release_inproc()
        else:
            # 多开：每组一个**独立进程**。同进程里两个 MaaCore 会抢命名管道
            # （asst.log: CreateOverlappablePipe failed, err 231），第二台
            # 永远连不上——这就是「说好并行，另一台一动不动」的真因。
            log('分 %d 组并行（每组一个独立进程）：%s' % (len(groups), plan))
            ths = []
            for i, g in enumerate(groups.values(), 1):
                th = threading.Thread(
                    target=_run_group_proc,
                    args=(tid2, i, g, step_list, names, results, lock, log),
                    daemon=True, name='batch-g%d' % i)
                th.start()
                ths.append(th)
            for th in ths:
                th.join()
        log('=' * 34)
        bad = [v for v in results.values() if not v.get('ok')]
        log('全部结束：%d 个账号，%d 个有步骤没成功'
            % (len(results), len(bad)))
        tasks.step(tid2, 'batch', None, 'ok' if not bad else 'fail',
                   '正常结束 %d/%d 个号' % (len(results) - len(bad),
                                           len(results)))
        for f, v in results.items():
            if not v.get('ok'):
                why = '、'.join('%s（%s）' % (s['skill'], (s.get('why') or '')[:40])
                               for s in v.get('steps') or [] if not s['ok'])
                log('· %s：%s' % (v.get('name') or f, why))
        return {'accounts': len(results),
                'groups': len(groups),
                'ok': not bad,
                'report': [{'file': f, 'ok': v.get('ok'),
                            'name': v.get('name'),
                            'steps': v.get('steps')} for f, v in results.items()]}

    return tasks.create('批量任务（%d 个账号 / %d 台模拟器）'
                        % (len(files), len(groups)), job, owners=files)


def _digest(r):
    """skill 返回值瘦身（塞进任务结果，别把整个预检大对象带进去）"""
    if not isinstance(r, dict):
        return r
    keep = ('ok', 'stage', 'mode', 'account', 'stages', 'stagesRan',
            'stagesFailed', 'why', 'how', 'tool', 'name', 'prefix', 'title',
            'segments', 'swaps', 'notPlayed', 'played')
    return {k: v for k, v in r.items() if k in keep}


# ---------------------------------------------------------------- 调度

# 名字 → (描述, 函数)：保持原来的形状（/api/skill/list、助手的工具列表、
# 冒烟里的打桩都直接吃它）。内容由 @skill 装饰器登记，别再在这里手写一张
# 和第二份描述重复的表（以前两处各写一遍，加 skill 就要改两处）。
SKILLS = {s.name: (s.desc, s.fn) for s in REGISTRY.values()}

#: 哪些 skill 跑之前要先确认模拟器在（装饰器里的 needs_game=False 不查）。
#: signin 走森空岛网页，跟游戏无关——用户只想签个到不该被要求开模拟器。
_NEEDS_GAME = frozenset(s.name for s in REGISTRY.values() if s.needs_game)

#: 单账号任务开跑前要做「界面检查」的 skill（2026-11-26 用户要求）：
#: 先从当前页面收回主界面，再让 skill 自己导航——省掉一遍完整的自动唤醒。
#:
#: 不在表里的两条各有原因：``wakeup`` 自己就是唤醒；``signin`` 不碰游戏。
#: ``fight`` 2026-12-02 起默认也走唤醒 + 导航，所以默认要检查；只有用户明说
#: 「已经在关卡列表 / 直接跑」（``assumeStageList`` / ``noNav``）才跳过
#: （见 :func:`_home_check_on`）。
_HOME_CHECKED = frozenset(('navigate', 'sweep', 'weekly', 'train',
                           'claim', 'tool', 'difficulty', 'skip_story', 'fight'))


def _home_check_on(name, params):
    """这一步要不要先做界面检查

    单账号才做（多账号由批量流程自己「开始唤醒」切号，切完就在主页）；
    调用方明确说要直跑（``assumeStageList`` / ``noSwitch`` / ``direct``）就不做
    ——用户亲口说「已经在关卡列表了」，再把他拖回主页就是反着来。
    """
    if name not in _HOME_CHECKED:
        return False
    p = params or {}
    if _flag(p.get('switch')):
        return False
    if p.get('assumeStageList') or p.get('direct'):
        return False
    if p.get('noSwitch'):
        # 不用切号 ≠ 不用导航（2026-12-02）：不跑 StartUp，但要用返回键 / ESC
        # 一路退回主页，再让 skill 自己导航过去
        return True
    if name == 'fight':
        # 2026-12-02 起 fight 默认就走唤醒 + 导航（见 skill_fight 的 with_nav），
        # 所以默认要做界面检查；只有它被明确要求直跑时才不做。
        return not (p.get('wakeup') is False or p.get('noNav'))
    return True


def _call_skill(name, params, log, tid=None):
    """按注册的签名调用 skill

    新写法 ``def skill_x(ctx)`` 传 :class:`Ctx`；老写法
    ``(params, log, tid=None)`` 原样调用。两种并存——加新 skill 不用回头
    改老的，老的也能一个一个慢慢迁过来。
    """
    entry = SKILLS.get(name)
    if not entry:
        raise ValueError('没有这个 skill：%s（可选：%s）'
                         % (name, ' '.join(sorted(SKILLS))))
    fn = entry[1]
    # 每个 skill 至少留一个节点（用户 2026-12-17：「链路显示时有时没有，
    # 所有任务都要有进度」）。具体 skill 内部自己打的节点（plan / nav:xxx /
    # 关卡）会排在它后面；这里只保证「这一步开始了 / 成没成」。
    skey = 'sk:%s' % name
    tasks.step(tid, skey, '技能 · %s' % entry[0].split('：')[0], 'run')
    try:
        import inspect
        first = next(iter(inspect.signature(fn).parameters), '')
    except Exception:
        first = ''
    try:
        if first == 'ctx':
            out = fn(Ctx(params or {}, log, tid))
        else:
            out = fn(params or {}, log, tid=tid)
    except Exception as e:
        tasks.step(tid, skey, None, 'fail', str(e).split('\n')[0][:80])
        raise
    if isinstance(out, dict) and out.get('ok') is False and not out.get('stopped'):
        tasks.step(tid, skey, None, 'fail', str(out.get('why') or '失败')[:80])
    else:
        tasks.step(tid, skey, None, 'ok')
    return out


def _skill_body(name, params, log, tid):
    """真正跑一个 skill：过环境闸 → 交给 skill 函数

    单独抽出来是因为它有两个执行位置：本进程（抢到跑机名额时）和独立子进程
    （本进程已经有一路在跑时，见 :func:`_skill_in_proc`）。父亲/子进程必须
    共用同一份实现，否则「单开能跑、多开跑不同步」永远查不完。
    """
    if name in _NEEDS_GAME:
        # 多开：模拟器按**这个账号**绑的 MAA 配置来判断，别拿全局默认那份
        d = prof = None
        f = ''
        try:
            from . import acctbind
            f = _account_file((params or {}).get('account') or '')
            d = acctbind.dir_of(f) or None
            prof = acctbind.profile_of(f) or None
        except Exception:
            pass
        # 先定「这台号连哪台」：钉死的地址不在线就停下，**绝不**自己换
        # 一台在线的顶上——那正是「指定 5554 却动了 5556」的来源
        addr, src, bad = device_of(f, d, prof)
        if bad:
            raise RuntimeError('模拟器不对：%s' % bad)
        _set_addr(f, addr)
        if addr:
            log('模拟器 %s（%s）' % (addr, src or '档案'))
        ok, why = envcheck.ensure(log, maa_dir=d, profile=prof,
                                  address=addr or None)
        if not ok:
            raise RuntimeError('环境没准备好：%s' % why)

        # ---- 单账号任务的前置界面检查（2026-11-26 用户要求）----
        # 「必须回到明日方舟主页，再开始导航干他需要干的事情」。这一步只花
        # 一次截图：在主界面就直接过，停在别的页面就按返回键走回来，都不重启
        # 客户端。检查不成功也不拦——交给 skill 自己（它要真唤醒时会报清楚的错）。
        if _home_check_on(name, params):
            try:
                r = ensure_home(f, log, tid, tail=_account_name_tail(f))
                log('%s（不会整段重启客户端）' % (r.get('detail')
                                              or '界面检查通过'))
            except Exception as e:              # noqa: BLE001
                log('界面检查没做成（%s），这一步自己处理界面' % e)
    return _call_skill(name, params, log, tid)


def _skill_in_proc(name, params, log, tid):
    """本进程已经有一路在跑 MaaCore：这一路换成独立进程跑

    不是性能优化，是**正确性**：同一个进程里开第二个 MaaCore 实例，它的
    ``AsstLoadResource`` 动的是进程级全局资源，第一个实例正在跑的任务链会被
    直接打断（只发 TaskChainStopped，看上去像「自己停了」），接着两边一起
    报登录失败。2026-11-23 用户报的就是这个。
    """
    owner = ''
    try:
        owner = _account_file((params or {}).get('account') or '')
    except Exception:
        owner = ''
    log('本机已经有一路在跑模拟器，这一路改用独立进程'
        '（同一进程里两个 MaaCore 会互相把任务打断）')
    got, _rep, stopped = multiproc.run_group(
        'one', tid, 0,
        {'group': {'files': [owner] if owner else []},
         'skill': name, 'params': params or {}},
        log, who='独立进程')
    if stopped:
        return {'ok': False, 'stopped': True, 'why': '你手动停止了这一路'}
    if not got:
        return {'ok': False, 'why': '独立进程没交回结果（见上面日志）'}
    one = got.get(owner) or next(iter(got.values()), {})
    return one if isinstance(one, dict) else {'ok': True}


def _wait_idle(tid, files, log, cap=1800.0, step=2.0):
    """同一个账号还有一路任务在跑 → 先等它跑完再动界面 → ``True/False``

    用户 2026-11-25 报：说「导航到 13 章 + 切磨难」，助手把唤醒和切难度拆成
    两个调用同时发出去。切难度那一路在本进程抢不到跑机名额，于是换到独立
    进程；它一进场就查游戏进程——那时 MAA 刚开始登录，``pidof`` 当然是空的，
    于是抛「游戏没在跑」直接退出，导航一次都没做。同一时段 MAA 的 StartUp
    连着三次「回到主界面」都没认出来，也是两路同时在点同一台模拟器点跑的。

    所以：**一个号同时只让一路动界面**。后来的等前面的（前面的可能是几小时
    的挂机，等够 ``cap`` 就不等了，日志说清楚）。

    只等**比自己早开工**的任务：互相等会死锁（A 等 B、B 等 A，两边都不动）。
    """
    want = set(f for f in (files or []) if f)
    if not want:
        return True
    mine = (tasks.get(tid) or {}).get('startedAt') or time.time()
    # Windows 的 time.time() 只有 ~15.6ms 精度：连着建的两个任务 startedAt 可能
    # 一模一样，光比时间会把「更早开工」的那个判成「不比我早」→ 该等的没等
    # （2026-11-25 CI 上 B69 就栽在这：线程立刻返回 True，一行日志都没有）。
    # 有创建序号就按序号比，一定能分出先后。
    mine_seq = tasks.seq_of(tid)
    t0 = time.time()
    told = False
    while True:
        busy = []
        for t in tasks.running():
            if t.get('id') == tid:
                continue
            if not (set(t.get('owners') or []) & want):
                continue
            seq = t.get('seq') or 0
            if mine_seq and seq:
                if seq >= mine_seq:                  # 比自己晚的不等（防死锁）
                    continue
            elif (t.get('startedAt') or 0) >= mine:
                continue
            busy.append(t)
        if not busy:
            if told:
                log('前面的任务跑完了，开始这一路')
            return True
        # 「按账号停止」的标记（pause 分支加的接口，没合过来时就是 None）：
        # 用户在等的时候按了停止，别接着往下跑
        _stopped = getattr(maacore, 'stop_requested', None)
        if _stopped and _stopped(list(want)):
            log('你按了停止，这一路不跑了')
            return False
        if not told:
            log('这个账号还有一路在跑（%s），等它跑完再动界面'
                '——两路同时点同一台模拟器会把界面点乱'
                % '、'.join(str(b.get('title')) for b in busy[:2]))
            told = True
        if time.time() - t0 >= cap:
            log('等了 %d 分钟还没轮到，接着跑（前面那路可能卡住了）'
                % int(cap // 60))
            return True
        time.sleep(step)


def run_skill(name, params=None):
    """把一个 skill 跑成后台任务，返回 taskId（前端 / 助手轮询 /api/task）

    tid 透传给 skill：fight / wakeup / skip_story 里调 run_core(spec, tid=tid)，
    MAA 的事件日志（排队 / 逃跑 / 失败）会写进同一条任务日志——右栏日志栏
    和助手都能一眼看到卡在哪。

    **起任务前先过环境闸**（:mod:`envcheck`）：模拟器没开就替用户启动，
    起来之后才真正开跑；起不来直接让任务失败，不往下走到「翻了几十屏没
    找到卡片」那种更看不懂的报错。一切正常时日志里不会多一行。
    """
    entry = SKILLS.get(name)
    if not entry:
        raise ValueError('没有这个 skill：%s（可选：%s）'
                         % (name, ' '.join(sorted(SKILLS))))
    desc = entry[0]
    owner = ''

    def job():
        # tasks.create 把线程命名成 task-<tid>，从线程名取回自己的 tid，
        # 让 run_core 的 MAA 事件日志（排队/逃跑/失败）写进同一条任务日志
        tid = threading.current_thread().name.replace('task-', '', 1)
        log = tasks.log_factory(tid)
        tasks.step(tid, 'skill', '技能任务 · %s' % desc.split('：')[0], 'run')
        # 这一路重新开工：清掉上一次「用户叫停」的标记，否则一开跑就被
        # 段循环判成「已停止」，什么都不做（2026-11-24）
        if owner:
            maacore.clear_stop([owner])
        log('[%s] %s' % (name, desc))
        if name not in _NEEDS_GAME:
            return _skill_body(name, params, log, tid)
        # 同一个号已经有任务在跑：排队等它。两路一起点同一台模拟器只会把
        # 界面点乱（唤醒还在登录时另一路就去点关卡列表），见 _wait_idle。
        if not _wait_idle(tid, [owner], log):
            tasks.step(tid, 'skill', None, 'skip', '你手动停止了这一路')
            return {'ok': False, 'stopped': True, 'why': '你手动停止了这一路'}
        # 要开游戏就得占「本进程跑机名额」。抢不到说明**另一路已经在跑
        # MaaCore**：再在这个进程里开一个实例，会把正在跑的那一路无声打断
        # （MaaCore 的 LoadResource 是进程级全局资源），2026-11-23 用户报的
        #「多开另一个号，他把我前面的停了」就是这个。换独立进程才是正解。
        if not maacore.claim_inproc():
            return _skill_in_proc(name, params, log, tid)
        try:
            return _skill_body(name, params, log, tid)
        finally:
            maacore.release_inproc()

    # 日志按账号分栏：任务要记住自己属于哪个号。没指定账号时按「左侧当前
    # 那个号」算（_account_file('') 就是干这个的），算不出来就当全局任务。
    try:
        owner = _account_file((params or {}).get('account') or '')
    except Exception:
        owner = ''
    tid = tasks.create('skill:' + name, job,
                       owners=[owner] if owner else None)
    return tid


# ---------------------------------------------------------------- 停止（按账号）

def match_accounts(text):
    """「文件名 / 昵称 / 别名」→ 账号文件名列表（停止这种破坏性动作用）

    和 :func:`_account_file` 的区别：这边**允许多个命中**，而且子串命中不唯一
    时直接报错。用户说「停灰」这种半个名字，把那三个灰开头的号全停掉是灾难，
    宁可回一句「你说的是哪个」。
    """
    want = str(text or '').strip()
    if not want:
        return []
    rows = accounts.list_accounts()
    for r in rows:                                  # 1) 文件名完全相等
        if r['file'] == want:
            return [r['file']]
    stem = want[:-5] if want.lower().endswith('.json') else want
    low = stem.lower()
    hit = [r for r in rows                       # 2) 昵称/别名完全相等
           if (r.get('nickName') or '').lower() == low
           or (r.get('alias') or '').lower() == low]
    if len(hit) == 1:
        return [hit[0]['file']]
    if not hit:                                  # 3) 子串命中
        hit = [r for r in rows
               if low and (low in (r.get('nickName') or '').lower()
                           or low in r['file'].lower())]
    if len(hit) == 1:
        return [hit[0]['file']]
    if not hit:
        raise ValueError('没有叫「%s」的账号（左边那列里的名字都行）' % want)
    raise ValueError('「%s」对上了 %d 个账号（%s），说清楚停哪个'
                     % (want, len(hit),
                        '、'.join(str(r.get('nickName') or r['file'])
                                 for r in hit)))


def stop_accounts(files=None):
    """停掉指定账号正在跑的活（``files`` 空 = 全停）

    三处都要停，少一处就等于没停：
      1. 本进程里的 MaaCore 实例（单账号 / 直连跑）→ ``maacore.stop_live``
      2. 多开时每一组那个**独立子进程**（同进程两个 MaaCore 会抢命名管道，
         所以多开一定是子进程）→ ``multiproc.stop_groups``
      3. 用户没点名时，顺带把 MAA 本体关掉（``maa.close``）——那是旧的
         「跑 MAA 自己的任务队列」模式，关进程就是停

    用户 2026-11-23 的原话：「停止的话不能指定停止，会一起停其他任务」。
    这条函数就是给他一个「只停这一路」的入口，agent 的 ``stop_run`` 和
    界面上的「停止」按钮都走它。
    """
    wants = [str(x) for x in (files or []) if str(x).strip()]
    from . import maacore, multiproc
    engines = maacore.stop_live(wants or None)
    procs = multiproc.stop_groups(wants or None)
    out = {'accounts': wants, 'engines': engines, 'processes': procs,
           'stopped': engines + procs}
    return out
