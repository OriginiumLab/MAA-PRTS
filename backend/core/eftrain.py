# -*- coding: utf-8 -*-
"""终末地干员练度：等级 / 精英化 / 潜能 / 技能 / 天赋节点 / 武器 / 装备

数据不是本地 MAA 识别出来的（终末地还没有 MAA 侧练度），只能走森空岛：

    森空岛 token ──grant + cred（:mod:`core.skland` 那套签名）──▶
    GET /api/v1/game/endfield/card/detail?roleId=&serverId=
        header: sk-game-role: 3_<roleId>_<serverId>

**一次请求就是整账号的练度**（2026-12-08 实测 813KB：33 个干员 + 全部技能、
天赋节点、武器、装备、战术物品），所以不需要翻页，也不用后台任务——直接
同步拉、压成精简 JSON 落 ``config/eftrain/<账号>.json``，之后纯读缓存。

几个容易踩的点：

- 身份在 header ``sk-game-role`` 里（``3_<roleId>_<serverId>``），query 里也要
  带 roleId/serverId；**传账号 uid 拿不到数据**（只会回 ``{"detail": null}``，
  而且是 HTTP 200 + code 0，看着像成功）
- 详情里 ``chars[].charData.name`` 是中文名，``charData.id`` 反而是 charId 的
  哈希，真正能拼图的是 ``charData.name`` 配 ``avatarSqUrl`` / ``avatarRtUrl``
  （bbs.hycdn.cn 直链，走 :mod:`core.gasset` 的白名单代理）
- 技能等级在 ``userSkills[<skillId>]`` 里，``charData.skills`` 只有名字和图标，
  两边靠 skillId 对齐
- ``talent`` 段只有节点 id（``chr_0029_pograni_1`` 这种），没有名字和图标；
  游戏配置表镜像里也没有对应表，所以这里只按四类节点（属性 / 被动 / 工厂 /
  舰船）列出已激活的节点，**不编造名字**
"""
from __future__ import annotations

import datetime as dt
import os
import re
import urllib.parse

from . import accounts, atomicio, settings, skland

CACHE_VERSION = 1
API_PATH = '/api/v1/game/endfield/card/detail'
EF_PLATFORM = '3'            # sk-game-role 里的 gameId，终末地固定 3

# 技能显示顺序：森空岛详情页就是这四格（普攻 / 战技 / 连携技 / 终结技）
SKILL_ORDER = {'普通攻击': 0, '战技': 1, '连携技': 2, '终结技': 3}

# 装备四槽：顺序照游戏内（上身 / 手部 / 配件一 / 配件二）
SLOTS = (
    ('bodyEquip', '上身'),
    ('armEquip', '手部'),
    ('firstAccessory', '配件一'),
    ('secondAccessory', '配件二'),
)

TALENT_GROUPS = (
    ('attrNodes', 'attr', '属性节点'),
    ('latestPassiveSkillNodes', 'passive', '被动技能'),
    ('latestFactorySkillNodes', 'factory', '工厂技能'),
    ('latestSpaceshipSkillNodes', 'ship', '舰船技能'),
)

_TAG = re.compile(r'<[^>]{1,40}>')          # <@ba.pd>物理伤害</> 这类富文本标记
_PH = re.compile(r'\{(\w+):[^}]*\}')         # {atk_scale:0} 这类占位符

MAX_CHARS = 400


def cache_dir() -> str:
    return os.path.join(settings.CONFIG_DIR, 'eftrain')


def cache_path(file: str) -> str:
    """config/eftrain/<账号文件名>.json（config 根下只扫 *.json，子目录不干扰账号列表）"""
    stem = os.path.splitext(os.path.basename(file or 'account'))[0]
    return os.path.join(cache_dir(), stem + '.json')


def _dict(v) -> dict:
    return v if isinstance(v, dict) else {}


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _now() -> str:
    return dt.datetime.now().astimezone().replace(microsecond=0).isoformat()


_QNUM = re.compile(r'(\d+)$')


def _rarity(v, default=0) -> int:
    """稀有度：字符/武器是 ``{"key": "rarity_6", "value": "6"}``，
    装备/战术物品却是 ``{"key": "equip_rarity_5", "value": "金色品质"}``——
    value 不是数字，只能从 key 尾巴上抠（之前按 value 解析，装备全变 0 星）"""
    d = _dict(v)
    m = _QNUM.search(str(d.get('key') or ''))
    if m:
        return _int(m.group(1), default)
    return _int(d.get('value'), default)


def _text(s, params=None) -> str:
    """富文本 → 纯文本：去标签、填占位符

    页面只做「一屏练度」，描述是辅助信息，能读就行；占位符填不上就留空，
    绝不把 ``{atk_scale:0}`` 原样糊到界面上。
    """
    s = str(s or '')
    if not s:
        return ''
    s = _TAG.sub('', s)
    params = _dict(params)

    def rep(m):
        return str(params.get(m.group(1)) or '').strip()

    s = _PH.sub(rep, s)
    return re.sub(r'[ \t]{2,}', ' ', s).strip()


# ---------------------------------------------------------------- 精简
def _skill_rows(c: dict) -> list:
    cd = _dict(c.get('charData'))
    mine = _dict(c.get('userSkills'))
    rows = []
    for s in cd.get('skills') or []:
        if not isinstance(s, dict):
            continue
        sid = str(s.get('id') or '')
        u = _dict(mine.get(sid))
        typ = _dict(s.get('type'))
        rows.append({
            'id': sid,
            'name': s.get('name') or '',
            'type': typ.get('value') or '',
            'icon': s.get('iconUrl') or '',
            'level': _int(u.get('level')),
            'max': _int(u.get('maxLevel')),
            'desc': _text(s.get('desc'), s.get('descParams')),
        })
    rows.sort(key=lambda r: (SKILL_ORDER.get(r['type'], 9), r['name']))
    return rows


def _weapon(c: dict) -> dict:
    w = _dict(c.get('weapon'))
    wd = _dict(w.get('weaponData'))
    if not wd.get('name'):
        return {}
    gem = _dict(w.get('gem'))
    gd = _dict(gem.get('gemData'))
    skills = []
    for s in w.get('skills') or []:
        if not isinstance(s, dict):
            continue
        skills.append({
            'name': s.get('name') or '',
            'level': _int(s.get('level')),
            'max': _int(s.get('currentMaxLevel')),
        })
    return {
        'id': wd.get('id') or '',
        'name': wd.get('name') or '',
        'icon': wd.get('iconUrl') or '',
        'rarity': _rarity(wd.get('rarity')),
        'type': _dict(wd.get('type')).get('value') or '',
        'level': _int(w.get('level')),
        'refine': _int(w.get('refineLevel')),
        'break': _int(w.get('breakthroughLevel')),
        'skills': skills,
        'gem': {
            'name': gd.get('name') or '',
            'icon': gd.get('icon') or '',
            'terms': [{'name': t.get('name') or '', 'cost': _int(t.get('cost'))}
                      for t in (gem.get('terms') or []) if isinstance(t, dict)],
        },
    }


def _equips(c: dict) -> list:
    out = []
    for key, slot in SLOTS:
        e = _dict(c.get(key))
        ed = _dict(e.get('equipData'))
        if not ed.get('name'):
            continue
        en = _dict(e.get('enhance'))
        out.append({
            'slot': slot,
            'name': ed.get('name') or '',
            'icon': ed.get('iconUrl') or '',
            'rarity': _rarity(ed.get('rarity')),
            'level': _dict(ed.get('level')).get('value') or '',
            'type': _dict(ed.get('type')).get('value') or '',
            'suit': _dict(ed.get('suit')).get('name') or '',
            'enhance': [_int(en.get(k)) for k in ('1', '2', '3')],
        })
    return out


def _tactical(c: dict) -> dict:
    t = _dict(c.get('tacticalItem'))
    td = _dict(t.get('tacticalItemData'))
    if not td.get('name'):
        return {}
    return {
        'name': td.get('name') or '',
        'icon': td.get('iconUrl') or '',
        'rarity': _rarity(td.get('rarity')),
        'active': _text(td.get('activeEffect'), td.get('activeEffectParams')),
        'passive': _text(td.get('passiveEffect'), td.get('passiveEffectParams')),
    }


def _talent(c: dict) -> dict:
    tal = _dict(c.get('talent'))
    groups = []
    for key, gid, label in TALENT_GROUPS:
        nodes = [str(n) for n in (tal.get(key) or []) if isinstance(n, str) and n]
        if not nodes:
            continue
        groups.append({'key': gid, 'label': label, 'nodes': nodes})
    return {'break': tal.get('latestBreakNode') or '', 'groups': groups}


def _char(c: dict) -> dict:
    cd = _dict(c.get('charData'))
    wtype = _dict(cd.get('weaponType'))
    return {
        'name': cd.get('name') or '',
        'rarity': _rarity(cd.get('rarity')),
        'profession': _dict(cd.get('profession')).get('value') or '',
        'property': _dict(cd.get('property')).get('value') or '',
        'weaponType': wtype.get('value') or '',
        'avatarSq': cd.get('avatarSqUrl') or '',
        'avatarRt': cd.get('avatarRtUrl') or '',
        'level': _int(c.get('level')),
        'evolve': _int(c.get('evolvePhase')),          # 0~4，4 = 精英化四
        'potential': _int(c.get('potentialLevel')),    # 潜能 0~5
        'ownTs': _int(c.get('ownTs')),
        'skills': _skill_rows(c),
        'talent': _talent(c),
        'weapon': _weapon(c),
        'equips': _equips(c),
        'tactical': _tactical(c),
    }


def _pick(file: str, a: dict, detail: dict) -> dict:
    base = _dict(detail.get('base'))
    chars = []
    for c in detail.get('chars') or []:
        if not isinstance(c, dict):
            continue
        row = _char(c)
        if row['name']:
            chars.append(row)
    # 等级高的在前，同等级保持接口原顺序（游戏内排序，森空岛列表也是这个序）；
    # 别再按名字二次排——中文名 unicode 序会把「骏卫」挤到「伊冯」后面
    chars.sort(key=lambda r: -r['level'])
    return {
        'version': CACHE_VERSION,
        'syncedAt': _now(),
        'file': os.path.basename(file or ''),
        'game': 'endfield',
        'base': {
            'nickName': base.get('name') or a.get('nickName') or '',
            'roleId': str(base.get('roleId') or a.get('roleId') or ''),
            'serverName': base.get('serverName') or a.get('serverName') or '',
            'level': _int(base.get('level') or a.get('level')),
            'worldLevel': _int(base.get('worldLevel')),
            'charNum': _int(base.get('charNum')),
            'weaponNum': _int(base.get('weaponNum')),
            'docNum': _int(base.get('docNum')),
            'saveTime': _int(base.get('saveTime')),
        },
        'chars': chars,
    }


# ---------------------------------------------------------------- 拉取 / 视图
def fetch(file: str) -> dict:
    """去森空岛拉一次练度并落盘；返回精简后的整份数据

    失败一律抛异常（token 坏 / 没绑定角色 / 接口改版），由调用方转成界面提示。
    """
    snap = accounts.get_account(file)
    a = _dict(snap.get('account'))
    if (a.get('game') or 'arknights') != 'endfield':
        raise ValueError('这不是终末地账号，练度要从终末地账号的 token 拉')
    token = accounts.token_for(file)
    if not token:
        raise ValueError('该账号没有可用的森空岛 token（MAA 导入的账号没有），'
                         '请先「添加账号 → 森空岛 token」')
    role_id = str(a.get('roleId') or '')
    server_id = str(a.get('serverId') or '1')
    if not role_id:
        raise ValueError('账号里没有角色 roleId，先在设置里同步一次该 token 的绑定角色')

    sk = skland.Skland(token)
    q = urllib.parse.urlencode({'roleId': role_id, 'serverId': server_id})
    d = sk.api_get(API_PATH + '?' + q, timeout=40, headers={
        'sk-game-role': '%s_%s_%s' % (EF_PLATFORM, role_id, server_id),
    })
    if d.get('code') != 0:
        raise RuntimeError('取终末地练度失败：%s' % (d.get('message') or d.get('msg') or d))
    detail = _dict(_dict(d.get('data')).get('detail'))
    if not detail.get('chars'):
        raise RuntimeError('森空岛没返回干员数据（该角色可能未公开练度 / 选错了区服）')

    data = _pick(file, a, detail)
    atomicio.dump_json(cache_path(file), data)
    return data


def load_cache(file: str) -> dict:
    try:
        import json
        with open(cache_path(file), encoding='utf-8') as f:
            d = json.load(f)
    except Exception:
        return {}
    if not isinstance(d, dict) or _int(d.get('version')) != CACHE_VERSION:
        return {}
    return d


def view(file: str) -> dict:
    """练度视图：有缓存就整份给前端，没有就告诉它要同步一次

    与方舟练度不同，这里**没有回退**：终末地 MAA 不识别干员，缓存是唯一来源。
    账号文件读不到也照样返回 needSync（前端点一下就能看清是谁没数据），
    别让一个不存在的文件名把整个面板打成 500。
    """
    try:
        a = _dict(accounts.get_account(file).get('account'))
    except Exception:
        a = {}
    d = load_cache(file)
    if not d:
        return {
            'file': os.path.basename(file or ''),
            'game': a.get('game') or 'arknights',
            'nickName': a.get('nickName') or '',
            'hasToken': bool(accounts.token_for(file)),
            'needSync': True, 'chars': [], 'base': {},
        }
    # 缓存是权威：账号文件读不到（换目录/改名）时不能把 game 打回 arknights，
    # 否则前端会因为「不是终末地」而把这份数据当成方舟的看
    out = dict(d)
    out['file'] = os.path.basename(file or '')
    out['nickName'] = a.get('nickName') or out.get('nickName') or ''
    out['hasToken'] = bool(accounts.token_for(file))
    out.pop('needSync', None)
    return out
