# -*- coding: utf-8 -*-
"""散点式关卡（S 关这类）：MAA 认不出，我们自己点进去、用单作业模式打

为什么单独一条路
----------------
当期活动（雪山降临1101 / OS）的 S 关**不在关卡列表里**：点开活动地图右下角的
「喀兰之心」，进去是一张满屏雪山地图，五个 OS-S-x 按钮浮在上面（左上竖条写着
「积雪清理系统」）。MaaCore 的 Copilot 只在**关卡列表**里整屏 OCR 找关卡名
（``Copilot@ClickStageName``），这种界面它一个都认不出来——用户 2026-11-23 的
原话是「MAA 无法识别 S 关卡」。

所以这条路完全不开 Copilot 的导航：

1. 定点模板认出五个格子（:func:`cells_of`）。没解锁的格子游戏不画，认不到就
   跳过——**不要拿坐标硬点**，点在空地上虽然多半无害，但会把雪山的装饰当成
   关卡点开。
2. 点格子 → 等右侧详情面板 → 点「开始行动」（普通）或
   「突袭模式 → 开始突袭」（突袭）。
3. 界面进到干员编队页后，让 MaaCore 用**单作业模式**开打：Copilot 参数只给
   ``filename``、不给 ``copilot_list``（MaaCore 里那句话是
   ``CopilotTask set_params failed, stage_name or filename not found``，说明
   filename 单独成立）。单作业模式**不做 ClickStageName 导航**，界面在哪就从
   哪开始，正好配合我们手点到编队页。
4. 单作业模式打完只发 ``TaskChainCompleted``，**不判三星、也不点结算页**
   （asst.log 实证：``BattleProcessTask`` 完成 → 直接 ``TaskChainCompleted``，
   中间没有 StageDrops / EndOfAction）。所以「点一下回关卡界面」也归我们：
   循环点屏幕，直到重新认出格子。

模板都在 ``navtpl/scatter/``，1920 口径；``find_card_bytes`` 会按截图宽度缩放
（1920 宽时 1.0 倍，正好是原图）。
"""
import os
import re
import time

from . import stagenav

#: 相似度阈值，和 ``stagenav._CARD_MAX_SCORE`` 同口径（越小越像）
_MAX = 12.0

#: 一个活动一条。``cells`` 的键是**代号去掉活动前缀**的那段：
#: ``OS-S-3`` → ``'S-3'``（老写法 ``cell_index`` 也认 ``'3'``）、
#: ``DS-ST-1`` → ``'ST-1'``、``DS-1`` → ``'1'``。
LAYOUTS = {
    'OS': {
        'label': '积雪清理系统',
        # 活动地图上点哪个分区节点进来（和 eventnav 的 zones 键一致）
        'zone': 's',
        # 每个格子带一个 ROI（1920 口径 x,y,w,h）：模板里带了不少雪山地貌，
        # 单独拿去整屏搜会认到别的格子上（实测 S2 的模板在 S5 上只有 6.9 分，
        # 比阈值还低）。ROI 把命中位置也锁死，两重保险。
        'cells': {
            'S-1': {'tpl': 'OSs_1.png', 'roi': [220, 295, 420, 180]},
            'S-2': {'tpl': 'OSs_2.png', 'roi': [1325, 295, 420, 180]},
            'S-3': {'tpl': 'OSs_3.png', 'roi': [220, 576, 420, 180]},
            'S-4': {'tpl': 'OSs_4.png', 'roi': [1325, 576, 420, 180]},
            'S-5': {'tpl': 'OSs_5.png', 'roi': [765, 771, 420, 180]},
        },
        # 详情页
        'start': 'OSs_start.png',              # 「开始行动」（普通难度）
        'raid': 'OSs_raid.png',                # 「突袭模式」开关
        'start_raid': 'OSs_start_raid.png',    # 「开始突袭」
        # 编队页右上角那个「快捷编队」：认到它就说明已经进了干员列表，可以
        # 交给 MaaCore 的单作业模式了。
        # **别用右下角那条竖的「开始行动」当判据**：它入场时有滑入动画、亮度
        # 也跟着结算主题变，同一个位置重截一帧能从 0 分掉到 999（实测两次
        # 编队页截图，竖条模板一次 0 分一次认不出）。「快捷编队」是静止的。
        'formation': 'OSs_quickform.png',
    },
    'DS': {
        'label': '美梦时间',
        # 美梦时间进去是**整屏散点地图**（珍珠串式的关卡节点，不能横向滑动），
        # 不是关卡列表 —— MaaCore 的 ClickStageName 在这页一个关都认不出，
        # 所以 DS 的关一律走这条路（见 docs/backend.md「散点式关卡」）。
        'zone': 'base',
        # 「小仙女们的赠礼」横幅：地图页左下角独有，活动主页没有。拿它当
        # 「人已经站在地图上」的锚——ST-1 打完就消失了，不能拿节点当锚。
        'map': 'DS_map.png',
        # 键是代号去掉 ``DS-`` 前缀：'ST-1' / 'TR-1' / '1' … 'EX-1'
        # 剧情关 kind='story'：点开 → 开始剧情 → 跳过 → 确认，不交给 MAA。
        # 2026-12-02 只开放到 ST-1（TR-1 打完也没出 DS-1，正式关 12/9 才开），
        # 战斗关的模板等它们出现时再补，没标定的会在日志里说清楚，不会瞎点。
        'cells': {
            'ST-1': {'tpl': 'DSst1.png', 'roi': [200, 350, 320, 110],
                     'kind': 'story'},
            # TR-1（教程关，黑底 TUTORIAL 条）：ST-1 过完就露出来，位置固定在
            # 珍珠链第二颗。2026-12-02 在官服 1920×1080 上标的，模板自检同帧
            # 0.0 分、地图上别处认不出；详情页「开始行动」和编队页「快捷编队」
            # 都复用已有的 DSstart / OSs_quickform（实测 0.01 / 0.0 分）。
            'TR-1': {'tpl': 'DStr1.png', 'roi': [560, 530, 210, 85]},
        },
        # 只替用户过这一个剧情关：ST-1 过完，TR-1（教程）和 DS-1 才会露出来，
        # 后面的关**全部交给作业集**（TR-1 的教程也是作业集里的一行，MAA 打）。
        # 2026-12-02 用户明确要求：「只需要帮助用户完成 DS-ST-1 剧情关卡，
        # 然后就挂 ST 的作业集合」——别再去点后面可能挂着的剧情节点。
        'story_keys': ('ST-1',),
        # **过完 ST-1 就把整包交给 MAA**（2026-12-02 用户要求）：
        # 「DS 活动我们只需要帮助用户过了 DS-ST-1 就行了，然后 MaaCore 内置
        # 运行 DS-TR-1、DS-1 到 8 的作业集合，MAA 会自动打后面的关卡」。
        # 单作业模式（一关一点）要求每关都有模板，DS-1~8 现在还没法标；而
        # MAA 的 Copilot 有活动地图坐标，认得地图上的关卡标签，整包扔给它
        # 反而更稳。
        'handoff': True,
        # 作业集**必须**从这一关开始：TR-1 不打掉，DS-1 在地图上还是灰的，
        # MAA 的第一行就导航失败、整条任务链报错（用户 2026-12-02 原话：
        # 「如果没有 DS-TR-1，MAA 的这个作业集会报错」）。用户没点名也补上。
        'chain': ('TR-1',),
        # 详情页（剧情关右侧那块 REC 卡片）
        'story': 'DSstory.png',     # 「开始剧情」
        'start': 'DSstart.png',     # 「开始行动」（战斗关，12/9 开放后才有）
        # 剧情播放页右上角的「跳过 ▶」
        'skip': 'DSskip.png',
        'skip_ok': 'DSskipok.png',  # 「是否跳过剧情?」中间那个圆圈勾
        'got_ok': 'DSgotok.png',    # 剧情结束的「获得物资」弹窗，底部圆圈勾
        # 编队页是全局同一套 UI，直接复用 OS 那张「快捷编队」
        'formation': 'OSs_quickform.png',
    },
}


# ---------------------------------------------------------------- 模板与识别
def _tpl(name):
    """模板路径（用户配置目录优先，其次内置目录）

    先找 ``navtpl/scatter/``，再找 ``navtpl/events/``：地图锚（``DS_map.png``）
    是从活动导航那边一起标的，放一份就够了，不重复存。
    """
    if not name:
        return ''
    for d in stagenav._navtpl_dirs():
        for sub in ('scatter', 'events'):
            p = os.path.join(d, sub, name)
            if os.path.isfile(p):
                return p
    return ''


def _hit(data, name, roi=None):
    """认一个模板 → ``(像素x, 像素y, 分数)``；没认到返回 ``(0, 0, 分数)``

    ``roi`` 是 1920 口径的 ``[x, y, 宽, 高]``：命中点落在这个框外就当没认到。
    模板里带着背景，整屏搜会认到隔壁格子上（实测 S2 的模板在 S5 上 6.9 分，
    比阈值还低），所以位置也要一起验。
    """
    p = _tpl(name)
    if not p or not data:
        return 0, 0, 999.0
    x, y, sc = stagenav.find_card_bytes(data, p)
    if not x or sc > _MAX:
        return 0, 0, sc
    if roi and len(roi) == 4:
        try:
            from PIL import Image
            import io as _io
            w, _h = Image.open(_io.BytesIO(data)).size
            k = w / 1920.0
            x1, y1 = roi[0] * k, roi[1] * k
            x2, y2 = (roi[0] + roi[2]) * k, (roi[1] + roi[3]) * k
            if not (x1 <= x <= x2 and y1 <= y <= y2):
                return 0, 0, sc+100
        except Exception:
            pass
    return x, y, sc


def layout_of(prefix):
    return LAYOUTS.get(str(prefix or '').upper())


def handoff_of(prefix):
    """这个活动过完剧情就能整包交给 MAA 吗（``LAYOUTS[...]['handoff']``）

    DS 是整屏散点地图，MAA 认得地图上的关卡标签（``Copilot@ClickStageName``
    会 OCR 到「DS-1」那行字），所以不用我们一关一关点。OS 的 S 关仍然要
    单作业模式（MAA 认不出积雪地图），别把它一起改了。
    """
    lay = layout_of(prefix)
    return bool(lay and lay.get('handoff'))


def chain_of(prefix):
    """交给 MAA 的作业集必须从哪几关开始（解锁链，按顺序）"""
    lay = layout_of(prefix) or {}
    return tuple(str(k) for k in (lay.get('chain') or ()))


def has(stage_code):
    """这个代号有没有散点布局（``OS-S-3`` 也算——它自己取前缀）

    以前只按前缀查，调用方传完整代号时会一律返回 False，分派永远不成立。
    注意 ``OS-EX-1`` 也会返回 True（前缀一样），所以调用方还要再用
    :func:`cell_key` 卡一下形状。
    """
    code = str(stage_code or '').strip().upper()
    pre = code.split('-', 1)[0] if '-' in code else code
    return layout_of(pre) is not None


_CELL_RE = re.compile(r'^[A-Z][A-Z0-9]*-S-(\d+)$')
#: ``<前缀>-<数字>`` / ``<前缀>-<字母段>-<数字>``（DS-1 / DS-S-1 / DS-ST-1 / DS-EX-1）
_KEY_RE = re.compile(r'^([A-Z][A-Z0-9]*)-((?:[A-Z]{1,4}-)?\d+)$')


def cell_index(stage_code):
    """``OS-S-3`` → ``3``；不是 S 关的写法一律返回 0

    必须卡死 ``<前缀>-S-<数字>`` 这个形状：``rsplit('-', 1)`` 那种写法会把
    ``OS-EX-1`` 也解析成 1，于是挂 EX 关会被点成 S-1（同一张地图上的第一个
    格子）。宁可返回 0 让调用方跳过，也不能打错关。

    2026-12-02 起新布局（DS）的键不是纯数字，统一用 :func:`cell_key`；
    这个函数留着给老调用方和冒烟用。
    """
    m = _CELL_RE.match(str(stage_code or '').strip().upper())
    return int(m.group(1)) if m else 0


def cell_key(stage_code):
    """代号 → 布局 ``cells`` 的键（去掉活动前缀）

    ``OS-S-3`` → ``'S-3'``、``DS-ST-1`` → ``'ST-1'``、``DS-1`` → ``'1'``。
    不是这个形状的一律返回 ``''``（``1-7`` 这种主线关、``OS`` 这种没编号的）。

    为什么要单独一个函数：``cell_index`` 只认 ``-S-<数字>``，DS 的
    ``ST-1`` / ``1`` 全被它判成 0，分派就会退回 MaaCore 的 ClickStageName，
    然后在散点地图上一直找不到关卡、干等到超时（用户报「MAA 作业集卡住」）。
    """
    m = _KEY_RE.match(str(stage_code or '').strip().upper())
    return m.group(2) if m else ''


def stage_seq(code):
    """关卡代号 → 同活动内的推图顺序 ``(组, 序号)``

    组：ST(0) → TR(1) → 普通关(2) → EX(3) → S(4)。资源包里有这批关时优先用
    ``resources.flow_key``（带解锁链，TR 会插到对应基础关后面）；这里只是兜底。

    为什么要兜底：新活动开服当天资源包还没同步，``flow_key`` 一个都查不到，
    作业行就按作业站接口那一坨顺序原样跑——2026-12-02 用户截图里 DS-7 排在
    DS-1 前面，跑图先点还没解锁的关，第一关就卡住。
    """
    m = re.match(r'^[A-Z][A-Z0-9]*-(?:([A-Z]{1,4})-)?(\d+)$',
                 str(code or '').strip().upper())
    if not m:
        return (9, 999)
    seg, num = (m.group(1) or ''), int(m.group(2))
    return ({'ST': 0, 'TR': 1, '': 2, 'EX': 3, 'S': 4}.get(seg, 5), num)


def sort_rows(rows):
    """作业行按推图顺序排：ST-1 → TR-1 → DS-1 → DS-2 → … → EX → S

    **不能保持接口顺序**：作业站返回的是按热度 / 时间混排，同一活动的关会
    交错（用户 2026-12-02 截图：DS-7、DS-8、DS-6、DS-5、DS-4、DS-1、DS-2）。
    散点地图是一关一关点进去的，顺序错了就会先去点没解锁的格子，白报一串失败。

    优先用资源包的 ``flow_key``（带解锁链，TR 插在对应基础关后面）；但这批行
    里只要有一个关查不到（新活动刚开、剧情关不在 flow 里），就整体退回
    :func:`stage_seq` 的固定顺序——混着用两种键排出来的顺序是不可解释的。
    """
    from . import resources
    info = []
    for i, row in enumerate(rows):
        code = str(row.get('stage_name') or '')
        pre = code.split('-', 1)[0].upper() if '-' in code else code.upper()
        st = resources.stage_by_code(code) or {}
        sid = st.get('stageId') or code
        info.append((i, row, pre, resources.flow_key(sid)))
    complete = all(fk[1] < 1e9 for _i, _r, _p, fk in info)
    if complete:
        def key(t):
            i, row, pre, fk = t
            return (pre, fk[0], fk[1], stage_seq(str(row.get('stage_name') or '')),
                    1 if row.get('is_raid') else 0, i)
    else:
        def key(t):
            i, row, pre, _fk = t
            return (pre, stage_seq(str(row.get('stage_name') or '')),
                    1 if row.get('is_raid') else 0, i)
    return [t[1] for t in sorted(info, key=key)]


def sort_codes(codes):
    """关卡代号列表按推图顺序排（和 :func:`sort_rows` 同一套键）

    整图活动（DS）的作业集是**按顺序**交给 MAA 的，MaaCore 的多作业链一条接
    一条跑；顺错了就会先点还没解锁的关、卡在那一关反复重试。预检
    （``stageplan.review``）和作业站返回的顺序都不保证是推图顺序，所以交给
    MAA 之前统一过一遍这里。

    2026-12-02 用户报：「挂完教程关卡，不是挂 DS-1，而是 DS-3」——预检按
    flow_key 排的时候拿错了同名代号（老活动 act1dp 也有 DS-1/DS-2），排序键
    一乱就从 DS-3 开始。``stageplan.stage_index`` 已经改成取最新活动，这里再
    兜一层，保证进 MAA 的顺序就是 ST → TR → 普通关 → EX → S。
    """
    out = [str(c) for c in (codes or []) if str(c or '').strip()]
    if len(out) < 2:
        return out
    return [r['stage_name'] for r in sort_rows([{'stage_name': c} for c in out])]


def node_kind(prefix, key):
    """布局里这一格是什么类型：``'story'``（剧情关）/ ``''``（普通关）"""
    lay = layout_of(prefix) or {}
    spec = (lay.get('cells') or {}).get(str(key)) or {}
    return str(spec.get('kind') or '')


def cells_of(data, prefix):
    """截图上认得出的格子 → ``{键: (像素x, 像素y)}``

    只返回**真的认到**的：未解锁的关卡游戏不画按钮，这里自然就没有它。
    """
    lay = layout_of(prefix)
    if not lay or not data:
        return {}
    out = {}
    for key, spec in (lay.get('cells') or {}).items():
        if isinstance(spec, dict):
            _x, _y, _sc = _hit(data, spec.get('tpl'), spec.get('roi'))
        else:
            _x, _y, _sc = _hit(data, spec)
        if _x:
            out[str(key)] = (_x, _y)
    return out


def is_here(data, prefix):
    """这一帧是不是散点关卡界面

    认到任意一个格子，或者认到 ``map`` 锚（DS 的「小仙女们的赠礼」横幅）就算。
    只用格子当判据不行：剧情关打完节点就消失、战斗关又还没标定，那时人明明
    站在地图上却被判成「不在」，导航会多绕一圈再报个假错误。
    """
    lay = layout_of(prefix) or {}
    if data and lay.get('map') and _hit(data, lay['map'])[0]:
        return True
    return bool(cells_of(data, prefix))


def in_formation(data, prefix):
    """这一帧是不是干员编队页（右上是返回/快捷编队，右下是竖条「开始行动」）"""
    lay = layout_of(prefix)
    if not lay:
        return False
    return bool(_hit(data, lay.get('formation'))[0])


def has_detail(data, prefix):
    """右侧关卡详情面板是不是展开着（「开始行动」/「开始突袭」/「开始剧情」在就是）

    ``back_to_cells`` 用它当「还没回到干净界面」的判据：详情面板展开时格子
    照样认得出，光看 ``is_here`` 会误判成「已经回来了」，于是下一关点在面板上。
    """
    lay = layout_of(prefix)
    if not lay:
        return False
    return bool(_hit(data, lay.get('start'))[0]
                or _hit(data, lay.get('start_raid'))[0]
                or _hit(data, lay.get('story'))[0])


# ---------------------------------------------------------------- 界面动作
def _wait(touch, cond, log, timeout=10.0, step=1.0, what=''):
    """反复截图直到 ``cond(data)`` 成立；返回 ``(成立, 最后一帧)``"""
    t0 = time.time()
    data = b''
    while time.time() - t0 <= timeout:
        data = touch.shot()
        if data and cond(data):
            return True, data
        time.sleep(step)
    if what:
        log('等了 %.0f 秒，%s还没出现' % (timeout, what))
    return False, data


def open_stage(touch, prefix, key, raid, log=None, pos=None, timeout=12.0):
    """点开某一关到**编队界面**，返回 ``(ok, 说明)``

    ``key`` 是布局 ``cells`` 的键（``'S-3'`` / ``'1'``，见 :func:`cell_key`）。

    流程：点格子 → 等详情面板 → （突袭：点「突袭模式」等「开始突袭」出现）
    → 点开始 → 等编队页。

    ``pos`` 是进来时认到的坐标。**多关连续跑一定要传**：详情面板一展开整屏
    会蒙一层暗色，模板分数从 0 涨到 11 分上下，这时重新识别会把「有」看成
    「没有」（实测 S4 就是这样被判成没解锁）。

    没解锁 / 点空了的表现是**详情面板不出现**，这里如实返回 False，调用方跳过
    这一关继续下一关——不在这里重试，因为再点还是一样的结果。
    """
    log = log or (lambda *_: None)
    lay = layout_of(prefix)
    if not lay:
        return False, '「%s」没有散点关卡的标定' % (prefix or '?')
    if pos:
        x, y = pos
    else:
        data = touch.shot()
        cells = cells_of(data, prefix)
        if str(key) not in cells:
            return False, '这一关的按钮没认到（没解锁，或者活动 UI 改版了）'
        x, y = cells[str(key)]
    log('点 %s-%s（识别坐标 %d,%d）' % (prefix, key, x, y))
    touch.tap_px(x, y)

    def _detail(d):
        return bool(_hit(d, lay['start'])[0] or _hit(d, lay['start_raid'])[0])

    ok, data = _wait(touch, _detail, log, timeout=timeout, what='关卡详情面板')
    if not ok:
        return False, '点了没反应，关卡详情没出来（多半是没解锁）'

    if raid:
        if _hit(data, lay['start_raid'])[0]:
            log('已经是突袭难度')
        else:
            rx, ry, rsc = _hit(data, lay['raid'])
            if not rx:
                return False, '没认出「突袭模式」按钮（%.0f 分）' % rsc
            log('切突袭难度（%.1f 分）' % rsc)
            touch.tap_px(rx, ry)
            ok, data = _wait(touch, lambda d: bool(_hit(d, lay['start_raid'])[0]),
                             log, timeout=timeout, what='「开始突袭」按钮')
            if not ok:
                return False, '点了「突袭模式」但「开始突袭」没出来'
        btn = lay['start_raid']
    else:
        btn = lay['start']

    bx, by, bsc = _hit(data, btn)
    if not bx:
        return False, '没认出开始按钮（%.0f 分）' % bsc
    log('点「%s」（%.1f 分）' % ('开始突袭' if raid else '开始行动', bsc))
    touch.tap_px(bx, by)
    ok, _data = _wait(touch, lambda d: in_formation(d, prefix), log,
                      timeout=timeout + 8, what='干员编队界面')
    if not ok:
        return False, '点开始后没进到编队界面（理智不够 / 关卡未开放？）'
    log('已进到编队界面，交给 MAA 单作业模式')
    return True, ''


def open_story(touch, prefix, key, log=None, pos=None, timeout=15.0):
    """过掉一个剧情关：点开 → 开始剧情 → 跳过 → 确认 → 收掉奖励弹窗

    剧情关（``DS-ST-1`` 这种）点进去不是编队页，而是一段剧情。MaaCore 既不会
    点「开始剧情」也不会跳过（它只认关卡列表和作战），所以这一步归我们。

    2026-12-02 在官服真机（1920×1080）上按这个顺序实测走通：
    点黑条 → 右侧 REC 详情卡 →「开始剧情」→ 黑底剧情页 →「跳过 ▶」→
    「是否跳过剧情?」的圆圈勾 → 可能弹「获得物资」→ 回散点地图。
    """
    log = log or (lambda *_: None)
    lay = layout_of(prefix)
    if not lay:
        return False, '「%s」没有散点关卡的标定' % (prefix or '?')
    if not lay.get('story'):
        return False, '这条布局没写剧情按钮模板（story）'
    if pos:
        x, y = pos
    else:
        data = touch.shot()
        cells = cells_of(data, prefix)
        if str(key) not in cells:
            return False, '这个剧情关的按钮没认到（已经打过，或者 UI 改版了）'
        x, y = cells[str(key)]
    log('点剧情关 %s-%s（识别坐标 %d,%d）' % (prefix, key, x, y))
    touch.tap_px(x, y)

    ok, data = _wait(touch, lambda d: bool(_hit(d, lay['story'])[0]),
                     log, timeout=timeout, what='「开始剧情」面板')
    if not ok:
        # 打过勾的剧情节点还留在图上、模板照样认得出，但点开只有回顾，
        # 没有「开始剧情」——这种情况如实说「多半已经看过」，别报成识别坏了
        return False, '没等到「开始剧情」按钮（这一关多半已经看过了）'
    sx, sy, ssc = _hit(data, lay['story'])
    log('点「开始剧情」（%.1f 分）' % ssc)
    touch.tap_px(sx, sy)

    # 进剧情页。**也接受「已经回到地图」**：看过的剧情游戏会自动跳过，
    # 这时等「跳过」按钮一定超时，白报一个失败。
    def _story_page(d):
        return bool(_hit(d, lay.get('skip'))[0]) or is_here(d, prefix)

    ok, data = _wait(touch, _story_page, log, timeout=timeout + 8,
                     what='剧情界面')
    if not ok:
        return False, '没进到剧情界面'
    if not _hit(data, lay.get('skip'))[0]:
        log('%s-%s 的剧情游戏自己跳过了（之前看过），直接回地图' % (prefix, key))
        return True, ''
    kx, ky, ksc = _hit(data, lay['skip'])
    log('点「跳过」（%.1f 分）' % ksc)
    touch.tap_px(kx, ky)

    ok, data = _wait(touch, lambda d: bool(_hit(d, lay.get('skip_ok'))[0]),
                     log, timeout=timeout, what='「是否跳过剧情」确认框')
    if not ok:
        return False, '没等到「是否跳过剧情」确认框'
    yx, yy, ysc = _hit(data, lay['skip_ok'])
    log('确认跳过剧情（%.1f 分）' % ysc)
    touch.tap_px(yx, yy)

    # 跳过之后可能弹「获得物资」，也可能直接回地图：给几轮机会，认到地图就停
    for _i in range(4):
        time.sleep(2.0)
        data = touch.shot()
        if not data:
            break
        gx, gy, gsc = _hit(data, lay.get('got_ok'))
        if gx:
            log('收掉「获得物资」弹窗（%.1f 分）' % gsc)
            touch.tap_px(gx, gy)
            continue
        if is_here(data, prefix):
            log('%s-%s 剧情过完了' % (prefix, key))
            return True, ''
    return False, '剧情跳过了，但没回到散点地图'


def run_stories(touch, prefix, log=None, rounds=4, only=None):
    """把地图上还挂着的剧情关依次过掉（只跳剧情，不打关）→ 过了几个

    **「先过剧情、再谈跑图」**：DS 的正式关要一道道解锁，ST-1 不过掉后面全是
    空气。用户 2026-12-02 的原话是「美梦时间点进去，需要过关 DS-ST-1 才会显示
    DS-TR-1」——解锁链是游戏定的，我们替用户把剧情关的点击做掉；教学关和战斗
    关交给 MAA（或用户自己），这里不碰。

    ``only`` 收窄到指定的键（DS 只要 ``('ST-1',)``）：用户 2026-12-02 的要求是
    「只需要帮助用户完成 DS-ST-1 剧情关卡，然后就挂 ST 的作业集合」，后面挂着
    的剧情节点别再自作主张去点（点开只有回顾，白等十几秒）。不传就是老行为：
    这张图上有几个剧情关就过几个（OS 那种全剧情地图）。

    只做认得出的剧情关：没标定、或者已经打过的都不在 ``cells_of`` 里。
    """
    log = log or (lambda *_: None)
    lay = layout_of(prefix)
    if not lay:
        return 0
    only = {str(k) for k in only} if only else None
    done = 0
    seen = set()        # 试过就不再试：已通关的节点还留在图上，认得出但点进去没有按钮
    for _r in range(rounds):
        data = touch.shot()
        if not data or not is_here(data, prefix):
            break
        cells = cells_of(data, prefix)
        todo = [k for k in cells
                if node_kind(prefix, k) == 'story' and k not in seen
                and (only is None or k in only)]
        if not todo:
            break
        moved = False
        for k in todo:
            seen.add(k)
            ok, why = open_story(touch, prefix, k, log, pos=cells.get(k))
            if ok:
                done += 1
                moved = True
            else:
                log('剧情关 %s-%s 没过成：%s' % (prefix, k, why))
        if not moved:
            # 认得到但一个都过不了，再来一轮也是同样结果
            break
        # 过完一段剧情可能立刻冒出下一段，重新截图再扫
    return done


def back_to_cells(touch, prefix, log=None, rounds=6, step=2.0):
    """打完点一下回散点关卡界面，返回是否回到

    单作业模式不点结算页（见模块注释），所以这里替它点：结算页 → 「行动结束」
    → 关卡界面要连点两下。每点一下都截图确认，认到格子就停手，不多点。
    """
    log = log or (lambda *_: None)
    for i in range(rounds):
        data = touch.shot()
        if data and is_here(data, prefix) and not has_detail(data, prefix):
            if i:
                log('已回到散点关卡界面')
            return True
        touch.tap(*_SAFE_TAP)
        time.sleep(step)
    data = touch.shot()
    if data and is_here(data, prefix) and not has_detail(data, prefix):
        log('已回到散点关卡界面')
        return True
    log('点了 %d 下还没回到散点关卡界面' % rounds)
    return False


#: 结算页「点一下继续」的位置（1280 口径）。放在屏幕中间偏下：结算页任何位置
#: 都能推进（用户 2026-11-22 实测），偏下还能避开顶部的活动入口。
_SAFE_TAP = (640, 400)
