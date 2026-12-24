# -*- coding: utf-8 -*-
"""作业站（prts.plus）搜索 + 干员匹配

匹配算法复刻作业站前端 models/operatorMatcher.ts：
    练度：把「精英阶段 + 等级」折算成进度分再比较（不是逐项死比）
    技能：requirements.skill_level >= 8 看专精（10 = 专三），否则看技能等级 1~7
    模组：module > 0 时只要求该模组已解锁（等级 >= 1）
    人数：> 13 人或缺 2 人以上 → blocked
"""
from __future__ import annotations

import io
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from . import applog, resources, settings
from .net import err_body

API = 'https://prts.maa.plus/copilot'
UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) MAA-PRTS/1.0'}

MAX_LEVELS = {0: (30, 0, 0), 1: (30, 0, 0), 2: (30, 0, 0), 3: (40, 55, 0),
              4: (45, 60, 70), 5: (50, 70, 80), 6: (50, 80, 90)}

MODES = ('ready', 'borrow', 'train', 'blocked')
MODE_CN = {'ready': '可直接抄', 'borrow': '差一人可借', 'train': '需补练度', 'blocked': '打不了'}
# 推荐排序算法（跟账号存的 preferAlgo 对应；顺序同下拉展示）：
#   fewer  少人优先：ready/borrow 同级，人数（0~4 同档）→ 干员权重 → 评分 → 浏览量
#   single 单核优先：阵容只有一个六星的排前面（萌新最容易抄），再评分/浏览/人数
#   rating 好评量优先：评分 → 浏览量 → 阵容人数（用的人多说明稳定）——默认
ALGOS = ('fewer', 'single', 'rating')
DEFAULT_ALGO = 'rating'

# 「可直接抄」要压过「差一人可借」所需的评分（作业站 0~10 星）。低于这条线
# 就按评分一起排——低分的全齐作业不该占住最优推荐（见 rank_key / mode_band）
READY_MIN_RATING = 9

# 少人优先的干员权重：六星逐个记在 resources/oper-weights.json（用户手工调），
# 六星以外的星级固定——数值大=阵容质量高（排序时取负进键）：
#   五星 -3、四星 -1、三星 +1、一星/二星 +3（低星作业容易凑、要求低）
_STAR_WEIGHT = {5: -3, 4: -1, 3: 1, 2: 3, 1: 3}

# 作业站 v1 老作业的 opers 没有 requirements，练度要求完全未知——当时的默认
# 假设就是「练度拉满」。压级号照这种判定会直接被打不了，所以没写练度的条目
# 按星级补一个保守默认要求（用户定的规则）：
#   六星精二 60 级 + 技能专三（skill_level 9）
#   五星/四星精一 60 级 + 技能 7 级
#   三星精一 55 级 + 技能 7 级
#   一星/二星精零 30 级，无技能要求
# 配置不够的号会被判成「需补练度」，再由 _collect_rows 的 pass 规则滤掉。
# skill_level 沿用作业站语义：>= 8 看对应技能的专精（9 = 专三），1~7 看技能等级。
DEFAULT_REQ = {
    6: {'elite': 2, 'level': 60, 'skill_level': 9},
    5: {'elite': 1, 'level': 60, 'skill_level': 7},
    4: {'elite': 1, 'level': 60, 'skill_level': 7},
    3: {'elite': 1, 'level': 55, 'skill_level': 7},
    2: {'elite': 0, 'level': 30},
    1: {'elite': 0, 'level': 30},
}

# 作业里的 difficulty 字段是位标志（MAA CopilotModel.DifficultyFlags）：
#   0/缺失 = 未标注（MAA 按普通处理）、1 = 普通、2 = 突袭、3 = 普通与突袭兼容
DIFF_NORMAL, DIFF_RAID = 1, 2
DIFF_CN = {DIFF_NORMAL: '普通', DIFF_RAID: '突袭', DIFF_NORMAL | DIFF_RAID: '通用'}

# 好评率门槛（用户规则）用连续函数代替硬分档：评价量 n（like+dislike）越多，
# 要求的好评率越高。对数曲线锚在 (5, 65%) 和 (100, 85%) 两点，中间平滑过渡
# （n=20 处 ≈74.3%，与原分段规则的 75% 档基本重合）；n>100 封顶 85%，评价量
# 再大也不加码；n<5 没有统计意义，不按好评率筛。
# 作业站列表接口每条直接带 like/dislike 原始计数；返回的 rating_ratio 是
# 四舍五入到 1 位小数的点赞率（0.995 也显示 1.0），判不了高门槛档，自己算。
RATING_LO, RATING_HI = 0.65, 0.85
RATING_N_MIN, RATING_N_MAX = 5, 100


def difficulty_flags(content) -> int:
    """把作业的 difficulty 规范成位标志：至少含普通或突袭之一"""
    try:
        raw = int((content or {}).get('difficulty') or 0)
    except (TypeError, ValueError):
        raw = 0
    if raw <= 0:                      # 老作业没有这个字段，按普通算（跟 MAA 一致）
        return DIFF_NORMAL
    flags = 0
    if raw & DIFF_NORMAL:
        flags |= DIFF_NORMAL
    if raw & DIFF_RAID:
        flags |= DIFF_RAID
    return flags or DIFF_NORMAL


def difficulty_text(flags: int) -> str:
    return DIFF_CN.get(flags, '普通')


def entry_variants(flags: int, variant=None, stage_name=None) -> list:
    """作业集条目在 MAA 里要写成哪几条（返回 IsRaid 列表）

    variant='normal'/'raid' 是从「普通 / 突袭」那一行加的，只写对应那一条
    （选了突袭就一定是 IsRaid=true，不再看作业自己的位标志）；
    不带 variant（卡片、详情弹窗）沿用 MAA 的做法，按作业自身的难度标志展开。

    stage_name（作业自己的关卡 id）是最终裁判，覆盖上面的位标志：
      #s 结尾（15+ 章险地）→ 一条 IsRaid=true。MaaCore 在 15+ 章点
        ChangeToRaidDifficulty/RaidConfirm 切的就是险地（StageNavigationTask
        的 PostStageNormalHard 模式），位标志反而经常没标（作者只写了 #s id）；
      easy_/tough_ 开头（简单/磨难）→ 一条 IsRaid=false。这两档没有 raid 概念，
        位标志是几都只写一条，免得标了通用位的磨难作业被展开成两条。
    """
    if stage_name:
        if str(stage_name).endswith('#s'):
            return [True]
        if str(stage_name).startswith(('easy_', 'tough_')):
            return [False]
    if variant == 'raid':
        # 用户 / 前端明确选了突袭这一行：就写突袭。以前这里还要看作业自身的
        # 难度位标志（`flags & DIFF_RAID`），通用位或标漏的作业会被**静默写成
        # 普通**——用户 2026-11-19 报「选了突袭还是只打普通」就是这条。
        # 能不能真进去由 maaplan.prepare_copilot 保证：同一关前面垫一条普通。
        return [True]
    if variant == 'normal':
        return [False]
    out = [False] if flags & DIFF_NORMAL else []
    if flags & DIFF_RAID:
        out.append(True)
    return out

_cache = {}
_cache_lock = threading.Lock()
CACHE_TTL = 600


def _http_json(url, timeout=40, retries=3):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            # 4xx/5xx 不重试；响应体落 app.log 再抛——搜索/预下载报障时
            # 作业站返回的 code/message 是第一现场
            u = urllib.parse.urlsplit(url)
            applog.log('[作业站] HTTP %s GET %s %s' % (
                e.code, u.netloc + u.path, err_body(e) or '（无响应体）'))
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
            if i == retries - 1:
                raise
            time.sleep(1.2 * (i + 1))
    raise last


def _query(**params):
    p = {'page': 1, 'limit': 50, 'orderBy': 'hot', 'desc': 'true'}
    p.update({k: v for k, v in params.items() if v is not None})
    url = API + '/query?' + urllib.parse.urlencode(p)
    d = _http_json(url)
    return (d or {}).get('data') or {}


def norm(name):
    return re.sub(r'\s+', '', str(name or ''))


# ---------------------------------------------------------------- 干员替换（#92）
# 作业站的老作业经常点名塞雷娅这类开服六星，后来的号未必有、或练度跟不上。
# 这里按「干员名 + 技能号」硬编码一批替换规则，分两档：
#   force    强制替换：账号里有替补且练度等价（按被替条目的要求判，见
#            sub_rule_for）就换——原干员有没有、达不达标都不看
#   fallback 可替：原干员缺卡或练度不足时才用替补顶上（目前没有条目）
# 只做单向：反向（作业要黍1 用塞1 顶）不做，需要时加一条新规则即可。
# 匹配侧（match_operation / detail_opers）与写 MAA 侧（apply_substitutions）
# 都走 sub_rule_for 这同一个判定，两边口径不会漂。
SUB_RULES = [
    # 塞雷娅 1 技能（奶盾）由 黍 1 技能顶替：黍是上位替代，练度等价就强制换
    {'from': '塞雷娅', 'from_skill': 1, 'to': '黍', 'to_skill': 1, 'kind': 'force'},
]


def sub_rule_for(op, owned_map, siblings=()):
    """作业条目命中的替换规则（None = 不换）。

    命中条件：条目名 + 技能号与规则一致（MaaCore 里 skill 缺省是 0＝不指定
    技能，所以只有显式写了技能号的条目才参与替换），且账号拥有替补、替补按
    **这条目的要求**判定达标（等价练度）。force 档到此即命中；fallback 档还
    要原干员本身不可用（缺卡或练度不足）才顶上。

    siblings 是同一容器（顶层 opers / 同一个 group）里已点名的干员：替补已经
    在里面就不换，否则会把一份作业写出两个同名条目（同位置重复部署）。
    """
    if not owned_map or not isinstance(op, dict):
        return None
    name = norm(op.get('name'))
    try:
        skill = int(op.get('skill') or 0)
    except (TypeError, ValueError):
        return None
    named = {norm(s) for s in siblings if s}
    owned = owned_map.get(name)
    for r in SUB_RULES:
        if name != norm(r['from']) or skill != r['from_skill']:
            continue
        if norm(r['to']) in named:
            continue
        sub = owned_map.get(norm(r['to']))
        if not sub or not req_met(op, sub):
            continue                     # 替补没有 / 练度不等价 → 不换
        if r['kind'] == 'force':
            return r
        if not owned or not req_met(op, owned):
            return r                     # 可替：原干员不可用才顶上
    return None


def sub_brief(rule):
    """规则 → 前端标注用的短结构（名字 + 技能号），没命中返回 None"""
    if not rule:
        return None
    return {'name': rule['to'], 'skill': rule['to_skill']}


# ---------------------------------------------------------------- 匹配
def progress_score(rarity, elite, level):
    lv = MAX_LEVELS.get(int(rarity or 6), MAX_LEVELS[6])
    score = max(1, int(level or 0))
    for i in range(int(elite or 0)):
        score += lv[i] if i < len(lv) else 0
    return score


def infer_elite(rarity, level, elite):
    if elite is not None:
        return int(elite)
    lv = MAX_LEVELS.get(int(rarity or 6), MAX_LEVELS[6])
    e = 0
    while e < len(lv) - 1 and int(level or 0) > lv[e]:
        e += 1
    return e


def effective_req(op, rarity, strict_skill=True):
    """作业条目的实际练度要求。

    v1 老作业没写 requirements（或只写了技能/模组没写练度）时，按星级补默认
    （练度 + 技能等级，见 DEFAULT_REQ）：返回的 dict 带 `implied: True` 标记，
    前端据此显示「默认」而不是当成作者标注。

    strict_skill=False 用于「账号根本没有技能/专精/模组数据」的情况（MAA 本地
    识别导入的账号）：这些维度不判定，也就不该出现在要求里，否则用户会看到
    一条永远满足不了的「专三」，却完全不知道是数据缺失导致的。
    """
    r = op.get('requirements') or {}
    if r.get('elite') is None and r.get('level') is None:
        # 默认垫底、作者值优先：dict(r, **DEFAULT) 会把条目里已写明的键盖掉
        # （只写了 skill_level: 7 的六星会被默认的 9 顶掉，还被标成「默认」）；
        # 显式写了 null 的键当未写，让默认值补位
        given = {k: v for k, v in r.items() if v is not None}
        r = {**DEFAULT_REQ.get(int(rarity or 6), DEFAULT_REQ[6]), **given, 'implied': True}
    if not strict_skill:
        r = {k: v for k, v in r.items()
             if k not in ('skill_level', 'skillLevel', 'module')}
    return r


def req_met(req, owned):
    """req 是作业里的干员条目，requirements 是它的练度要求。
    注意：技能序号 `skill` 在条目顶层，不在 requirements 里。

    账号没有技能数据时（owned['skillKnown'] 为 False）只比精英化 / 等级：
    MAA 干员识别拿不到技能等级、专精、模组，按「未知」处理会把这些账号的
    作业全判成需补练度；这里选择妥协，技能与模组一律当已拥有（见
    operbox.build_chars 的数据源上限说明）。
    """
    skill_known = bool(owned.get('skillKnown', True))
    r = effective_req(req, owned.get('rarity'), strict_skill=skill_known)
    elite, level = r.get('elite'), r.get('level')
    if elite is not None or level is not None:
        rl = int(level or 1)
        re_ = infer_elite(owned['rarity'], rl, elite)
        if progress_score(owned['rarity'], owned['elite'], owned['level']) < \
                progress_score(owned['rarity'], re_, rl):
            return False
    sl = r.get('skill_level', r.get('skillLevel'))
    if sl is not None:
        sl = int(sl)
        if sl >= 8:
            idx = int(req.get('skill') or r.get('skill') or 1) - 1
            mv = owned['masteryLevels'][idx] if 0 <= idx < len(owned['masteryLevels']) else None
            if mv is None or mv < sl - 7:
                return False
        elif int(owned.get('mainSkillLevel') or 0) < sl:
            return False
    module = r.get('module')
    if module is not None and int(module) > 0:
        if owned['moduleLevels'].get(int(module), 0) < 1:
            return False
    return True


def _group_ok(group, owned_map):
    members = [c for c in (group.get('opers') or []) if isinstance(c, dict)]
    named = [c.get('name') for c in members]
    cands = [c for c in members if norm(c.get('name')) in owned_map]
    if any(req_met(c, owned_map[norm(c.get('name'))]) for c in cands):
        return 'ready'
    # 组内没一个直接可用时再看替换：干员组「满足任一即可」，某个成员能被
    # 替补顶上（见 SUB_RULES）整个组就算齐（#92）
    if any(sub_rule_for(c, owned_map, named) for c in members):
        return 'ready'
    return 'train' if cands else 'missing'


def _group_label(g):
    return g.get('name') or ' / '.join(
        o.get('name', '') for o in (g.get('opers') or []) if isinstance(o, dict)) or '组合'


def match_operation(content, owned_map):
    # content 是站内用户上传的任意 JSON：结构不对（opers 是 dict、元素是
    # 字符串等）的条目跳过而不是让 AttributeError 沿线程池冒泡成整次搜索
    # 500（_pull 对解析失败容错，这里对结构同样设防，口径一致）（#55）
    if not isinstance(content, dict):
        content = {}
    opers = [o for o in (content.get('opers') or []) if isinstance(o, dict)]
    groups = [g for g in (content.get('groups') or []) if isinstance(g, dict)]
    missing, training, detail = [], [], []
    rmap = _rarity_by_name()
    six = 0
    wsum = 0.0

    # 替换规则按「同容器已点名」判重（替补已在阵容里就不换），顶层 opers 的
    # siblings 是全部具名干员（#92）
    top_names = [o.get('name') for o in opers]

    for op in opers:
        name = norm(op.get('name'))
        owned = owned_map.get(name)
        sub = sub_rule_for(op, owned_map, top_names)
        wsum += op_weight(norm(sub['to'])) if sub else op_weight(name)
        ok = bool(owned and req_met(op, owned)) or sub is not None
        if not owned and not sub:
            missing.append(op.get('name'))
        elif not ok:
            training.append(op.get('name'))
        if rmap.get(name) == 6:
            six += 1
        # v1 作业没写练度：detail 里也补上默认要求（带 implied 标记），让前端
        # 能解释「为什么判需补练度」，而不是一脸懵地显示「无特殊要求」
        req = effective_req(op, owned['rarity'] if owned else rmap.get(name),
                            strict_skill=bool(owned.get('skillKnown', True)) if owned else True)
        detail.append({
            'name': op.get('name'),
            'owned': bool(owned),
            'ok': ok,
            'elite': owned['elite'] if owned else None,
            'level': owned['level'] if owned else None,
            'mastery': owned['masteryLevels'] if owned else [],
            'req': req,
            'skill': op.get('skill'),
            'skillKnown': bool(owned.get('skillKnown', True)) if owned else None,
            # 命中替换时 ok=True 但账号里未必有原干员；sub 给前端在详情里
            # 标注「由黍1替换塞1」，列表卡片保持无感（#92）
            'sub': sub_brief(sub),
        })

    for g in groups:
        st = _group_ok(g, owned_map)
        if st == 'missing':
            missing.append(_group_label(g))
        elif st == 'train':
            training.append(_group_label(g))
        detail.append({'name': _group_label(g), 'group': True, 'owned': st != 'missing',
                       'ok': st == 'ready'})

    total = len(opers) + len(groups)
    if total > 13 or len(missing) >= 2:
        mode = 'blocked'
    elif len(missing) == 1:
        mode = 'train' if training else 'borrow'
    elif not training:
        # 走到这里 missing/training 均空——人全齐练度全达标，就是 ready。
        # 此前 13 人全齐标 borrow（「差一人可借」）与 missing=[] 自相矛盾；
        # MAA 侧语义也是 unmatched==1 才借人，全拥有不需要助战（#55）
        mode = 'ready'
    else:
        mode = 'borrow' if (len(training) == 1 and total < 13) else 'train'
    # 阵容权重均值（少人优先排序用）：只算 opers 里的具名干员，除以具名干员数
    weight = wsum / len(opers) if opers else 0.0
    return mode, missing, training, total, detail, six, weight


# 六星判定用：名字 → 1~6 星（character_table 的 rarity 是 0 起算，转成 1 起）。
# 按资源包 (version, fingerprint) 键控（同 _char_index）：热更新出新六星后
# 不能还按旧表把新干员当「认不出」（#50）
_RARITY = {'key': None, 'map': None}
_rarity_lock = threading.Lock()


def _rarity_by_name():
    pack = resources.pack()
    key = (pack.get('version'), pack.get('fingerprint'))
    with _rarity_lock:
        if _RARITY['map'] is None or _RARITY['key'] != key:
            m = {}
            for c in (resources.char_table() or {}).values():
                if isinstance(c, dict) and c.get('name'):
                    m[norm(c['name'])] = int(c.get('rarity') or 0) + 1
            _RARITY['map'] = m
            _RARITY['key'] = key
        return _RARITY['map']


# 六星权重表（resources/oper-weights.json，进程内缓存，文件换了自动重载）
_weight_lock = threading.Lock()
_weight_cache = {'data': None, 'mtime': 0}


def six_weights() -> dict:
    path = settings.weights_path()
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return {}
    with _weight_lock:
        c = _weight_cache
        if c['data'] is None or mtime != c['mtime']:
            try:
                with io.open(path, encoding='utf-8') as f:
                    c['data'] = {norm(k): float(v or 0)
                                 for k, v in (json.load(f) or {}).items()}
            except Exception:
                c['data'] = {}
            c['mtime'] = mtime
        return c['data']


def op_weight(name) -> float:
    """单个干员的权重：六星查表，其余按星级固定，认不出的 0（中性）"""
    r = _rarity_by_name().get(name)
    if r == 6:
        return six_weights().get(name, 0)
    return _STAR_WEIGHT.get(r, 0)


# ---------------------------------------------------------------- 账号 → owned
_SLOT = {'X': 1, 'Y': 2, 'A': 3, 'D': 4}


def _module_type(equip_id):
    ic = (resources.equip_table().get(equip_id) or {}).get('typeIcon') or ''
    ic = ic.lower()
    if not ic:
        return None
    if ic == 'original':
        return 'Original'
    return {'x': 'X', 'y': 'Y', 'd': 'D', 'a': 'A'}.get(ic.rsplit('-', 1)[-1])


def build_owned(snap):
    owned = {}
    for c in snap.get('chars') or []:
        if not c.get('name'):
            continue
        mods = {}
        for m in c.get('modules') or []:
            t = _module_type(m.get('id'))
            lv = int(m.get('level') or 0)
            if t in _SLOT and lv > 0:
                mods[_SLOT[t]] = max(mods.get(_SLOT[t], 0), lv)
        owned[norm(c['name'])] = {
            'name': c['name'],
            'rarity': int(c.get('rarity') or 6),
            'elite': int(c.get('elite') or 0),
            'level': int(c.get('level') or 0),
            'mainSkillLevel': int(c.get('skillLevel') or 0),
            'masteryLevels': [int(s.get('mastery') or 0) for s in (c.get('skills') or [])],
            'moduleLevels': mods,
            # 技能数据是否存在：MAA 本地识别导入的账号整块缺失（skills 是空数组），
            # 这种干员只比精英化/等级，技能与模组按已拥有处理（req_met 里判）
            'skillKnown': bool(c.get('skills')),
        }
    return owned


# ---------------------------------------------------------------- 作业
def _pull(params, pages=2, limit=50):
    """按参数翻页拉作业，返回 [{meta, content}]"""
    out, seen = [], set()
    for page in range(1, max(1, pages) + 1):
        try:
            d = _query(page=page, limit=limit, **params)
        except Exception:
            break
        rows = d.get('data') or []
        for o in rows:
            oid = o.get('id')
            if oid in seen:
                continue
            seen.add(oid)
            try:
                content = json.loads(o.get('content') or '{}')
            except Exception:
                continue
            out.append({'meta': o, 'content': content})
        if not d.get('has_next') or not rows:
            break
    return out


def _char_ban_map():
    """干员黑名单 → {归一化干员名: set(技能号)}。

    skills 为空 = 整个干员都屏蔽；只勾了技能号 = 只屏蔽要求该技能号的作业。
    与前端 ``charBL()/operHidden`` 同一口径。
    """
    st = settings.load()
    out = {}
    for row in (st.get('charBlacklist') or []):
        if isinstance(row, dict):
            name = norm(row.get('name'))
            skills = set()
            for s in (row.get('skills') or []):
                try:
                    skills.add(int(s))
                except (TypeError, ValueError):
                    pass
        else:
            name, skills = norm(row), set()
        if name:
            out[name] = skills
    return out


def _op_char_banned(op, ban):
    if not isinstance(op, dict):
        return False
    name = norm(op.get('name'))
    if name not in ban:
        return False
    skills = ban[name]
    if not skills:
        return True
    try:
        # 与前端 operHidden 一致：没写技能号的作业条目按 1 技能算
        skill = int(op.get('skill') or 0) or 1
    except (TypeError, ValueError):
        skill = 1
    return skill in skills


def _content_char_banned(content, ban):
    """作业是否依赖被干员黑名单屏蔽的干员

    顶层 opers 每个都必须满足：命中任一屏蔽条目就不推荐这份作业（单煌作业
    被拉黑后仍出现在结果里、卡片却什么干员都不显示，就是没滤这一层的 bug）。
    groups 是「满足任一即可」：只有整组都被屏蔽（一个能用的都没有）才滤。
    """
    if not ban or not isinstance(content, dict):
        return False
    opers = [o for o in (content.get('opers') or []) if isinstance(o, dict)]
    if any(_op_char_banned(o, ban) for o in opers):
        return True
    for g in (content.get('groups') or []):
        if not isinstance(g, dict):
            continue
        members = [o for o in (g.get('opers') or []) if isinstance(o, dict)]
        if members and all(_op_char_banned(o, ban) for o in members):
            return True
    return False


def _unban(items):
    """滤掉作者 / 作业 / 干员黑名单（设置里拉黑的人和作业）

    单独抽出来给关键词兜底那条路复用：它不经过 ``_fetch_ops_raw`` 的缓存，
    但黑名单口径必须一模一样，否则「拉黑了还从关键词里冒出来」。
    """
    st = settings.load()
    ban = set()
    for row in (st.get('authorBlacklist') or []):
        aid = str((row or {}).get('id') or '').strip() if isinstance(row, dict) else ''
        if aid:
            ban.add(aid)
    if ban:
        items = [i for i in items
                 if str((i['meta'].get('uploader_id') or '')).strip() not in ban]
    ban_ops = set(st.get('opBlacklist') or [])
    if ban_ops:
        items = [i for i in items if ('maa://%s' % i['meta'].get('id')) not in ban_ops]
    ban_chars = _char_ban_map()
    if ban_chars:
        items = [i for i in items
                 if not _content_char_banned(i.get('content') or {}, ban_chars)]
    return items


def fetch_ops(stage, pages=2, min_rating=0, force=False):
    """拉某个关卡的作业（出口滤掉作者 / 作业黑名单）。

    过滤包在 _fetch_ops_raw 外面：缓存里存的是全量，黑名单增删立即生效，
    不用等 10 分钟缓存过期。
    """
    items = _fetch_ops_raw(stage, pages=pages, min_rating=min_rating, force=force)
    return _unban(items)


def _fetch_ops_raw(stage, pages=2, min_rating=0, force=False):
    """拉某个关卡的作业（原始全量，含黑名单作者）。

    `levelKeyword` 只对作业站认识的关卡 id 生效；对 TR-x 这类关卡会退化成
    「返回全站热门」，所以必须用 stage_name 二次校验，再退回 document 搜索。
    """
    sid = stage['stageId']
    code = stage.get('code') or sid
    key = (sid, pages, min_rating)
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and not force and now - hit[0] < CACHE_TTL:
            return hit[1]

    only = lambda rows: [r for r in rows
                         if (r['content'].get('stage_name') or '') in (sid, code)]

    # TR / 塔关等 id 作业站不认，直接用代号搜；其余先按 id 查
    direct_by_code = sid.startswith(('tr_', 'lt_'))
    if direct_by_code:
        items = only(_pull({'document': code}, pages))
    else:
        items = only(_pull({'levelKeyword': sid}, pages))
        if not items:
            items = only(_pull({'document': code}, pages))

    items = [i for i in items if (i['meta'].get('rating_level') or 0) >= min_rating]

    with _cache_lock:
        _cache[key] = (now, items)
    return items


def required_rating(n) -> float:
    """评价量 n → 所需好评率：对数插值，见 RATING_* 常量注释。

    n<5 返回 0（不筛），n>=100 恒为 RATING_HI。
    """
    if n < RATING_N_MIN:
        return 0.0
    r = RATING_LO + (RATING_HI - RATING_LO) * \
        math.log(n / RATING_N_MIN) / math.log(RATING_N_MAX / RATING_N_MIN)
    return min(RATING_HI, r)


def rating_ok(meta) -> bool:
    """好评率门槛：like/(like+dislike) 达到 required_rating(评价量)。"""
    lk = int(meta.get('like') or 0)
    dk = int(meta.get('dislike') or 0)
    n = lk + dk
    if not n:
        return True
    return lk / n >= required_rating(n)


def difficulty_text_for(stage_name, flags):
    """写入日志/列表用的难度名：险地/磨难/简单按作业的 stageId 说，其余按位标志"""
    s = str(stage_name or '')
    if s.endswith('#s'):
        return '险地'
    if s.startswith('tough_'):
        return '磨难'
    if s.startswith('easy_'):
        return '简单'
    return difficulty_text(flags)


def _item(stage, item, mode, missing, training, total, detail, six=0, weight=0):
    meta = item['meta']
    content = item['content']
    doc = content.get('doc') or {}
    flags = difficulty_flags(content)
    # 险地行（stageId 以 #s 结尾）的作业位标志大多没标（作者只写了 #s id），
    # 展示与写入一律按险地处理
    if str(stage.get('stageId') or '').endswith('#s'):
        flags = DIFF_RAID
    return {
        'id': meta.get('id'),
        'copilotId': meta.get('id'),
        'rating': meta.get('rating_level') or 0,
        'views': meta.get('views') or 0,
        'title': doc.get('title') or '(无标题)',
        'details': (doc.get('details') or '')[:400],
        'uploader': meta.get('uploader') or doc.get('uploader') or '',
        'uploaderId': str(meta.get('uploader_id') or '').strip(),
        'total': total,
        'weight': round(weight, 4),
        'mode': mode,
        'difficulty': flags,
        'difficultyText': difficulty_text_for(stage.get('stageId'), flags),
        'difficultyCN': stage.get('difficultyCN') or '',
        'missing': missing,
        'training': training,
        'sixCount': six,
        'singleCore': six == 1,
        'opers': detail,
        'maaCode': 'maa://%s' % meta.get('id'),
        'stageId': stage['stageId'],
        'stageCode': stage['code'],
        'stageName': stage['name'],
        'speed': content.get('minimum_required') or '',
    }


def mode_band(row) -> int:
    """练度可行性的分档（越小越靠前），「可直接抄」不再无条件压过借人作业。

    用户规则（2026-11-16）：可直接抄只有在评分 >= READY_MIN_RATING 时才排在
    「差一人可借」前面。此前 mode 永远第一顺位，导致一格 3 分、一个人都不用借
    的低质作业占住「最优作业推荐」，而旁边 10 分的作业只要差一个助战就排到后面。

        0  可直接抄 且评分 >= 9   ← 唯一能压过借人作业的一档
        1  能打的：可直接抄但评分不够 / 差一人可借（同一档里按评分拼）
        2  需补练度
        3  打不了
    """
    m = row.get('mode')
    if m == 'ready':
        return 0 if (row.get('rating') or 0) >= READY_MIN_RATING else 1
    return MODES.index(m) if m in MODES else len(MODES)


def rank_key(row, algo=DEFAULT_ALGO):
    """推荐排序。先按 mode_band（可直接抄 9 分以上 > 其余能打的 > 需练度 >
    打不了），档内再按账号选的算法（见 ALGOS 注释）"""
    band = mode_band(row)
    if algo == 'fewer':
        # fewer：能打的那些档位里，少一人（助战顶上）不算劣势，先比人数
        # （0~4 折成同档，5 人起按实际人数），再比阵容权重均值（大者优先，
        # 取负进键）、评分、浏览
        t = row['total'] if row['total'] > 4 else 4
        return (band, t, -row.get('weight', 0), -row['rating'], -row['views'])
    if algo == 'single':
        return (band, 0 if row.get('singleCore') else 1,
                -row['rating'], -row['views'], row['total'])
    # rating（默认）：评分 → 浏览 → 人数；同分下可直接抄优先于借人
    return (band, -row['rating'], MODES.index(row['mode']) if row['mode'] in MODES else 9,
            -row['views'], row['total'])


def _rows_from_items(stage, items, owned_map, algo=DEFAULT_ALGO):
    """已拉回来的作业 → 打分后的行（好评率门槛 + pass 规则 + 排序）

    从 ``_collect_rows`` 里抽出来是为了关键词兜底复用：那条路的作业是
    ``document`` 全文搜出来的（一屏混着好几关），不能再按关卡去拉一遍。
    """
    rated = [it for it in items if rating_ok(it['meta'])]
    if rated:
        items = rated
    # 0 人作业（opers/groups 全空）只在 TR 关有意义（挂机解），其余关不参与推荐，
    # 全空时仍由下面的回退兜底
    allow_zero = str(stage.get('stageId') or '').startswith('tr_')
    rows, dropped = [], []
    for it in items:
        mode, missing, training, total, detail, six, weight = \
            match_operation(it['content'], owned_map)
        r = _item(stage, it, mode, missing, training, total, detail, six, weight)
        (dropped if (total == 0 and not allow_zero
                     or len(missing) >= 2 or len(training) >= 2) else rows).append(r)
    if not rows and dropped:
        rows = dropped
    rows.sort(key=lambda r: rank_key(r, algo))
    return rows


def _collect_rows(stage, owned_map, pages=2, min_rating=0, algo=DEFAULT_ALGO):
    """拉一个关卡的作业并打分（不截断，供普通/突袭两行共用）

    拉取后先按好评率门槛滤一轮（rating_ok，评价量太少的不筛），
    全不达标时退回不过滤（跟下面的 pass 规则一致，免得一关作业都不剩）；
    用户规则：0 人作业（仅 TR 关除外）、缺 ≥2 个干员、或练度不满足 ≥2 人
    的作业直接 pass（不推荐）；整关全被 pass 时同样退回不过滤。
    """
    items = fetch_ops(stage, pages=pages, min_rating=min_rating)
    return _rows_from_items(stage, items, owned_map, algo=algo)


def _pack_stage(stage, rows, limit=12):
    counts = {m: sum(1 for r in rows if r['mode'] == m) for m in MODES}
    return {
        'stage': stage,
        'total': len(rows),
        'counts': counts,
        'best': rows[0] if rows else None,
        'ops': rows[:limit],
    }


def stage_variants(stage, rows, limit=12):
    """把一个关卡的作业拆成展示行

    普通/突袭（0-9 章与活动）：有突袭版的关卡拆两行，通用作业（difficulty=3）
    两边都出现；没有突袭版的关卡只有一行（variant 固定 normal）。
    磨难/简单（10-14 章 easy_/tough_ 独立 id）：各自的关卡 id 已经决定了难度，
    不再按位标志筛，一行 variant=normal（写入 MAA 只落 IsRaid=false 一条）。
    险地（15+ 章 #s）：一行 variant=raid——写入 MAA 落 IsRaid=true，
    MaaCore 在 15+ 章正是用它切险地。
    """
    diff = stage.get('difficulty')
    if diff in ('easy', 'tough'):
        return [_pack_stage(dict(stage, variant='normal'), rows, limit=limit)]
    if diff == 'risky':
        return [_pack_stage(dict(stage, variant='raid'), rows, limit=limit)]
    if not stage.get('raid'):
        return [_pack_stage(dict(stage, variant='normal'), rows, limit=limit)]
    return [
        _pack_stage(dict(stage, variant='normal'),
                    [r for r in rows if r['difficulty'] & DIFF_NORMAL], limit=limit),
        _pack_stage(dict(stage, variant='raid'),
                    [r for r in rows if r['difficulty'] & DIFF_RAID], limit=limit),
    ]


def row_sort_key(packed):
    """结果行排序：先按关卡在游戏流程里的位置，同关内 磨难/险地 → 普通/标准
    （→ 突袭）→ 简单

    位置见 resources.flow_key：一章/一个活动内按流程先后，TR 教学关插到它
    解锁前置关的后面（搜 TL 时 TL-TR-1 在 TL-1 前面，不再是列表末尾）。
    10-14 章磨难、15+ 章险地是用户真正要打的主难度，行置顶；0-9 章的突袭
    变体跟在普通/标准行后面（普通→突袭的习惯顺序）；简单永远垫底。
    """
    st = packed['stage']
    rank = {'tough': 0, 'risky': 0, 'easy': 2}.get(st.get('difficulty'), 1)
    if st.get('variant') == 'raid':
        rank += 0.5
    return (resources.flow_key(st.get('stageId'))[:2], rank)


#: 关键词兜底：作业站的 ``document`` 是标题 / 简介全文搜，「结城理模组」这种
#: 不是关卡名的词只能靠它。网页上那个搜索框就是 document，旁边「关卡」下拉
#: 是 levelKeyword——两个一起传就是**强制锁定**（2026-11-26 用户截图：
#: 关键词「结城理模组」+ 关卡「4-3」→ 4 份全是这一关的模组作业）。
KW_PAGES = 3          # 纯关键词最多看几页（一页 50 条）
KW_STAGES = 12        # 兜底结果最多给几关，够点就行，别把整页刷满

# 关键词里可能夹着的关卡代号：4-3 / TL-10 / TL-S-4 / H8-4 / 12-20
_KW_CODE = re.compile(r'(?<![A-Za-z0-9])([A-Za-z]{1,4}(?:-[A-Za-z]{1,3})?-\d{1,2}'
                      r'|\d{1,2}-\d{1,2})(?![0-9])')


def split_keyword(keyword):
    """「结城理模组 4-3」→ ``('结城理模组', <4-3 的关卡行>)``

    用户只有一个输入框，而作业站是「关键词 + 关卡」两栏。所以这里把能认成
    关卡的那一段摘出来当锁定关卡，剩下的字当全文关键词；认不出关卡就原样
    返回 ``(keyword, None)``，走纯关键词。

    只认 ``resources.resolve`` 说得清的代号：``模组`` 这种两三个字的词不会被
    当成关卡，``4-3`` / ``TL-S-4`` 才会。
    """
    raw = str(keyword or '').strip()
    if not raw:
        return '', None
    for m in _KW_CODE.finditer(raw):
        code = m.group(1)
        try:
            r = resources.resolve(code)
        except Exception:                       # noqa: BLE001 资源包坏了别拖垮搜索
            continue
        if r.get('mode') not in ('stage', 'story') or not r.get('stages'):
            continue
        stage = next((s for s in r['stages'] if s.get('difficulty') == 'normal'),
                     r['stages'][0])
        rest = (raw[:m.start()] + ' ' + raw[m.end():]).strip()
        rest = re.sub(r'^[\s,，;；/|@、]+|[\s,，;；/|@、]+$', '', rest)
        return rest, stage
    return raw, None


def _stage_of_name(stage_name):
    """作业里的 ``stage_name`` → 结果行要的关卡字典（包里没有就现造一条）

    关键词搜出来的可能是资源包还没跟上的新活动（当期 EX / S 分区），
    这时没有代号也没有中文名，但作业本身是能抄的——照样给它一行，
    至少让用户看到「这关有作业」。
    """
    sid = str(stage_name or '').strip()
    if not sid:
        return None
    # 作业站写的是代号（DS-7），先按 stageId 查，再按代号查——只按 stageId
    # 查的话新活动的关全落进下面的兜底（没名字、排序键 1e9），列表顺序就成
    # 了作业站接口那一坨（2026-12-02 用户报「关卡顺序也不对」）
    row = resources.stage_detail(sid) or resources.stage_by_code(sid)
    if row:
        return row
    risky = sid.endswith('#s')
    return {'stageId': sid, 'code': sid, 'name': '', 'zoneId': '',
            'zoneName': '', 'zoneType': '', 'activity': '',
            'raid': False, 'difficulty': 'risky' if risky else 'normal',
            'difficultyCN': '险地' if risky else '',
            'danger': '', 'story': False, 'inferred': True}


def _pack_results(mode, title, keyword, collected, limit, keyword_mode=False):
    """``[(关卡, 行)]`` → 前端认的搜索结果结构"""
    results = []
    for s, rows in collected:
        results.extend(stage_variants(s, rows, limit=limit))
    if keyword_mode:
        # 关键词结果是跨关卡的清单，空行（比如某关的突袭一份作业都没有）
        # 摆出来只是噪音——活动视图里那些空行有「这档没作业」的含义，这里没有
        results = [r for r in results if (r.get('total') or 0) > 0]
    results.sort(key=row_sort_key)
    return {
        'mode': mode,
        'title': title,
        'keyword': keyword,
        'stages': results,
        # 这一段里的剧情关（同活动 / 同章）：结果区拿它提示「挂到那里会停」，
        # 不进结果行、不参与排序，也不去作业站查
        'stories': ([] if keyword_mode
                    else resources.stories_between([s for s, _ in collected])),
        # 「下一关」按钮的数据：按置顶行（用户正在看的难度视角）推进。
        # 关键词结果是一堆不相干的关，没有「下一关」这一说
        'next': (None if keyword_mode or not results
                 else resources.next_stage(results[0]['stage'])),
    }


def keyword_search(keyword, snap, pages=2, min_rating=0, limit=12):
    """中文 / 干员 / 模组这类**不是关卡名**的关键词 → 作业站全文搜兜底

    用户 2026-11-26 的原话：「搜索中文不能检索到对应关卡……我让 agent 帮我打
    模组任务，他一直会说没有模组任务的作业」。以前 ``resources.resolve`` 认不出
    就直接回 ``mode='unknown'``，界面一句「没有结果」、助手一句「搜不到作业」，
    而作业站上「结城理模组」有 16 份作业。

    两步（跟网页那颗搜索框 + 关卡下拉一一对应）：

      1. 关键词里认得出关卡（``结城理模组 4-3``）→ ``levelKeyword`` + ``document``
         一起传，**强制锁定**这一关；锁出来的作业一条都不剩才往下走；
      2. 认不出关卡 → 只传 ``document`` 全文搜，按作业自己的 ``stage_name``
         分组，一个关卡一行（就是网页上「全部关键词结果」那种列表）。
    """
    kw = str(keyword or '').strip()
    owned = build_owned(snap)
    algo = snap.get('preferAlgo')
    if algo not in ALGOS:
        algo = DEFAULT_ALGO
    doc, lock = split_keyword(kw)

    def _clean(items):
        items = _unban(items)
        if min_rating:
            items = [i for i in items
                     if (i['meta'].get('rating_level') or 0) >= min_rating]
        return items

    # ---- 1) 关键词 + 关卡：强制锁定 ----
    if lock:
        only = (lock['stageId'], lock.get('code') or '')
        items = _clean(_pull({'levelKeyword': lock['stageId'], 'document': doc},
                             pages=pages))
        items = [i for i in items
                 if (i['content'].get('stage_name') or '') in only]
        rows = _rows_from_items(lock, items, owned, algo=algo) if items else []
        if rows:
            title = ('%s %s' % (lock.get('code') or '', lock.get('name') or '')
                     ).strip() or lock['stageId']
            out = _pack_results('stage', title, kw, [(lock, rows)], limit)
            out['locked'] = {'keyword': doc, 'stage': lock.get('code') or ''}
            # 关键词锁定的结果不是「一条推图线」上的关，下一关没有意义
            out['next'] = None
            return out

    # ---- 2) 纯关键词：全文搜 → 按关卡分组 ----
    text = doc or kw
    items = _clean(_pull({'document': text}, pages=max(KW_PAGES, pages)))
    groups = {}
    for it in items:
        sid = str((it['content'] or {}).get('stage_name') or '').strip()
        if sid:
            groups.setdefault(sid, []).append(it)
    collected = []
    for sid, its in groups.items():
        stage = _stage_of_name(sid)
        if not stage:
            continue
        rows = _rows_from_items(stage, its, owned, algo=algo)
        if rows:
            collected.append((stage, rows))
    if not collected:
        return {'mode': 'unknown', 'title': '', 'keyword': kw, 'stages': []}

    collected.sort(key=lambda x: row_sort_key(
        stage_variants(x[0], x[1], limit=limit)[0]))
    total = sum(len(r) for _s, r in collected)
    nstage = len({(s.get('code') or s.get('stageId')) for s, _r in collected})
    out = _pack_results('keyword', '「%s」关键词（%d 关 / %d 份作业）'
                        % (text, nstage, total),
                        kw, collected[:KW_STAGES], limit, keyword_mode=True)
    out['note'] = ('这是作业站全文搜的结果（标题 / 简介里带「%s」的作业），'
                   '关卡不一定是同一个；想锁定某一关就再说一句关卡代号，'
                   '例如「%s 4-3」' % (text, text))
    return out


def search(keyword, snap, pages=2, min_rating=0, limit=12):
    res = resources.resolve(keyword)
    if res['mode'] == 'story':
        # 剧情关没有作业可抄，也不用去问作业站：把这张卡直接给前端，
        # 它渲染成「看剧情、不可挂机」，顺带告诉用户通关送一颗源石
        return {'mode': 'story', 'title': res['title'], 'keyword': keyword,
                'stages': [], 'story': res['stages'][0], 'stories': [],
                'next': None}
    if not res['stages']:
        # 资源包里没有：按代号规则推真实 stageId（当期活动的 EX / S 分区）。
        # **不再拿「全文搜第一条的 stage_name」顶**——那条路会把 TL-S-4
        # 认成 act55side_s02，挂 S-4 抄 S-2 的作业，用户看到的就是
        # 「说的和实际给我选择的关不一样」。推不出来就走关键词兜底
        # （「结城理模组」这类根本不是关卡名的词，2026-11-26 用户要求）：
        # 作业站那边有全文搜，别直接回一句「搜不到」。
        inf = resources.infer_stage(keyword)
        if not inf:
            return keyword_search(keyword, snap, pages=pages,
                                  min_rating=min_rating, limit=limit)
        res = {'mode': 'stage',
               'title': '%s %s' % (keyword.strip().upper(),
                                   inf.get('zoneName') or ''),
               'keyword': keyword, 'stages': [inf]}

    owned = build_owned(snap)
    # 排序算法跟账号存（用户在搜索框旁的下拉里选）：不再按干员数自动判萌新号
    algo = snap.get('preferAlgo')
    if algo not in ALGOS:
        algo = DEFAULT_ALGO
    stages = res['stages']
    workers = min(8, max(1, len(stages)))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        collected = list(ex.map(
            lambda s: (s, _collect_rows(s, owned, pages=pages, min_rating=min_rating,
                                        algo=algo)),
            stages))

    # 有突袭版的关卡拆成两行：普通一行、突袭一行，通用作业（difficulty=3）
    # 在两边都出现；没有突袭版的关卡只有一行。主线难度变体（简单/磨难/险地）
    # 是独立关卡 id，天然各成一行，排序见 row_sort_key。
    return _pack_results(res['mode'], res['title'], res['keyword'],
                         collected, limit)


def suggest_authors(name, timeout=10):
    """按名字反查作业站作者：document 全文搜一页 → 聚合名字匹配的作者

    作业站没有公开的「按名搜用户」接口，但作者名几乎都会署在自己作业的
    标题 / 简介里，document 搜一页（100 条）再按 meta.uploader 过滤聚合
    就够黑名单选人用了。id 是唯一键，count 是这次搜索结果里的命中份数。
    """
    q = str(name or '').strip()
    if not q:
        return []
    try:
        items = _pull({'document': q}, pages=1, limit=100)
    except Exception:  # noqa: BLE001 - 没网就当没搜到，前端还有 id 手填兜底
        items = []
    low = q.lower()
    out = {}
    for it in items:
        meta = it['meta']
        up = str(meta.get('uploader') or '')
        aid = str(meta.get('uploader_id') or '').strip()
        if not aid or low not in up.lower():
            continue
        rec = out.setdefault(aid, {'id': aid, 'name': up, 'count': 0})
        rec['count'] += 1
    return sorted(out.values(), key=lambda r: (-r['count'], r['name']))[:12]


def operation_detail(copilot_id):
    d = _http_json(API + '/get/%s' % copilot_id)
    data = (d or {}).get('data') or {}
    raw = data.get('content') or data.get('parsedContent') or '{}'
    content = json.loads(raw) if isinstance(raw, str) else raw
    return {'meta': data, 'content': content}


def download_content(copilot_id):
    """给 MAA 用的原始作业 json"""
    d = operation_detail(copilot_id)
    c = d['content']
    if not c.get('stage_name'):
        raise ValueError('作业 #%s 内容不完整' % copilot_id)
    return c


# ---------------------------------------------------------------- 加入即预下载
# 「加入作业集」那一刻就把下载+修正做完（后台单线程排队，对作业站客气点），
# 点「写入 MAA」时直接取现成的，只剩关 MAA → 备份 → 写配置 → 重启。
# 缓存只认 copilotId、进程内有效：作业集本身就是前端内存态，两边同生共死；
# 作业站后来改了作业也用加入那一刻的版本——本来就是按当时的评分挑的。
_prepare_cv = threading.Condition()
_prepare_q = []      # 待预取的 cid（FIFO）
_prepared = {}       # cid → (content, flags, sname, notes)
_preparing = {}      # cid → 'queued' / 'working'：fetch_prepared 等它出结果
_failed = set()      # 预取失败过的：写入时现场下载兜底；重新「加入」会再排队


def prepare(ids):
    """把作业排进后台预取队列（去重），返回本次新排队的条数"""
    n = 0
    with _prepare_cv:
        for i in ids:
            try:
                cid = int(i)
            except (TypeError, ValueError):
                continue
            if cid in _prepared or cid in _preparing:
                continue
            _failed.discard(cid)          # 重新加入算一次重试机会
            _preparing[cid] = 'queued'
            _prepare_q.append(cid)
            n += 1
        if n:
            _prepare_cv.notify_all()
    return n


def _prepare_fetch(cid):
    """下载 + 修正 + 难度标志：预取和写入兜底共用这一段"""
    content = download_content(cid)
    content, notes = normalize_for_maa(content)
    return content, difficulty_flags(content), content.get('stage_name') or '', notes


def _prepare_worker():
    while True:
        with _prepare_cv:
            while not _prepare_q:
                _prepare_cv.wait()
            cid = _prepare_q.pop(0)
            _preparing[cid] = 'working'
        try:
            row = _prepare_fetch(cid)
            ok = True
        except Exception:
            ok = False
        with _prepare_cv:
            if ok:
                _prepared[cid] = row
            else:
                _failed.add(cid)
            _preparing.pop(cid, None)
            _prepare_cv.notify_all()      # 叫醒等着取货的写入线程


threading.Thread(target=_prepare_worker, daemon=True, name='copilot-prepare').start()


def fetch_prepared(cid):
    """写入 MAA 线程用：优先拿预取结果（还在排队/在途就等它做完），没预取过
    或预取失败的现场下载——永远有结果，最坏退回没有预取时的老行为"""
    with _prepare_cv:
        while cid in _preparing:
            _prepare_cv.wait()
        row = _prepared.get(cid)
        if row is not None:
            return row + (True,)
    return _prepare_fetch(cid) + (False,)


def detail_opers(content, owned_map=None):
    """详情弹窗用的干员列表：没写练度的按星级补默认要求（带 implied 标记）。

    注意这是展示用的副本，不往写 MAA 的那份 content 里塞字段。
    owned_map 传了当前账号的练度时，按干员是否真有技能数据决定要不要展示
    技能/模组要求——MAA 导入的账号不看这些维度，展示出来只会误导。

    同一次比对里顺手给出 owned/ok（口径与 match_operation 一致），详情弹窗
    据此标「练度不够」（橙）与「需要借谁」（紫）；没传 owned_map 时两者都是
    None，前端不做任何标注（不然整份作业都会被算成缺卡）。
    """
    idx = _char_index()
    out = []
    # 顶层 opers 整体当 siblings（与 match_operation 同口径）：替补已被作者
    # 自己写进阵容时不再替换（#92）
    top_names = [o.get('name') for o in (content.get('opers') or [])
                 if isinstance(o, dict)]
    for op in content.get('opers') or []:
        o = dict(op)
        hit = idx.get(o.get('name') or '') or ()
        stars = hit[0] if hit else 6
        # 详情弹窗要显示头像：资源包里的 charId 本身就是 /api/avatar/<id> 的键
        o['charId'] = hit[1] if len(hit) > 1 else ''
        o['stars'] = stars
        owned = (owned_map or {}).get(norm(o.get('name')))
        known = bool(owned.get('skillKnown', True)) if owned else True
        sub = sub_rule_for(op, owned_map, top_names) if owned_map else None
        # 键名与搜索侧 _item 的 'req' 统一：两处各叫各的（req/requirements），
        # 任一侧改名另一侧就静默显示「无特殊要求」（#63）
        o['req'] = effective_req(op, stars, strict_skill=known)
        o['skillKnown'] = known if owned else None
        o['owned'] = bool(owned) if owned_map is not None else None
        o['ok'] = ((bool(owned) and req_met(op, owned)) or sub is not None) \
            if owned_map is not None else None
        o['elite'] = owned.get('elite') if owned else None
        o['level'] = owned.get('level') if owned else None
        o['sub'] = sub_brief(sub)
        out.append(o)
    return out


def apply_substitutions(content, owned_map):
    """写往 MAA 的作业按 SUB_RULES 换干员（#92），返回 (新 json, 说明列表)。

    没命中时不拷贝原样返回（预取缓存里那份绝不能被就地改掉——它是跨账号
    共用的）；命中才深拷贝重写。条目的 requirements 原样保留：能换的前提就是
    替补按这套要求判过「等价练度」，MAA 编队时还会再核一遍。
    """
    hits = _sub_hits(content, owned_map)
    if not hits:
        return content, []
    c = json.loads(json.dumps(content, ensure_ascii=False))   # 深拷贝，不动缓存
    idx = _char_index()
    notes = []
    applied = {}    # from 名 → 规则：actions 改名要与实际生效的替换一致

    def rewrite(ops, siblings):
        for op in ops:
            r = sub_rule_for(op, owned_map, siblings)   # 与 _sub_hits 同参同判
            if not r:
                continue
            op['name'] = r['to']
            op['skill'] = r['to_skill']
            # 换完再过一遍 MAA 合法性修正（技能号与星级、精英下限），规则是
            # 手工维护的，这条只是兜底
            _fix_oper(op, idx, notes)
            applied[norm(r['from'])] = r
            notes.append('%s（技能%d）由 %s（技能%d）替换：账号练度等价'
                         % (r['from'], r['from_skill'], r['to'], r['to_skill']))

    tops = [o for o in (c.get('opers') or []) if isinstance(o, dict)]
    rewrite(tops, [o.get('name') for o in tops])
    for g in (c.get('groups') or []):
        if isinstance(g, dict):
            members = [o for o in (g.get('opers') or []) if isinstance(o, dict)]
            rewrite(members, [o.get('name') for o in members])
    # actions 里按名字点被替干员的（没给坐标时 MaaCore 拿名字去场上找，
    # BattleProcessTask 的 m_oper_in_group），roster 换了名字它也得跟着换，
    # 否则「开技能」类的动作会指空。带着 role 的把 role 一并去掉——规则的
    # 替补未必同职业，名字才是可靠键
    for a in (c.get('actions') or []):
        if not isinstance(a, dict):
            continue
        r = applied.get(norm(a.get('name')))
        if r:
            a['name'] = r['to']
            a.pop('role', None)
    return c, notes


def _sub_hits(content, owned_map):
    """content 里有没有条目命中替换规则（顶层 opers 与干员组分开算 siblings）"""
    hits = []
    tops = [o for o in (content.get('opers') or []) if isinstance(o, dict)]
    top_names = [o.get('name') for o in tops]
    hits += [op for op in tops if sub_rule_for(op, owned_map, top_names)]
    for g in (content.get('groups') or []):
        if not isinstance(g, dict):
            continue
        members = [o for o in (g.get('opers') or []) if isinstance(o, dict)]
        named = [o.get('name') for o in members]
        hits += [op for op in members if sub_rule_for(op, owned_map, named)]
    return hits


def owned_of(file):
    """账号文件名 → owned_map（没给 / 读不到返回 None）：写 MAA 时判替换用"""
    if not file:
        return None
    try:
        from . import accounts          # 懒加载：copilot 被到处 import，别成环
        return build_owned(accounts.get_account(file))
    except Exception:
        return None


# ---------------------------------------------------------------- 交给 MAA 前修正
# 作业站的原始 json 里经常有「技能选择与稀有度不匹配」「精英要求填 0 但技能等级
# 要求精一」这类历史遗留问题。MAA 桌面端在「添加作业」时会自己修一遍再存盘，
# 而 MaaCore 解析时会直接判错退出（日志：CopilotConfig parse failed），表现就是
# 「作业启动失败 / 读取文件失败！」。这里把 MAA 桌面端那套修正复刻一遍。
#
# 规则来源（v6.21.4）：
#   MaaWpfGui/ViewModels/UI/CopilotViewModel.cs  ParseCopilotAsync
#   MaaCore/Config/Miscellaneous/CopilotConfig.cpp  parse_oper_usage / parse_actions
_CHAR_INDEX = {'key': None, 'map': None}


def _char_index() -> dict:
    """干员名 → (星级 1~6, charId)。同名多形态取稀有度最高的那个，与 MAA 一致。"""
    pack = resources.pack()
    key = (pack.get('version'), pack.get('fingerprint'))
    if _CHAR_INDEX['map'] is not None and _CHAR_INDEX['key'] == key:
        return _CHAR_INDEX['map']

    idx = {}
    for cid, c in (pack.get('chars') or {}).items():
        name = c.get('name')
        if not name:
            continue
        stars = int(c.get('rarity') or 0) + 1     # 资源包里 rarity 是 0 起（0 = 一星）
        old = idx.get(name)
        if old is None or stars > old[0]:
            idx[name] = (stars, cid)
    _CHAR_INDEX['map'] = idx
    _CHAR_INDEX['key'] = key
    return idx


_ACTION_SKILL_TYPES = ('Skill', 'Retreat', 'BulletTime', 'SkillUsage')


def _fix_oper(op, idx, notes):
    """修正单个干员条目（星级/技能合法性、练度下限），问题就地改并记进 notes。

    恒返回 True：查不到的条目（装置、召唤物）MAA 也会跳过检查，不算不可用。
    """
    if not isinstance(op, dict) or not op.get('name'):
        return True

    name = op.get('name')
    hit = idx.get(name)
    if not hit:
        return True                     # 查不到（装置、召唤物）→ MAA 也会跳过检查
    stars, cid = hit

    skill = int(op.get('skill') or 0)
    bad = ((skill == 3 and stars < 6 and cid != 'char_002_amiya')
           or (skill == 2 and stars < 4)
           or (skill == 1 and stars < 3))
    if bad:
        notes.append('%s 是 %d 星，没有技能 %d，已按 0 处理' % (name, stars, skill))
        op['skill'] = 0
        skill = 0

    req = op.get('requirements')
    need = max(skill - 1, 0)
    if isinstance(req, dict):
        sl = req.get('skill_level')
        if sl is not None:
            sl = int(sl)
            if sl > 7:
                need = max(2, need)     # 专精要求精二
            elif sl > 4:
                need = max(1, need)     # 7 级技能要求精一
        mod = req.get('module')
        if mod is not None and int(mod) > 0:
            need = max(2, need)         # 带模组要求精二

    if need > 0:
        # 练度下限是**顺手补齐**的，不写进修正说明：一场作业集有 5~10 个干员，
        # 每个都来一行「芬 精英要求 None → 1」，用户看到的就是一屏噪音
        # （2026-11-22 明确说「修正练度就不要显示了」）。补照样补，只是不出声。
        if not isinstance(req, dict):
            op['requirements'] = {'elite': need}
        elif int(req.get('elite') or 0) < need:
            req['elite'] = need
    return True


def _fix_actions(actions, notes):
    out = []
    for a in (actions or []):
        if not isinstance(a, dict):
            continue
        t = a.get('type')
        if t in _ACTION_SKILL_TYPES and a.get('name') is not None and a.get('location'):
            # 同时给了干员名和坐标时，MAA 按坐标执行，名字会被清掉
            a.pop('name', None)
            a.pop('role', None)
        if t == 'Click':
            if 'rect' in a and 'location' in a:
                a.pop('location', None)     # Core 按 rect 执行
            elif 'rect' not in a and 'location' not in a:
                notes.append('丢弃缺少 rect/location 的点击动作')
                continue
        if t == 'Swipe' and ('begin' not in a or 'end' not in a):
            notes.append('丢弃缺少 begin/end 的滑动动作')
            continue
        out.append(a)
    return out


def normalize_for_maa(content):
    """把作业站原始 json 修成 MaaCore 能解析的样子，返回 (新 json, 修正说明列表)"""
    c = json.loads(json.dumps(content, ensure_ascii=False))   # 深拷贝，不动缓存里那份
    idx = _char_index()
    notes = []

    opers = list(c.get('opers') or [])
    for g in (c.get('groups') or []):
        if isinstance(g, dict):
            opers.extend(g.get('opers') or [])
    for op in opers:
        _fix_oper(op, idx, notes)

    c['actions'] = _fix_actions(c.get('actions'), notes)

    # MaaCore 里 actions 是必读字段，opers/groups 缺失时 MAA 桌面端会空引用
    c.setdefault('opers', [])
    c.setdefault('groups', [])
    if not isinstance(c.get('doc'), dict):
        c['doc'] = {}
    if not c.get('stage_name'):
        raise ValueError('作业缺少 stage_name')
    return c, notes
