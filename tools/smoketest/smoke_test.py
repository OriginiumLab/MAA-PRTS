# -*- coding: utf-8 -*-
"""MAA-PRTS 冒烟测试：不碰真实用户数据，全部在临时目录里跑

用法：
    .venv\\Scripts\\python.exe tools\\smoketest\\smoke_test.py
    python tools/smoketest/smoke_test.py     # 需已装运行依赖

三组检查，任何一组失败都以非 0 退出码结束：

    A. 静态检查
       - 全仓库 .bat 必须 UTF-8 无 BOM + CRLF 行尾（错编码会导致标签错位；
         代码实际遍历仓库里所有 .bat，不止根目录三个）
       - backend / tools 全部 .py 可编译
    B. 加密与 token 存储（隔离临时目录，monkeypatch 路径）
       - DPAPI 往返、密文篡改必报错
       - token 密文随账号文件 skd 段：跨文件去重、备注保留、不进 API 视图
       - 旧明文 tokens.txt（三种写法）自动迁移
       - 坏密文逐条跳过 + TOKENS_WARNING 点名文件（不再改名/重建）
       - 旧布局 config/skland 压平迁移（同名跳过、搬空才删、幂等）
       - MAA 干员识别 JSON（新 JObject / 旧裸数组）解析成练度结构
       - 作业 json 交给 MAA 前的修正（非法样本必须被修成 MaaCore 能解析的样子）
    C. 启动冒烟（临时项目副本）
       - backend/main.py --no-window 拉起，解析实际端口
       - 只读接口 /api/ping、/api/bootstrap、/api/gamedata 返回 200
       - bootstrap 报告的账号数据路径在 config/ 本层，config/skland 不再被创建
       - 结束后副本根目录除 config/ 与 debug/ 外零新增（防乱丢文件）
"""
from __future__ import annotations

import base64
import inspect
import io
import json
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 冒烟用的只读接口
PROBE_API = ('/api/ping', '/api/bootstrap', '/api/gamedata')


class Report:
    def __init__(self):
        self.fails = 0

    def check(self, name, fn):
        try:
            fn()
        except Exception as e:
            self.fails += 1
            print('[FAIL] %s：%s: %s' % (name, type(e).__name__, e))
        else:
            print('[ ok ] %s' % name)


# ---------------------------------------------------------------- A. 静态检查
def check_bat_encoding():
    # 仓库内全部 .bat 一并检查（含 tools/setup，新加脚本自动覆盖）
    bats = []
    for dirpath, dirnames, filenames in os.walk(REPO):
        dirnames[:] = [d for d in dirnames if d not in ('.venv', 'build', '.git', '__pycache__')]
        bats += [os.path.join(dirpath, f) for f in filenames if f.lower().endswith('.bat')]
    for path in sorted(bats):
        raw = open(path, 'rb').read()
        name = os.path.relpath(path, REPO)
        assert not raw.startswith(b'\xef\xbb\xbf'), '%s 带 UTF-8 BOM' % name
        assert b'\n' not in raw.replace(b'\r\n', b''), '%s 存在裸 LF 行尾' % name


def check_py_compile():
    roots = [os.path.join(REPO, 'backend'), os.path.join(REPO, 'tools')]
    files = []
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d != '__pycache__']
            files += [os.path.join(dirpath, f) for f in filenames if f.endswith('.py')]
    for f in files:
        py_compile.compile(f, doraise=True)


# ---------------------------------------------------------------- B. 加密与 token 存储
def _isolate_data_root():
    """进程起手就把 MAA_PRTS_DATA_ROOT 指到临时目录（#62）。

    core.settings 在 import 时就执行 _migrate_legacy_*，此时模块级 ROOT 若是
    真实用户数据目录（%LOCALAPPDATA% 下的 dev 根），迁移会碰真实用户数据——
    与文件头「不碰真实用户数据」的承诺相悖。必须在任何 `from core import ...`
    之前设好环境变量，让首次 import 就落在隔离根上（C 组子进程也继承它）。
    """
    root = tempfile.mkdtemp(prefix='maaprts-smoke-root-')
    os.environ['MAA_PRTS_DATA_ROOT'] = root
    return root


def _patch_settings(tmp):
    """把 core.settings 的数据路径指到临时目录。

    R4/R5 之后 tokens_file() / _migrate_txt_if_any / _migrate_legacy_layout
    读的都是模块级 CONFIG_DIR / LEGACY_SKLAND_DIR，三个全局必须一起指过去，
    否则 fixture 写进 tmp、代码却去读写真实仓库的 config/。
    SETTINGS_PATH 也一并指过去（B16 要写 settings 验证手动排序，
    不能在真实仓库留文件），顺手清掉 load() 的内存缓存。
    """
    sys.path.insert(0, os.path.join(REPO, 'backend'))
    from core import settings
    settings.CONFIG_DIR = os.path.join(tmp, 'config')
    settings.ACCOUNTS_DIR = settings.CONFIG_DIR
    settings.LEGACY_SKLAND_DIR = os.path.join(tmp, 'config', 'skland')
    settings.SETTINGS_PATH = os.path.join(tmp, 'config', 'settings.json')
    settings._cache = None
    return settings


def _reset_config(tmp):
    """每个 B 检查前清空临时 config，互相看不见对方的账号文件/token 库。

    顺手清 settings._cache：不清的话缓存还带着上一个检查保存的设置，
    当前断言恰好不受影响，属潜伏坑（#62）。"""
    cfg = os.path.join(tmp, 'config')
    if os.path.isdir(cfg):
        shutil.rmtree(cfg)
    os.makedirs(cfg, exist_ok=True)
    sys.path.insert(0, os.path.join(REPO, 'backend'))
    from core import settings
    settings._cache = None
    try:
        # 上一个检查可能按过「停止」（B66/B61），按账号记的停标记会串到
        # 下一个检查里，让它的号一开跑就被判「已叫停」而跳过。
        from core import maacore
        maacore.clear_stop(None)
    except Exception:
        pass


def check_vault_roundtrip():
    from core import vault
    blob = vault.protect('冒烟测试 hello!@#'.encode('utf-8'))
    assert vault.unprotect(blob).decode('utf-8') == '冒烟测试 hello!@#'


def check_vault_tamper():
    from core import vault
    blob = bytearray(vault.protect(b'smoke'))
    blob[-1] ^= 0xFF
    try:
        vault.unprotect(bytes(blob))
    except OSError as e:
        m = re.search(r'错误码 (\d+)', str(e))
        assert m and int(m.group(1)) != 0, '错误码不可靠：%s' % e
        return
    raise AssertionError('篡改密文未被检出')


def check_tokens_bad_txt(tmp):
    """畸形（非 UTF-8）旧 txt：迁移失败要留证并给出警告，不能无声丢数据"""
    from core import accounts
    _reset_config(tmp)
    cfg = os.path.join(tmp, 'config')
    with open(os.path.join(cfg, 'tokens.txt'), 'wb') as f:
        f.write(b'\xb1\xea\xd7\xa2:SMOKE_BAD\n')  # GBK 的「备注:」，非法 UTF-8
    items = accounts.ensure_tokens()
    assert items == [], '畸形 txt 不应产出条目'
    assert os.path.isfile(os.path.join(cfg, 'tokens.txt.broken')), '坏 txt 未留证 .broken'
    assert '读取失败' in accounts.TOKENS_WARNING, '警告缺失：%s' % accounts.TOKENS_WARNING


def check_tokens_in_accounts(tmp):
    """R4：token 密文随账号文件 skd 段；跨文件按明文去重、备注保留、不进 API 视图"""
    from core import accounts, vault

    def skd(token, alias):
        return {'skd': {'alias': alias, 'addedAt': '2026-11-05T07:40:00',
                        'data': base64.b64encode(
                            vault.protect(token.encode('utf-8'))).decode('ascii')}}

    cfg = os.path.join(tmp, 'config')
    _reset_config(tmp)
    for name, snap in (('A.json', {'account': {'uid': '1'}, **skd('SMOKE_A', '大号')}),
                       ('B.json', {'account': {'uid': '2'}, **skd('SMOKE_B', '小号')}),
                       ('C.json', {'account': {'uid': '3'}, **skd('SMOKE_A', '重复')})):
        with open(os.path.join(cfg, name), 'w', encoding='utf-8') as f:
            json.dump(snap, f, ensure_ascii=False)
    # 同层的全局文件不是账号，skd 检索必须跳过（写个坏的进去验证不被读）
    with open(os.path.join(cfg, 'tokens.json'), 'w', encoding='utf-8') as f:
        json.dump({'cipher': 'not-dpapi'}, f)

    items = accounts.load_tokens()
    got = [(e['alias'], e['token']) for e in items]
    assert got == [('大号', 'SMOKE_A'), ('小号', 'SMOKE_B')], got
    assert items[0]['addedAt'] == '2026-11-05T07:40:00'
    assert items[0]['data'], '密文要随条目透传（sync_many 复用，避免重复加密）'
    # 落盘文件里 token 必须是密文，且 skd 不得进 API 视图
    raw = open(os.path.join(cfg, 'A.json'), encoding='utf-8').read()
    assert 'SMOKE_A' not in raw, 'token 明文泄漏'
    assert 'skd' not in json.dumps(accounts.account_detail('A.json'), ensure_ascii=False), \
        'skd 段不得随 API 响应外泄'


def check_tokens_migration(tmp):
    import io as _io
    from core import accounts
    cfg = os.path.join(tmp, 'config')
    _reset_config(tmp)
    with _io.open(os.path.join(cfg, 'tokens.txt'), 'w', encoding='utf-8') as f:
        f.write('# 注释\n'
                '大号:SMOKE_M1\n'
                '小号:SMOKE_M2:小号#1 官服.json\n'
                'SMOKE_M3\n')
    items = accounts.load_tokens()
    got = [(e['alias'], e['token']) for e in items]
    assert got == [('大号', 'SMOKE_M1'), ('小号', 'SMOKE_M2'), ('', 'SMOKE_M3')], got
    assert os.path.isfile(os.path.join(cfg, 'tokens.json')), '未生成加密 tokens.json'
    assert os.path.isfile(os.path.join(cfg, 'tokens.txt.bak')), '原 txt 未留 .bak'
    env = json.load(open(os.path.join(cfg, 'tokens.json'), encoding='utf-8'))
    assert env['version'] == 2 and env['cipher'] == 'dpapi'
    assert all('SMOKE_' not in (t.get('data') or '') for t in env['tokens']), 'token 明文泄漏'
    # tokens.txt 与 tokens.json 并存：txt 静默跳过必须变成点名警告（文件保留）
    with _io.open(os.path.join(cfg, 'tokens.txt'), 'w', encoding='utf-8') as f:
        f.write('并存:SMOKE_BOTH\n')
    items = accounts.load_tokens()
    assert all(e['token'] != 'SMOKE_BOTH' for e in items), '并存 txt 不该被偷偷并入'
    assert os.path.isfile(os.path.join(cfg, 'tokens.txt')), '并存时 txt 必须原样保留'
    assert any('tokens.txt' in w and '并存' in w for w in accounts.TOKENS_WARNINGS), \
        '并存场景缺警告：%s' % accounts.TOKENS_WARNINGS


def check_tokens_bad_skd(tmp):
    """R4：账号文件里坏密文 → 该条跳过、警告点名文件，其余可用，无 .broken 改名"""
    from core import accounts, vault
    cfg = os.path.join(tmp, 'config')
    _reset_config(tmp)
    good = {'skd': {'alias': '好', 'addedAt': '',
                    'data': base64.b64encode(
                        vault.protect(b'SMOKE_OK')).decode('ascii')}}
    bad = {'skd': {'alias': '坏', 'addedAt': '',
                   'data': base64.b64encode(b'garbage').decode('ascii')}}
    for name, snap in (('Good.json', {'account': {'uid': '1'}, **good}),
                       ('Bad.json', {'account': {'uid': '2'}, **bad})):
        with open(os.path.join(cfg, name), 'w', encoding='utf-8') as f:
            json.dump(snap, f, ensure_ascii=False)
    items = accounts.ensure_tokens()
    assert [e['token'] for e in items] == ['SMOKE_OK'], '坏条目不该拖死好条目'
    assert 'Bad.json' in accounts.TOKENS_WARNING, '警告应点名受影响文件：%s' % accounts.TOKENS_WARNING
    assert not any(n.endswith('.broken') for n in os.listdir(cfg)), \
        '新布局下不该再有任何 .broken 改名：%s' % os.listdir(cfg)


# ---------------------------------------------------------------- B13 旧布局迁移
def check_layout_migration(settings, tmp):
    """R5：旧布局 config/skland/ 压平进 config/ 本层（同名跳过、搬空才删、幂等）"""
    cfg = os.path.join(tmp, 'config')
    old = os.path.join(cfg, 'skland')
    _reset_config(tmp)
    for rel in ('accounts/A.json', 'accounts/作业站/x.json', 'accounts/_removed/b.json',
                'tokens.json', 'subprof_cache.json'):
        p = os.path.join(old, *rel.split('/'))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, 'w', encoding='utf-8') as f:
            json.dump({'marker': rel}, f, ensure_ascii=False)

    settings._migrate_legacy_layout()
    for rel in ('A.json', '作业站/x.json', '_removed/b.json',
                'tokens.json', 'subprof_cache.json'):
        assert os.path.isfile(os.path.join(cfg, *rel.split('/'))), '没搬到位：%s' % rel
    assert json.load(open(os.path.join(cfg, 'tokens.json'), encoding='utf-8'))['marker'] \
        == 'tokens.json', '搬过去的文件内容不该变'
    assert not os.path.isdir(old), '搬空的 config/skland 应被删除'

    # 幂等：目录已不存在，再跑一遍什么也不发生
    settings._migrate_legacy_layout()
    assert os.path.isfile(os.path.join(cfg, 'A.json'))

    # 同名冲突：config 已有 A.json → 旧文件原地保留、绝不覆盖，目录非空不删
    os.makedirs(os.path.join(old, 'accounts'), exist_ok=True)
    with open(os.path.join(old, 'accounts', 'A.json'), 'w', encoding='utf-8') as f:
        json.dump({'marker': 'old'}, f)
    with open(os.path.join(cfg, 'A.json'), 'w', encoding='utf-8') as f:
        json.dump({'marker': 'new'}, f)
    settings._migrate_legacy_layout()
    assert json.load(open(os.path.join(cfg, 'A.json'), encoding='utf-8'))['marker'] == 'new', \
        '同名文件被覆盖了——这会直接丢用户账号数据'
    assert os.path.isfile(os.path.join(old, 'accounts', 'A.json')), '冲突文件应留在原地'
    assert os.path.isdir(old), '还有数据没搬完的 config/skland 不该被删'


# ---------------------------------------------------------------- B14 MAA 干员 JSON
def check_operbox_parse(tmp):
    """R3：MAA 干员识别 JSON（新 JObject / 旧裸数组）→ 账号练度结构映射

    fixture 按实测真实格式构造：顶层恰 done/own_opers/source/syncTime 四键，
    local 条目字段集恰 {id,name,elite,level,own,potential,rarity}（name 来自
    OCR 可能非中文）；一图流条目才有 mainSkillLevel/skills/equips。
    """
    import tempfile as _tf
    from core import copilot, operbox, resources, updater

    table = resources.char_table() or {}
    by_rarity = {}
    for cid, c in table.items():
        if isinstance(c, dict) and c.get('name'):
            by_rarity.setdefault(int(c.get('rarity') or 0) + 1, (cid, c['name']))
    six, five = by_rarity[6], by_rarity[5]
    skill_id = next(iter(resources.skill_table() or {}), 'skchr_xxx_1')
    equip_id = next((eid for eid in (resources.equip_table() or {})
                     if copilot._module_type(eid) in copilot._SLOT), None)
    assert equip_id, '资源包里找不到槽位型（X/Y/A/D）模组，无法构造样本'

    def entry(cid, name, elite, level, rarity, **kw):
        e = {'id': cid, 'name': name, 'elite': elite, 'level': level,
             'own': True, 'potential': 1, 'rarity': rarity}
        e.update(kw)
        return e

    local = {                      # 本机 MAA 实测形态（source=local）
        'done': True, 'source': 'local', 'syncTime': '2026-11-01T11:20:13.3592439+08:00',
        'own_opers': [
            entry(six[0], 'TITI-OCR', 2, 90, 6, potential=6),   # OCR 名非中文
            dict(entry(five[0], 'x', 1, 60, 5), own=False),     # 未拥有 → 跳过
            entry('char_9999_zzz', '新干员', 2, 90, 6),         # 资源表查不到 → 跳过
        ],
    }
    yituliu = {                    # 一图流形态：才有技能/专精/模组
        'done': True, 'source': 'yituliu', 'syncTime': '2026-11-01T12:00:00+08:00',
        'own_opers': [entry(five[0], 'x', 2, 80, 5, potential=2, mainSkillLevel=7,
                            skills=[{'id': skill_id, 'level': 3}],
                            equips=[{'id': equip_id, 'type': 'X', 'level': 3}])],
    }

    built = operbox.build_chars(local, updater.Tables(cache_path=None))
    assert built['skipped'] == 2 and len(built['chars']) == 1, (built['skipped'], len(built['chars']))
    c = built['chars'][0]
    assert c['charId'] == six[0]
    assert c['name'] == six[1], '应以 id 查表取名，OCR 名只能作回退：%r' % c['name']
    assert c['rarity'] == 6 and c['elite'] == 2 and c['level'] == 90 and c['potential'] == 6
    assert c['profession'], '职业该从资源表补上'
    assert c['skillLevel'] == 0 and c['skills'] == [] and c['modules'] == [], \
        'local 数据没有技能/模组，必须如实置空，不许编造'
    assert any('本地识别不含技能' in w for w in built['warnings']), built['warnings']
    assert any('char_9999_zzz' in w for w in built['warnings']), '查不到的 id 要计入 warnings'

    built2 = operbox.build_chars(yituliu, updater.Tables(cache_path=None))
    c2 = built2['chars'][0]
    assert c2['skillLevel'] == 7
    assert c2['skills'] and c2['skills'][0]['mastery'] == 3 and c2['skills'][0]['name']
    assert c2['modules'] and c2['modules'][0]['level'] == 3

    # 旧版（2025-05-29 前）裸数组形态 load() 也要认；非 JSON 要报可读错误
    with _tf.TemporaryDirectory() as td:
        p = os.path.join(td, 'OperBoxData.json')
        with open(p, 'w', encoding='utf-8') as f:
            json.dump(local['own_opers'], f, ensure_ascii=False)
        data = operbox.load(p)
        assert data['source'] == 'local' and len(data['own_opers']) == 3
        assert data['syncTime'] is None
        with open(p, 'w', encoding='utf-8') as f:
            f.write('not-json{')
        try:
            operbox.load(p)
        except ValueError as e:
            assert 'own_opers 为空' in str(e)
        else:
            raise AssertionError('非 JSON 未报错')

    # 映射结果要能直接喂给练度匹配：结构同构、放行/拦截语义正确
    owned = copilot.build_owned({'chars': built['chars'] + built2['chars']})
    o6 = owned[copilot.norm(six[1])]
    assert set(o6) == {'name', 'rarity', 'elite', 'level', 'mainSkillLevel',
                       'masteryLevels', 'moduleLevels', 'skillKnown'}, set(o6)
    assert copilot.req_met({'name': six[1], 'skill': 2,
                            'requirements': {'elite': 2, 'level': 60}}, o6), \
        '精二满级的干员该放行 elite/level 要求'
    assert copilot.req_met({'name': six[1], 'skill': 2,
                            'requirements': {'skill_level': 9}}, o6), \
        'local 数据没有技能维度，按约定只比等级、专精要求不再拦下（详见 B17）'
    o5 = owned[copilot.norm(five[1])]
    assert o5['masteryLevels'] == [3] and o5['moduleLevels'], '一图流的专精/模组没映射过去'
    assert copilot.req_met({'name': five[1], 'skill': 1,
                            'requirements': {'skill_level': 9}}, o5), '专三该放行专精要求'

    # import_into：done=false（识别中断的残缺名单）整单拒绝，绝不能覆盖现有练度
    _reset_config(tmp)
    cfg = os.path.join(tmp, 'config')
    old_char = {'charId': six[0], 'name': six[1], 'rarity': 6, 'elite': 0, 'level': 1,
                'favor': 122, 'skin': {'id': 's1', 'name': '皮'}, 'skinCount': 1}
    with open(os.path.join(cfg, '甲.json'), 'w', encoding='utf-8') as f:
        json.dump({'account': {'uid': '1'}, 'chars': [old_char], 'skins': [{'id': 's1'}],
                   'stats': {}, 'missing': [], 'sync': {}}, f, ensure_ascii=False)
    maa = os.path.join(tmp, 'maa-sample')
    os.makedirs(os.path.join(maa, 'data'), exist_ok=True)

    def write_operbox(done):
        with open(os.path.join(maa, 'data', 'OperBoxData.json'), 'w', encoding='utf-8') as f:
            json.dump({'done': done, 'source': 'local', 'syncTime': None,
                       'own_opers': local['own_opers']}, f, ensure_ascii=False)

    write_operbox(False)
    try:
        operbox.import_into('甲.json', maa)
    except ValueError as e:
        assert '未完成' in str(e), e
    else:
        raise AssertionError('done=false 的残缺名单不该被导入')
    snap = json.load(open(os.path.join(cfg, '甲.json'), encoding='utf-8'))
    assert snap['chars'] == [old_char], '拒绝导入时不能动现有练度'

    # done=true 正常导入：皮肤/信赖按 charId 沿用旧值，与保留的 skins 列表不打架
    write_operbox(True)
    res = operbox.import_into('甲.json', maa)
    assert res['done'] is True, '摘要要带 done 供界面展示'
    snap = json.load(open(os.path.join(cfg, '甲.json'), encoding='utf-8'))
    c = {x['charId']: x for x in snap['chars']}[six[0]]
    assert c['favor'] == 122 and c['skin'] == {'id': 's1', 'name': '皮'} \
        and c['skinCount'] == 1, 'MAA 没有的皮肤/信赖该沿用旧值，而不是清零'
    assert snap['skins'] == [{'id': 's1'}] and snap['stats']['skinCount'] == 1

    # 森空岛同步来的练度不许被识别结果顶掉：识别结果每个 MAA 目录只有一份
    # （当时登录的那个号），批量加号时挨个导入会让所有账号练度一样（2026-11-15）
    tok_snap = {'account': {'uid': '2', 'nickName': '乙'},
                'chars': [dict(old_char, charId=six[0], level=80)],
                'stats': {'charCount': 1},
                'sync': {'source': 'zonai.skland.com/api/v1/game/player/info'}}
    with open(os.path.join(cfg, '乙.json'), 'w', encoding='utf-8') as f:
        json.dump(tok_snap, f, ensure_ascii=False)
    r = operbox.import_into('乙.json', maa)
    assert r.get('skippedBy') == 'token' and r.get('imported') == 0, \
        'token 同步的练度该被拦下，实际：%r' % r
    assert r.get('reason'), '跳过要给界面一句人话原因'
    after = json.load(open(os.path.join(cfg, '乙.json'), encoding='utf-8'))
    assert after['chars'] == tok_snap['chars'], '拦下时不能动现有练度'
    # 只存了 token、没写 sync.source 的老账号同样受保护（有 token 就是能同步的号）
    with open(os.path.join(cfg, '丙.json'), 'w', encoding='utf-8') as f:
        json.dump({'account': {'uid': '3'}, 'chars': [dict(old_char, level=70)],
                   'stats': {}, 'skd': {'data': 'x'}}, f, ensure_ascii=False)
    assert operbox.import_into('丙.json', maa).get('skippedBy') == 'token'
    # 账号页手动导入（用户确认过）带 force，必须照旧能覆盖
    r = operbox.import_into('乙.json', maa, force=True)
    assert r['imported'] == 1 and 'skippedBy' not in r, 'force 必须放行：%r' % r
    after = json.load(open(os.path.join(cfg, '乙.json'), encoding='utf-8'))
    assert after['chars'][0]['charId'] == six[0] and after['sync']['source'] == 'maa-operbox'


# ---------------------------------------------------------------- B15 从 MAA 直接建号
def check_create_from_maa(tmp):
    """向导方式二：不用森空岛 token，用 MAA 识别结果直接建本地账号

    建出的账号要能被 list_accounts 认出（合成 uid + 昵称取目录名/备注），
    不写 skd 段（load_tokens 不把它当森空岛账号），重名顺延 (2)(3)，
    done=false 残缺名单整单拒绝。
    """
    from core import accounts, operbox, resources

    table = resources.char_table() or {}
    cid, name = next(((k, v['name']) for k, v in table.items()
                      if isinstance(v, dict) and v.get('name')), ('char_x', 'x'))
    maa = os.path.join(tmp, 'MAA-fake')
    os.makedirs(os.path.join(maa, 'data'), exist_ok=True)

    def write_operbox(done):
        with open(os.path.join(maa, 'data', 'OperBoxData.json'), 'w', encoding='utf-8') as f:
            json.dump({'done': done, 'source': 'local', 'syncTime': '2026-11-06T12:00:00+08:00',
                       'own_opers': [{'id': cid, 'name': name, 'elite': 2, 'level': 90,
                                      'own': True, 'potential': 0, 'rarity': 6}]},
                      f, ensure_ascii=False)

    _reset_config(tmp)
    write_operbox(True)
    r = operbox.create_from_dir(maa, '')
    assert r['imported'] == 1 and r['file'] == 'MAA-fake.json', r['file']
    snap = accounts.get_account(r['file'])
    assert snap['account']['uid'].startswith('local-'), snap['account']
    assert snap['account']['nickName'] == 'MAA-fake', '没给备注时昵称应取 MAA 目录名'
    assert snap['account']['channelName'] == '本地导入'
    assert 'skd' not in snap, '本地账号不该有 skd 段'
    assert snap['maa']['dir'].endswith('MAA-fake'), snap['maa']
    assert snap['chars'] and snap['chars'][0]['charId'] == cid
    assert snap['stats']['charCount'] == 1
    assert any(x['file'] == r['file'] for x in accounts.list_accounts()), '新建账号没进账号列表'
    # 无 skd 段 → 不产生任何 token（不参与森空岛同步）
    assert accounts.load_tokens() == [], '本地账号不该被当成森空岛账号'

    # 重名顺延：同目录再建一个 → MAA-fake(2).json；带备注则用备注命名
    r2 = operbox.create_from_dir(maa, '')
    assert r2['file'] == 'MAA-fake(2).json', r2['file']
    r3 = operbox.create_from_dir(maa, '小号')
    assert r3['file'] == '小号.json', r3['file']
    snap3 = accounts.get_account(r3['file'])
    assert snap3['account']['nickName'] == '小号' and snap3['account']['alias'] == '小号'

    # done=false（识别中断）整单拒绝，不落任何文件
    write_operbox(False)
    try:
        operbox.create_from_dir(maa, '')
    except ValueError as e:
        assert '未完成' in str(e), e
    else:
        raise AssertionError('done=false 的残缺名单不该建号')
    assert not os.path.isfile(os.path.join(tmp, 'config', 'MAA-fake(3).json'))


# ---------------------------------------------------------------- B16 账号手动排序
def check_account_order(tmp):
    """账号列表排序：settings.accountOrder（长按拖动保存的顺序）优先，
    没排过的账号按默认序（干员数降序、昵称）跟在后面；幽灵文件名忽略
    """
    from core import accounts, settings

    _reset_config(tmp)
    cfg = os.path.join(tmp, 'config')

    def mk(name, uid, count):
        with open(os.path.join(cfg, name), 'w', encoding='utf-8') as f:
            json.dump({'account': {'uid': uid, 'nickName': name[:-5]},
                       'stats': {'charCount': count}}, f, ensure_ascii=False)

    mk('甲.json', '1', 10)
    mk('乙.json', '2', 20)
    mk('丙.json', '3', 5)
    names = [r['file'] for r in accounts.list_accounts()]
    assert names == ['乙.json', '甲.json', '丙.json'], names      # 默认：干员数降序

    settings.save({'accountOrder': ['丙.json', '乙.json']})
    names = [r['file'] for r in accounts.list_accounts()]
    assert names == ['丙.json', '乙.json', '甲.json'], names      # 手动序在前

    # 排序列表里的幽灵文件名排序时忽略；非 .json 的脏值被清洗掉
    settings.save({'accountOrder': ['乙.json', 'ghost.json', 42]})
    names = [r['file'] for r in accounts.list_accounts()]
    assert names == ['乙.json', '甲.json', '丙.json'], names
    assert settings.load()['accountOrder'] == ['乙.json', 'ghost.json'], \
        settings.load()['accountOrder']


# ------------------------------------------------- B17 MAA 导入账号只比等级
def check_maa_import_level_only():
    """MAA 干员识别导入的账号没有技能/专精/模组数据。

    用户定的妥协：这类账号只比精英化与等级——
      v1 老作业：按星级补默认等级，不再要求技能；
      v2 作业：只认 requirements 里的 elite/level，skill_level 与 module 不判。
    有技能数据的账号（森空岛同步、一图流来源）行为必须保持不变。
    """
    from core import copilot, resources

    table = resources.char_table() or {}
    by_stars = {}
    for c in table.values():
        if isinstance(c, dict) and c.get('name'):
            by_stars.setdefault(int(c.get('rarity') or 0) + 1, c['name'])

    def snap(name, stars, elite, level, with_skills):
        c = {'charId': 'x', 'name': name, 'rarity': stars, 'elite': elite,
             'level': level, 'skillLevel': 7, 'favor': 0, 'skin': None}
        if with_skills:
            c['skills'] = [{'id': 's1', 'name': '', 'mastery': 3},
                           {'id': 's2', 'name': '', 'mastery': 0},
                           {'id': 's3', 'name': '', 'mastery': 0}]
            c['modules'] = [{'id': 'uniequip_002_x1', 'name': '', 'level': 3}]
        else:                                   # MAA 本地识别的形态
            c['skills'] = []
            c['modules'] = []
        return {'chars': [c]}

    six, five = by_stars[6], by_stars[5]
    maa = copilot.build_owned(snap(six, 6, 2, 60, with_skills=False))
    o = maa[copilot.norm(six)]
    assert o['skillKnown'] is False, 'MAA 导入的干员应标 skillKnown=False'

    skl = copilot.build_owned(snap(six, 6, 2, 60, with_skills=True))
    assert skl[copilot.norm(six)]['skillKnown'] is True, '有技能数据的账号不能放宽'

    # v2 作业：技能/模组要求一律不判（改动前这里全是 False）
    for req in ({'elite': 2, 'level': 60, 'skill_level': 9},
                {'elite': 2, 'level': 60, 'skill_level': 7},
                {'elite': 2, 'level': 60, 'module': 3}):
        assert copilot.req_met({'name': six, 'skill': 2, 'requirements': req}, o), \
            'MAA 导入号不该被技能/模组要求拦下：%r' % req
    # 但等级照旧要卡
    assert not copilot.req_met({'name': six, 'skill': 2,
                                'requirements': {'elite': 2, 'level': 61}}, o), \
        '等级不够必须拦下'
    low = copilot.build_owned(snap(six, 6, 1, 60, with_skills=False))
    assert not copilot.req_met({'name': six, 'skill': 2,
                                'requirements': {'elite': 2, 'level': 60}},
                               low[copilot.norm(six)]), \
        '精英阶段不够必须拦下（精一 60 不满足精二 60）'

    # v1 作业：按星级补等级默认，且不带技能要求
    for stars, want in ((6, (2, 60)), (5, (1, 60)), (4, (1, 60)),
                        (3, (1, 55)), (2, (0, 30)), (1, (0, 30))):
        name = by_stars[stars]
        req = copilot.effective_req({'name': name, 'skill': 1}, stars, strict_skill=False)
        assert (req['elite'], req['level']) == want, \
            '%d 星默认等级应为 %r，实际 %r' % (stars, want, (req['elite'], req['level']))
        assert 'skill_level' not in req and 'module' not in req, \
            '没有技能数据时不该再要求技能/模组：%r' % req
        assert req.get('implied') is True, '默认要求仍要带 implied 标记'

    maa_five = copilot.build_owned(snap(five, 5, 1, 60, with_skills=False))
    assert copilot.req_met({'name': five, 'skill': 1}, maa_five[copilot.norm(five)]), \
        '五星精一 60 该满足 v1 默认'
    maa_low = copilot.build_owned(snap(five, 5, 0, 55, with_skills=False))
    assert not copilot.req_met({'name': five, 'skill': 1}, maa_low[copilot.norm(five)]), \
        '五星精零 55 不该满足 v1 默认（精一 60）'

    # 有技能数据的账号：行为保持原样（专精 0 该被专三要求拦下）
    assert not copilot.req_met({'name': six, 'skill': 2,
                                'requirements': {'skill_level': 9}},
                               skl[copilot.norm(six)]), \
        '有技能数据的账号不能被顺手放宽'
    assert copilot.effective_req({'name': six, 'skill': 1}, 6)['skill_level'] == 9, \
        'v1 默认对正常账号仍要含专三'

    # 详情副本：带账号时展示与判定一致，不带账号时保持原样
    content = {'opers': [{'name': six, 'skill': 2,
                          'requirements': {'elite': 2, 'level': 60,
                                           'skill_level': 9, 'module': 3}}]}
    dop = copilot.detail_opers(content, maa)
    # 展示副本的合并要求键与搜索侧统一为 'req'（#63）；'requirements' 是
    # 原始作业内容的字段，保留不动
    assert 'skill_level' not in dop[0]['req'], dop[0]['req']
    assert 'module' not in dop[0]['req'], dop[0]['req']
    assert dop[0]['skillKnown'] is False
    assert copilot.detail_opers(content, skl)[0]['req']['skill_level'] == 9
    assert copilot.detail_opers(content)[0]['req']['skill_level'] == 9, \
        '不带账号上下文时不该改变展示'
    v1 = {'opers': [{'name': six, 'skill': 1}]}      # v1 条目：本来没有 requirements
    copilot.detail_opers(v1, maa)
    assert 'requirements' not in v1['opers'][0], '展示副本不能污染原始 content'

    # 搜索用的 detail 也要如实反映（前端据此显示「只比等级」提示）
    mode, missing, training, _total, detail, _six, _w = copilot.match_operation(content, maa)
    assert mode == 'ready' and not training, (mode, training)
    assert detail[0]['skillKnown'] is False
    assert 'skill_level' not in detail[0]['req'], detail[0]['req']


def check_copilot_substitution():
    """干员替换（#92）：塞1 由 黍1 顶替——匹配判可用 + 写 MAA 重写 + 边界不触发

    规则表见 copilot.SUB_RULES（force 档：账号有黍且按塞雷娅条目的要求判
    「等价练度」即换，塞雷娅自己有没有、达不达标都不看）。匹配侧与写入侧
    必须同一个判定（sub_rule_for），两边口径不能漂。
    """
    from core import copilot

    def own(name, elite=2, level=60, main=7, mastery=(3, 0, 0), skill_known=True):
        c = {'charId': 'x', 'name': name, 'rarity': 6, 'elite': elite,
             'level': level, 'skillLevel': main, 'favor': 0, 'skin': None,
             'skills': ([{'id': 's%d' % (i + 1), 'name': '', 'mastery': m}
                         for i, m in enumerate(mastery)]
                        if skill_known else []),
             'modules': []}
        return copilot.build_owned({'chars': [c]})

    saria1 = {'name': '塞雷娅', 'skill': 1,
              'requirements': {'elite': 2, 'level': 60, 'skill_level': 7}}
    content = {
        'stage_name': 'act55side_s01',
        'opers': [dict(saria1)],
        'groups': [{'name': '奶', 'opers': [dict(saria1)]}],
        # 两条动作都按名字点名塞雷娅：替换后名字要跟着改（无坐标的动作
        # MaaCore 拿名字去场上找人，不改就指空）
        'actions': [{'type': 'UseSkill', 'name': '塞雷娅'},
                    {'type': 'Deploy', 'name': '塞雷娅', 'location': [4, 4],
                     'direction': 'Right'}],
    }
    shu = own('黍')

    # ① 没有 黍：塞雷娅 缺卡，顶层 + 组各计一个 missing → blocked
    m, miss, tr, _t, detail, _s, _w = copilot.match_operation(content, {})
    assert m == 'blocked' and len(miss) == 2, (m, miss)
    assert all(d.get('sub') is None for d in detail)

    # ② 有等价练度的 黍：整份作业判 ready（缺卡/练度不足都不再计），detail
    #    带替换标记给前端在详情里标注「由黍1替换塞1」
    m, miss, tr, _t, detail, _s, _w = copilot.match_operation(content, shu)
    assert m == 'ready' and not miss and not tr, (m, miss, tr)
    assert detail[0]['sub'] == {'name': '黍', 'skill': 1}, detail[0]['sub']
    assert detail[0]['ok'] is True and detail[0]['owned'] is False
    assert detail[1]['group'] is True and detail[1]['ok'] is True

    # ③ 写入侧重写：顶层与干员组里的塞雷娅都换成黍，requirements 原样保留，
    #    原始 content 不被改动（预取缓存跨账号共用，不能就地污染）
    out, notes = copilot.apply_substitutions(content, shu)
    assert out is not content and content['opers'][0]['name'] == '塞雷娅', \
        '原始 content 不能被就地改掉'
    assert out['opers'][0]['name'] == '黍' and out['opers'][0]['skill'] == 1
    assert out['opers'][0]['requirements'] == saria1['requirements']
    assert out['groups'][0]['opers'][0]['name'] == '黍'
    assert all(a['name'] == '黍' for a in out['actions']), out['actions']
    assert content['actions'][0]['name'] == '塞雷娅'   # 原始 content 未被改动
    assert notes and '黍' in notes[0], notes
    _assert_maa_parsable(out)
    # 没命中时不拷贝直接原样返回
    out2, notes2 = copilot.apply_substitutions(content, {})
    assert out2 is content and not notes2

    # ④ 边界：不换的几种情况
    #    黍练度不到（精一 60 ≠ 精二 60）
    weak = own('黍', elite=1, level=60)
    assert copilot.sub_rule_for(saria1, weak) is None
    #    专三要求但 黍1 没专精
    m3 = {'name': '塞雷娅', 'skill': 1,
          'requirements': {'skill_level': 9}}
    assert copilot.sub_rule_for(m3, own('黍', mastery=(0, 0, 0))) is None
    assert copilot.sub_rule_for(m3, shu) is not None, '黍1 专三该顶专三要求'
    #    技能号不是 1 不换（MaaCore 里 skill 缺省 0 = 不指定，也不算塞1）
    for sk in (0, 2, 3):
        assert copilot.sub_rule_for({'name': '塞雷娅', 'skill': sk}, shu) is None, sk
    #    黍已被作者写进阵容：再换会出现同名重复条目，不换
    both = {'stage_name': 'x', 'actions': [],
            'opers': [dict(saria1), {'name': '黍', 'skill': 1}]}
    assert copilot.sub_rule_for(saria1, shu,
                                siblings=['塞雷娅', '黍']) is None
    m, miss, *_ = copilot.match_operation(both, shu)
    assert len(miss) == 1 and miss[0] == '塞雷娅', (m, miss)
    outb, notesb = copilot.apply_substitutions(both, shu)
    assert not notesb and outb is both
    #    干员组内已有黍：组内成员不换（顶层无塞雷娅，整份不动）
    gonly = {'stage_name': 'x', 'actions': [], 'opers': [],
             'groups': [{'name': '奶', 'opers': [dict(saria1),
                                                 {'name': '黍', 'skill': 1}]}]}
    outg, notesg = copilot.apply_substitutions(gonly, shu)
    assert not notesg and outg is gonly

    # ⑤ force 档：塞雷娅 自己有且达标也照样换（黍是上位替代）
    bothok = {**shu, **own('塞雷娅')}
    r = copilot.sub_rule_for(saria1, bothok)
    assert r is not None and r['kind'] == 'force'
    dop = copilot.detail_opers({'opers': [dict(saria1)]}, bothok)
    assert dop[0]['owned'] is True and dop[0]['ok'] is True
    assert dop[0]['sub'] == {'name': '黍', 'skill': 1}

    # ⑥ MAA 识别导入的账号（无技能数据）：只比精英化/等级，替换同样成立
    maa_shu = own('黍', skill_known=False)
    assert copilot.sub_rule_for({'name': '塞雷娅', 'skill': 1}, maa_shu) is not None
    # 没带账号上下文的详情不判替换（前端不标）
    assert copilot.detail_opers({'opers': [dict(saria1)]})[0]['sub'] is None


def _assert_maa_parsable(content):
    """按 MaaCore CopilotConfig::parse 的致命校验复检，非法就抛 AssertionError

    对应 src/MaaCore/Config/Miscellaneous/CopilotConfig.cpp：
      parse_basic_info  读 stage_name
      parse_oper_usage  skill / skill_level / module 推出的精英要求 > 声明的 elite 直接判错
      parse_actions     Click 必须给 rect 或 location，Swipe 必须给 begin 与 end
    """
    from core import copilot

    assert content.get('stage_name'), 'stage_name 缺失'
    idx = copilot._char_index()
    opers = list(content.get('opers') or [])
    for g in (content.get('groups') or []):
        opers.extend(g.get('opers') or [])
    for op in opers:
        hit = idx.get(op.get('name') or '')
        if not hit:                       # MAA 查不到干员时跳过检查
            continue
        need = max(int(op.get('skill') or 0) - 1, 0)
        req = op.get('requirements') or {}
        sl = req.get('skill_level')
        if sl is not None:
            need = max(2 if int(sl) > 7 else (1 if int(sl) > 4 else 0), need)
        mod = req.get('module')
        if mod is not None and int(mod) > 0:
            need = max(2, need)
        if 'elite' in req and need > int(req.get('elite') or 0):
            raise AssertionError('干员 %s 需要精%d，但作业写的是精%s'
                                 % (op.get('name'), need, req.get('elite')))
    for a in (content.get('actions') or []):
        if a.get('type') == 'Click' and 'rect' not in a and 'location' not in a:
            raise AssertionError('Click 动作缺 rect/location')
        if a.get('type') == 'Swipe' and ('begin' not in a or 'end' not in a):
            raise AssertionError('Swipe 动作缺 begin/end')


def check_copilot_normalize():
    """作业站原始 json 常带非法练度要求，MaaCore 会 parse failed（作业集整体起不来）。

    这里造一份必然被 MaaCore 拒收的样本，断言 normalize_for_maa 能修成合法，
    并且修的是副本、不动调用方手里那份。
    """
    from core import copilot, resources

    chars = list((resources.char_table() or {}).values())
    low = next((c['name'] for c in chars if int(c.get('rarity') or 0) == 0), None)
    mid = next((c['name'] for c in chars if int(c.get('rarity') or 0) == 3), None)
    assert low and mid, '资源包里找不到一星/四星干员，无法构造样本'

    content = {
        'stage_name': 'smoke_01',
        'opers': [
            # 四星、技能 1、技能等级 7 → 需要精一，但写的是精 0（真实踩过的坑）
            {'name': mid, 'skill': 1, 'requirements': {'elite': 0, 'level': 45, 'skill_level': 7}},
            # 一星，没有技能 1
            {'name': low, 'skill': 1},
        ],
        'groups': [
            # 技能专精九级 → 需要精二
            {'name': 'g1', 'opers': [
                {'name': mid, 'skill': 2, 'requirements': {'elite': 0, 'skill_level': 9}}]},
        ],
        'actions': [
            {'type': 'Deploy', 'name': mid, 'location': [1, 2], 'direction': 'Right'},
            {'type': 'Skill', 'name': mid, 'location': [1, 2]},          # 名与坐标同时给
            {'type': 'Click'},                                           # 缺 rect/location
            {'type': 'Swipe', 'begin': [1, 2]},                          # 缺 end
            {'type': 'Click', 'rect': [0, 0, 10, 10], 'location': [1, 2]},
            {'type': 'UnknownType'},                                     # Core 直接跳过
        ],
        'doc': {'title': 'smoke'},
    }

    try:
        _assert_maa_parsable(content)
    except AssertionError:
        pass
    else:
        raise AssertionError('样本本身应当是 MaaCore 不接受的，测试失去意义')

    fixed, notes = copilot.normalize_for_maa(content)
    assert notes, '修正过程没有留下任何说明'
    _assert_maa_parsable(fixed)

    assert fixed['opers'][0]['requirements']['elite'] == 1, fixed['opers'][0]
    assert fixed['opers'][1]['skill'] == 0, '一星的技能 1 应被清成 0'
    assert fixed['groups'][0]['opers'][0]['requirements']['elite'] == 2

    types = [a.get('type') for a in fixed['actions']]
    assert types == ['Deploy', 'Skill', 'Click', 'UnknownType'], types
    skill = fixed['actions'][1]
    assert 'name' not in skill and 'role' not in skill, '名与坐标同时给时该清掉名字'
    click = fixed['actions'][2]
    assert 'rect' in click and 'location' not in click, 'rect 与 location 同时给时该只留 rect'
    assert fixed['actions'][0].get('name') == mid, 'Deploy 的干员名不该被清'

    # 深拷贝：调用方手里的原始内容不能被改
    assert content['opers'][0]['requirements']['elite'] == 0
    assert len(content['actions']) == 6


def check_copilot_difficulty():
    """difficulty 是位标志：0/缺失=普通、1=普通、2=突袭、3=通用

    写 MAA 时按标志拆条：通用作业要落「普通 + 突袭」两条，共用同一个作业文件。
    """
    from core import copilot

    cases = [(None, 1), (0, 1), (1, 1), (2, 2), (3, 3), ('2', 2), ('x', 1)]
    for raw, want in cases:
        got = copilot.difficulty_flags({'difficulty': raw})
        assert got == want, 'difficulty=%r 应为 %d，实际 %d' % (raw, want, got)
    assert copilot.difficulty_text(1) == '普通'
    assert copilot.difficulty_text(2) == '突袭'
    assert copilot.difficulty_text(3) == '通用'


def check_copilot_variants():
    """有突袭版的关卡拆两行：普通行只要普通可用的、突袭行只要突袭可用的

    通用作业（difficulty=3）两边都要出现；没有突袭版的关卡只出一行。
    同时确认关卡表里 #f# / #s 这类变体不会被当成独立关卡重复列出。
    """
    from core import copilot, resources

    stage = {'stageId': 'act13side_ex01', 'code': 'NL-EX-1', 'name': '都市怪谈',
             'activity': '长夜临光', 'raid': True}
    rows = [
        {'id': 1, 'difficulty': 1, 'mode': 'ready'},
        {'id': 2, 'difficulty': 2, 'mode': 'ready'},
        {'id': 3, 'difficulty': 3, 'mode': 'ready'},
        {'id': 4, 'difficulty': 3, 'mode': 'borrow'},
    ]
    normal, raid = copilot.stage_variants(stage, rows, limit=10)
    assert normal['stage']['variant'] == 'normal', '第一行应该是普通'
    assert raid['stage']['variant'] == 'raid', '第二行应该是突袭'
    assert [r['id'] for r in normal['ops']] == [1, 3, 4], \
        '普通行应含普通与通用作业，实际 %r' % [r['id'] for r in normal['ops']]
    assert [r['id'] for r in raid['ops']] == [2, 3, 4], \
        '突袭行应含突袭与通用作业，实际 %r' % [r['id'] for r in raid['ops']]
    assert normal['total'] == 3 and raid['total'] == 3
    assert normal['counts']['ready'] == 2 and raid['counts']['ready'] == 2

    # 没有突袭版的关卡只有一行，variant 固定 normal
    plain = copilot.stage_variants(dict(stage, raid=False), rows, limit=10)
    assert len(plain) == 1 and plain[0]['stage']['variant'] == 'normal', '无突袭版的关卡不该拆行'

    # 写 MAA 的条数由「加的时候在哪一行」决定，不是无脑按难度标志展开
    assert copilot.entry_variants(3, 'normal') == [False], '从普通行加通用作业只写普通'
    assert copilot.entry_variants(3, 'raid') == [True], '从突袭行加通用作业只写突袭'
    assert copilot.entry_variants(3, None) == [False, True], '不指定行时按难度展开'
    # 选了哪一行就写哪一行，不再拿作业自己的位标志改主意（2026-11-19 用户报
    # 「选了突袭还是只打普通」：标漏/通用位作业被静默写成 IsRaid=false）
    assert copilot.entry_variants(2, 'normal') == [False], '选了普通行就写普通'
    assert copilot.entry_variants(1, 'raid') == [True], '选了突袭行就写突袭'

    # 资源层：变体关不重复出现，主关带 raid 标记
    nl_ex1 = resources.resolve('NL-EX-1')['stages']
    assert len(nl_ex1) == 1, 'NL-EX-1 只应有一条，实际 %d' % len(nl_ex1)
    assert nl_ex1[0]['stageId'] == 'act13side_ex01' and nl_ex1[0]['raid'] is True
    # 粘 #f# 的 stage id 也要回落到主关
    assert resources.resolve('act13side_ex01#f#')['stages'][0]['stageId'] == 'act13side_ex01'


# ---------------------------------------------------------------- B12 v1 作业默认练度
def check_copilot_v1_default_req():
    """作业站 v1 老作业没有 requirements，练度要求未知。

    规则：没写练度的条目按星级补默认要求——六星精二60 + 专三（skill_level 9）、
    四五星精一60 + 技能7、三星精一55 + 技能7、一二星精零30 无技能。
    配置不够的号要被判成「需补练度」，不能再当成「无特殊要求」放行。
    详情里还要能看到补出来的默认值。
    """
    from core import copilot, resources

    table = resources.char_table() or {}
    by_stars = {}
    for c in table.values():
        if isinstance(c, dict) and c.get('name'):
            by_stars.setdefault(int(c.get('rarity') or 0) + 1, c['name'])

    def own(name, stars, elite, level, mastery=(0, 0, 0), main=7):
        return {'name': name, 'rarity': stars, 'elite': elite, 'level': level,
                'mainSkillLevel': main, 'masteryLevels': list(mastery), 'moduleLevels': {}}

    # 每个星级：默认要求 dict，以及「满足 / 差一点」的两个账号样本
    cases = [
        # stars  默认要求                          满足样本                    不满足样本
        (6, {'elite': 2, 'level': 60, 'skill_level': 9},
            (2, 60, (3, 3, 3)), (2, 60, (0, 0, 0))),      # 专精不够 → 拦下
        (5, {'elite': 1, 'level': 60, 'skill_level': 7},
            (1, 60, (0, 0, 0), 7), (1, 60, (0, 0, 0), 6)),  # 技能 6 级 → 拦下
        (4, {'elite': 1, 'level': 60, 'skill_level': 7},
            (1, 60, (0, 0, 0), 7), (0, 55, (0, 0, 0), 7)),
        (3, {'elite': 1, 'level': 55, 'skill_level': 7},
            (1, 55, (0, 0, 0), 7), (1, 54, (0, 0, 0), 7)),
        (2, {'elite': 0, 'level': 30},
            (0, 30, (0, 0, 0), 0), (0, 29, (0, 0, 0), 0)),
        (1, {'elite': 0, 'level': 30},
            (0, 30, (0, 0, 0), 0), (0, 1, (0, 0, 0), 0)),
    ]
    for stars, want, ok_args, bad_args in cases:
        name = by_stars.get(stars)
        assert name, '资源包里找不到 %d 星干员，无法构造样本' % stars
        op = {'name': name, 'skill': 1}          # v1 条目：没有 requirements
        req = copilot.effective_req(op, stars)
        for k, v in want.items():
            assert req.get(k) == v, '%d 星默认要求 %s 应为 %r，实际 %r' % (stars, k, v, req.get(k))
        assert req.get('implied') is True, '补出来的默认要求要带 implied 标记'
        assert 'requirements' not in op, 'effective_req 不能往原条目里塞字段'
        assert copilot.req_met(op, own(name, stars, *ok_args)), \
            '%s %r 应满足默认要求' % (name, ok_args)
        assert not copilot.req_met(op, own(name, stars, *bad_args)), \
            '%s %r 不该被当成可用（v1 作业不是无要求）' % (name, bad_args)

    # 专精检查认条目里的技能序号：skill=2 看第二技能的专精
    op6 = {'name': by_stars[6], 'skill': 2}
    assert not copilot.req_met(op6, own(by_stars[6], 6, 2, 60, mastery=(3, 0, 0))), \
        '二技能没专精不该放行'
    assert copilot.req_met(op6, own(by_stars[6], 6, 2, 60, mastery=(3, 3, 0)))

    # 写了练度的 v2 条目不受默认值影响
    op2 = {'name': by_stars[6], 'skill': 2, 'requirements': {'elite': 1, 'level': 1}}
    assert copilot.effective_req(op2, 6)['elite'] == 1, '明确写了要求的不能被默认覆盖'
    assert 'implied' not in copilot.effective_req(op2, 6)

    # 压级号 vs v1 作业：六星精一（无专精）+ 五星精零 → mode 应为 train，不再是 ready
    content = {'opers': [
        {'name': by_stars[6], 'skill': 2},
        {'name': by_stars[5], 'skill': 1},
    ], 'groups': []}
    owned_map = {
        copilot.norm(by_stars[6]): own(by_stars[6], 6, 1, 60),
        copilot.norm(by_stars[5]): own(by_stars[5], 5, 0, 40),
    }
    mode, missing, training, total, detail, _six, _w = copilot.match_operation(content, owned_map)
    assert not missing, '两个干员都拥有，不该判缺人'
    assert mode == 'train', '压级号打 v1 作业应判需补练度，实际 %r' % mode
    assert training == [by_stars[6], by_stars[5]], training
    assert all(d['req'].get('implied') for d in detail), 'detail 里应带默认练度要求'

    # 满练号（精二60 + 专三 / 精一60 + 技能7）打同一份 v1 作业：应为 ready
    owned_map[copilot.norm(by_stars[6])] = own(by_stars[6], 6, 2, 60, mastery=(3, 3, 3))
    owned_map[copilot.norm(by_stars[5])] = own(by_stars[5], 5, 1, 60, main=7)
    mode, missing, training, total, detail, _six, _w = copilot.match_operation(content, owned_map)
    assert mode == 'ready' and not training, '满练号打 v1 作业不该被误伤'

    # 详情弹窗用的 detail_opers：合并要求键为 'req'（与搜索侧统一，#63），
    # 也要补上默认
    dop = copilot.detail_opers(content)
    assert dop[0]['req']['elite'] == 2 and dop[0]['req']['implied']
    assert dop[0]['req']['skill_level'] == 9, '六星默认要带专三要求'
    assert 'requirements' not in content['opers'][0], '展示副本不能污染原始 content'


# ---------------------------------------------------------------- B10 悖论模拟
def check_paradox_plan():
    """悖论清单：解锁条件只看对应干员的精英化/等级

    悖论关卡是官方固定阵容，所以「能打不能打」= 这个干员的 elite/level 够不够；
    导入过的要能记住，下次默认不再勾。
    """
    from core import paradox

    t = paradox.table()
    assert t.get('count', 0) > 200, '悖论清单条数异常：%r' % t.get('count')
    for cid, e in (t.get('chars') or {}).items():
        assert e.get('stage', '').startswith('mem_'), '%s 的关卡代号不像悖论：%r' % (cid, e.get('stage'))
        assert e.get('name'), '%s 没有干员名' % cid
        assert e.get('elite') in (0, 1, 2), '%s 解锁精英化异常：%r' % (cid, e.get('elite'))

    sample = [(c, e) for c, e in sorted((t.get('chars') or {}).items()) if e['elite'] == 2]
    (a_cid, a_e), (b_cid, b_e) = sample[0], sample[1]
    snap = {'chars': [
        {'charId': a_cid, 'name': a_e['name'], 'rarity': 6, 'profession': '近卫',
         'elite': 2, 'level': 90},                        # 达标
        {'charId': b_cid, 'name': b_e['name'], 'rarity': 6, 'profession': '近卫',
         'elite': 1, 'level': 70},                        # 精英化不够
    ]}
    p = paradox.plan(snap)
    st = p['stats']
    assert st['owned'] == 2, '只应看到两个干员，实际 %r' % st
    assert st['ready'] == 1 and st['locked'] == 1, '达成判定错：%r' % st
    assert st['todo'] == 1 and st['imported'] == 0

    # 已导入标记：plan 要能读回来，且不再算进 todo
    paradox.mark_imported(snap, [a_e['stage']])
    p2 = paradox.plan(snap)
    assert p2['stats']['imported'] == 1 and p2['stats']['todo'] == 0, p2['stats']
    hit = [i for i in p2['items'] if i['stage'] == a_e['stage']][0]
    assert hit['imported'] is True and hit['importedAt'], hit


def check_maa_paradox_name():
    """写 MAA 时 Name 用可读名字，FilePath 仍按关卡代号命名"""
    src = open(os.path.join(REPO, 'backend', 'core', 'maa.py'), encoding='utf-8').read()
    assert "'Name': it.get('name') or stage_code" in src, 'maa.py 的 Name 取值被改回去了'
    assert "fname = '%s_%s.json' % (_safe(stage_code), cid)" in src, '作业文件名应仍用关卡代号'


# ---------------------------------------------------------------- C. 启动冒烟
def _copy_project(tmp):
    ignore = shutil.ignore_patterns(
        '.git', '.venv', 'venv', 'build', 'dist', 'config', 'skland',
        '__pycache__', '*.pyc', 'release')
    shutil.copytree(REPO, tmp, ignore=ignore, dirs_exist_ok=True)


def _wait_banner(proc, timeout=25):
    """从子进程输出里解析『界面 http://127.0.0.1:PORT/』"""
    import threading
    import time
    lines, ports = [], []

    def pump():
        for raw in proc.stdout:
            lines.append(raw.rstrip('\n'))
            m = re.search(r'127\.0\.0\.1:(\d+)', raw)
            if m:
                ports.append(int(m.group(1)))

    threading.Thread(target=pump, daemon=True).start()
    deadline = time.time() + timeout
    while time.time() < deadline:
        if ports or proc.poll() is not None:
            break
        time.sleep(0.2)
    return (ports[0] if ports else None), lines


def _get(url, timeout=5):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.status, r.read()


def check_boot_smoke():
    tmp = tempfile.mkdtemp(prefix='maaprts-smoke-')
    try:
        _copy_project(tmp)
        # 源码模式数据根默认落 LOCALAPPDATA，冒烟必须指回临时目录：
        # 既隔离真实数据，也顺带验证副本根零新增（数据目录不许再落 cwd）。
        # data/ 先建好再拍快照，别让数据根本身算作「新增」
        data_root = os.path.join(tmp, 'data')
        os.makedirs(data_root, exist_ok=True)
        before = set(os.listdir(tmp))
        env = dict(os.environ, PYTHONIOENCODING='utf-8',
                   MAA_PRTS_DATA_ROOT=data_root)
        proc = subprocess.Popen(
            [sys.executable, '-u', 'backend/main.py', '--no-window'],
            cwd=tmp, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding='utf-8', errors='replace')
        try:
            port, lines = _wait_banner(proc)
            assert port, '启动未输出端口；输出：\n  ' + '\n  '.join(lines[-8:])
            base = 'http://127.0.0.1:%d' % port

            for path in PROBE_API:
                status, _body = _get(base + path)
                assert status == 200, '%s 状态码 %s' % (path, status)

            status, body = _get(base + '/api/bootstrap')
            envelope = json.loads(body.decode('utf-8'))
            assert envelope.get('ok'), 'bootstrap 返回失败：%s' % envelope.get('error')
            paths = (envelope.get('data') or {}).get('paths') or {}
            acc = (paths.get('accounts') or '').rstrip('\\/')
            assert acc.endswith('config'), '账号数据路径不对：%s' % paths.get('accounts')
            assert 'skland' not in paths, 'paths 不应再报告 skland 键'
            assert (paths.get('tokens') or '').endswith('tokens.json'), \
                'token 文件路径不对：%s' % paths.get('tokens')

            applog = os.path.join(data_root, 'debug', 'app.log')
            assert os.path.isfile(applog), '没有生成 <数据根>/debug/app.log'
            assert not os.path.isdir(os.path.join(data_root, 'config', 'skland')), \
                'config/skland 不应被预创建（新布局无此目录）'
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

        # 运行前后对比：副本根一个新目录都不许有——数据走 MAA_PRTS_DATA_ROOT
        new = set(os.listdir(tmp)) - before
        assert not new, '运行后仓库根出现新增（数据没走数据根？）：%s' % sorted(new)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------- B18 剧情关不进搜索
def check_story_stage_filter():
    """剧情关（stage_table 里 isStoryOnly）只有剧情没有战斗，作业站永远不会有作业。

    以前它们会混进活动展开，每个活动都顶着几行「共 0 份 / 打不了」。
    现在：新资源包靠 stage['story'] 标记；旧包没有这个字段时靠代号/id 兜底，
    两条路径都不能让剧情关出现在搜索结果里，也不能误伤真实战斗关。
    """
    from core import resources

    # 1. 兜底规则本身：三种形态都要认出来，且不影响普通关卡
    cases = [
        ({'id': 'act13side_st01', 'code': 'NL-ST-1'}, True),   # 活动剧情关
        ({'id': 'a003_st01', 'code': 'OF-ST1'}, True),         # 代号无第二个连字符
        ({'id': 'st_08-01', 'code': '10-1'}, True),            # 主线纯剧情节点
        ({'id': 'spst_08-01', 'code': 'EG-3'}, True),          # 主线剧情片段
        ({'id': 'act13side_10', 'code': 'NL-10'}, False),      # 活动战斗关
        ({'id': 'main_08-01', 'code': '8-1'}, False),          # 主线战斗关
        ({'id': 'act13side_tr01', 'code': 'NL-TR-1'}, False),  # 教学关不是剧情关
    ]
    for st, want in cases:
        got = resources._is_story(dict(st))
        assert got is want, '%r 的剧情判定应为 %s，实际 %s' % (st, want, got)

    # 2. 新包以官方字段为准，不再看代号（标了 story=false 就不该被兜底误杀）
    assert resources._is_story({'id': 'act13side_st01', 'code': 'NL-ST-1',
                                'story': False}) is False

    # 3. 实际关卡表里剧情关已经没了
    codes = [s['code'] for s in resources._stages()]
    assert codes, '资源包没加载到关卡'
    left = [c for c in codes if resources._is_story({'id': '', 'code': c})]
    assert not left, '_stages() 里还有剧情关：%s' % left[:5]

    # 4. 搜剧情关代号：给一张「剧情关」卡（mode=story），不能当成战斗关返回。
    #    以前是整条过滤掉、搜了落空；现在能看到这一关存在，但挂不了机
    for kw in ('NL-ST-1', 'EG-3'):
        r = resources.resolve(kw)
        assert r['mode'] == 'story', '搜 %s 应返回剧情卡，实际 %s' % (kw, r['mode'])
        assert r['stages'] and all(s['story'] for s in r['stages']), \
            '%s 返回了非剧情关' % kw
    r = resources.resolve('NL-10')
    assert r['mode'] == 'stage' and len(r['stages']) == 1, \
        'NL-10 是战斗关，必须还能搜到：%r' % r['mode']

    # 4.5 代号既是剧情关、又是章节前缀时（12-1 / 12-10 ~ 12-19），
    #     必须展开成章节系列，不能被剧情卡抢走
    r = resources.resolve('12-1')
    assert r['mode'] == 'activity' and len(r['stages']) > 3, \
        '12-1 应展开成第 12 章系列，实际 %s / %d 关' % (r['mode'], len(r['stages']))

    # 5. 活动展开不带剧情关，但战斗关一个不能少
    r = resources.resolve('act13side')
    assert r['mode'] == 'activity' and r['stages'], 'act13side 应展开成活动'
    assert not [s for s in r['stages'] if s['code'].startswith('NL-ST')], \
        '活动展开里还有 NL-ST：%s' % [s['code'] for s in r['stages']][:6]
    assert any(s['code'] == 'NL-EX-7' for s in r['stages']), '战斗关被误删了'


# ------------------------------------------------- B20 资源包幂等
def check_pack_idempotent():
    """自动同步的前提：同一份上游数据，任何时候生成都得到同一个包。

    以前 version 是「生成日期」、fingerprint 又把 version 算进去，
    隔天重跑就会凭空变出新指纹，全体用户白弹一次「资源已更新」。
    """
    import importlib.util

    path = os.path.join(REPO, 'resources', 'make_pack.py')
    spec = importlib.util.spec_from_file_location('mp_under_test', path)
    mp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mp)

    # 1. 游戏版本 → 展示版本
    assert mp.norm_version('26-10-29-15-36-11-33649006') == '2026.10.29'
    assert mp.norm_version('2026-10-29') == '2026.10.29'
    assert mp.norm_version('') == ''

    # 2. 指纹只看内容：同内容必同指纹，换内容必变
    args = ({'char_a': {'name': 'A'}}, {'sk': 'S'}, {'eq': {'n': 1}},
            [{'id': 'main_01-07', 'code': '1-7'}], {'z': {'name': 'Z'}},
            {'act1': {'name': '活动'}})
    fp1 = mp.content_fingerprint(*args)
    fp2 = mp.content_fingerprint(*args)
    assert fp1 == fp2, '同内容生成了不同指纹：%s / %s' % (fp1, fp2)
    changed = (args[0], args[1], args[2], args[3], args[4],
               {'act1': {'name': '活动改'}})
    assert mp.content_fingerprint(*changed) != fp1, '内容变了指纹却不变'

    # 3. 仓库里这份包必须带新字段，且 version 是游戏版本而不是生成日期
    with open(os.path.join(REPO, 'resources', 'arknights.json'), encoding='utf-8') as f:
        pack = json.load(f)
    assert re.match(r'^\d{4}\.\d{2}\.\d{2}$', pack.get('version') or ''), \
        '资源包 version 格式不对：%r' % pack.get('version')
    assert re.match(r'^[0-9a-f]{8}$', pack.get('fingerprint') or ''), \
        '资源包 fingerprint 应为 8 位十六进制'
    for key in ('gameVersion', 'sourceCommit'):
        assert key in pack, '资源包缺字段 %s（自动同步依赖它）' % key

    # 4. manifest 与包对得上
    with open(os.path.join(REPO, 'resources', 'pack-manifest.json'), encoding='utf-8') as f:
        man = json.load(f)
    item = (man.get('packs') or {}).get('arknights') or {}
    assert item.get('fingerprint') == pack['fingerprint'], 'manifest 与资源包指纹不一致'
    assert item.get('sha256') and item.get('urls'), 'manifest 缺校验值或下载地址'

    # 5. 版本口径切换不能弹「更新到更旧的版本」
    from core import version as vmod
    assert vmod._is_older('2026.10.29', '2026.11.07'), '口径迁移应判成「更旧」并静默处理'
    assert not vmod._is_older('2026.11.07', '2026.10.29')
    assert not vmod._is_older('v2.3.0', '2026.10.29'), '非点分三段的版本号不该误判'


# ------------------------------------------------- B21 资源更新校验
def check_pack_verify():
    """客户端换包前的三道闸：sha256、大小、条数不许变少。

    任何一条不满足都必须拒绝落盘——半截包覆盖下去就是「资源表全空」。
    """
    import hashlib
    from core import packsync

    path = os.path.join(REPO, 'resources', 'arknights.json')
    raw = open(path, 'rb').read()
    good = {'size': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
    data = packsync._verify('arknights', raw, good)
    assert data.get('counts', {}).get('chars') == json.loads(raw)['counts']['chars']

    # 校验值不对
    bad = dict(good, sha256='f' * 64)
    try:
        packsync._verify('arknights', raw, bad)
        raise AssertionError('sha256 不对却通过了校验')
    except RuntimeError:
        pass

    # 大小不对
    try:
        packsync._verify('arknights', raw, dict(good, size=len(raw) - 1))
        raise AssertionError('大小不对却通过了校验')
    except RuntimeError:
        pass

    # 条数变少（把干员砍到 1 个，其余字段照抄，sha256 仍是对的）
    shrunk = json.loads(raw)
    shrunk['counts'] = dict(shrunk.get('counts') or {}, chars=1)
    raw2 = json.dumps(shrunk, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    meta2 = {'size': len(raw2), 'sha256': hashlib.sha256(raw2).hexdigest()}
    try:
        packsync._verify('arknights', raw2, meta2)
        raise AssertionError('条数变少却通过了校验')
    except RuntimeError as e:
        assert '比本地少' in str(e), '拒绝原因不对：%s' % e

    # 不是 json
    try:
        packsync._verify('arknights', b'not json', {'size': 8, 'sha256': ''})
        raise AssertionError('坏 json 却通过了校验')
    except RuntimeError:
        pass


# ------------------------------------------------- B22 程序自更新
def check_app_update():
    """版本比较、安装包校验、安装脚本的替换边界。

    这里最容易出事的三处：脏 tag 触发更新、压缩包路径穿越、
    替换时误删 config/。安装脚本（install.ps1）不在冒烟里真跑，
    退一步断言它生成的文本：程序本体全换（含 version.json），用户数据不动，
    并且不许再退回会死锁的进程列表管道。
    """
    import hashlib
    import io
    import zipfile
    from core import appupdate as A

    # 1. 版本比较
    assert A.parse_version('v2.4.0') == (2, 4, 0, 1, 0, 0)
    assert A.parse_version('2.4.0-beta.2') == (2, 4, 0, 0, 1, 2)
    assert A.parse_version('v2.5.0-rc1') == (2, 5, 0, 0, 2, 1)
    assert A.is_newer('v2.10.0', '2.9.0'), '2.10 必须大于 2.9（按数字比，不是字符串比）'
    assert not A.is_newer('v2.4.0-beta.1', '2.4.0'), '预发布不该比同号正式版新'
    assert A.is_newer('v2.4.0', '2.4.0-beta.1')
    assert not A.is_newer('v2.4.0', '2.4.0')
    # 预发布段位 alpha < beta < rc：只比序号会把 rc1 判到 beta.2 之下（#52）
    assert A.is_newer('v2.5.0-rc1', 'v2.5.0-beta.2'), 'rc 必须大于 beta'
    assert A.is_newer('v2.5.0-beta.3', 'v2.5.0-alpha.9'), 'beta 必须大于 alpha'
    assert A.is_newer('v2.5.0-beta.2', 'v2.5.0-beta.1'), '同段位比序号'
    for junk in ('', 'latest', 'v2', '2.4', 'v2.4.0.1', 'release-2.4'):
        assert A.parse_version(junk) is None, '脏 tag 不该解析成功：%r' % junk
        assert not A.is_newer(junk, '2.0.0'), '脏 tag 不该触发更新：%r' % junk

    # 2. 按架构选包 + digest 解析
    asset = A._pick_asset([
        {'name': 'MAA-PRTS-v2.4.0-win-arm64.zip'},
        {'name': 'MAA-PRTS-v2.4.0-win-x64.zip'},
        {'name': 'source.tar.gz'},
    ])
    assert asset and asset['name'].endswith('%s.zip' % A._arch()), asset
    assert A._digest_sha256({'digest': 'sha256:AB12'}) == 'ab12'
    assert A._digest_sha256({}) == ''

    # 3. 安装包完整性
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        zf.writestr('MAA-PRTS/MAA-PRTS.exe', b'MZ' + b'\0' * 4096)
        zf.writestr('MAA-PRTS/_internal/x.dll', b'\0' * 2048)
    good = buf.getvalue()
    meta = {'size': len(good), 'sha256': hashlib.sha256(good).hexdigest()}
    A._verify_zip(good, meta)          # 不抛就算过

    for label, m in (
        ('sha256 不对', dict(meta, sha256='0' * 64)),
        ('大小不对', dict(meta, size=len(good) - 1)),
    ):
        try:
            A._verify_zip(good, m)
            raise AssertionError('%s却通过了校验' % label)
        except RuntimeError:
            pass

    # 不含 exe 的包必须拒
    noexe = io.BytesIO()
    with zipfile.ZipFile(noexe, 'w') as zf:
        zf.writestr('MAA-PRTS/readme.txt', b'hi')
    raw = noexe.getvalue()
    try:
        A._verify_zip(raw, {'size': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()})
        raise AssertionError('压缩包里没有 exe 却通过了校验')
    except RuntimeError:
        pass

    # 4. 路径穿越（zip-slip）必须拒
    evil = io.BytesIO()
    with zipfile.ZipFile(evil, 'w') as zf:
        zf.writestr('MAA-PRTS/MAA-PRTS.exe', b'MZ')
        zf.writestr('../../evil.exe', b'x')
    evil.seek(0)
    try:
        with zipfile.ZipFile(evil) as zf:
            A._safe_members(zf)
        raise AssertionError('压缩包里的 ../ 没有拦住')
    except RuntimeError as e:
        assert '可疑路径' in str(e), e

    # 5. 安装脚本：只碰程序本体，用户数据一个都不能出现在替换范围里
    tmp = tempfile.mkdtemp(prefix='maaprts-appupd-')
    backup = A.update_dir
    try:
        A.update_dir = lambda: tmp
        stage = os.path.join(tmp, 'stage', 'MAA-PRTS')
        os.makedirs(stage, exist_ok=True)
        exe = os.path.join(stage, 'MAA-PRTS.exe')
        with open(exe, 'wb') as f:
            f.write(b'MZ')
        script = A._write_installer(exe, '2.4.0')
        assert script and os.path.isfile(script), '安装脚本没生成'
        assert script.endswith('install.ps1'), '安装脚本必须是 .ps1（cmd 版会死锁）'
        text = open(script, encoding='utf-8-sig').read()

        # 2026-11-08 真机事故：cmd 版用 `tasklist | find` 等进程退出，那条管道
        # 在 Windows 上会死锁（cmd 不关写端，find 等不到 EOF），安装卡死在第一步，
        # 用户只看到一个黑窗口。这两个词不许再出现在安装脚本里。
        low = text.lower()
        assert 'tasklist' not in low and 'find ' not in low, \
            '不许再用进程列表管道等待退出（会死锁）'
        assert 'Get-Process -Id $ParentPid' in text, '等待旧进程必须按 PID'
        assert 'stage\\MAA-PRTS' in text, '包内路径拼错了'
        assert '/MIR' in text, '_internal 必须用 /MIR，新版本删掉的旧 DLL 要清掉'
        # 版本号读的是包内 version.json：漏了会「装完还是旧版本 → 反复提示更新」
        assert 'version.json' in text, '安装脚本必须一起替换并校验 version.json'
        # robocopy 0-7 都是成功（1=有复制、3=有额外文件），8 以上才是真失败
        assert '$rc -ge 8' in text, 'robocopy 失败必须中断，不能半新半旧地启动'
        # 用户数据目录只允许出现在 robocopy 的 /XD 排除列表里
        for keep in ('config', 'debug', 'resources'):
            hits = [ln.strip() for ln in text.splitlines() if re.search(r'\b%s\b' % keep, ln)]
            assert len(hits) == 1 and '/XD' in hits[0], \
                '%s 只应出现在 /XD 排除列表里，实际：%s' % (keep, hits)
        # 装失败也得把旧版拉起来，别把用户扔在「程序没了」的状态里
        assert 'install-error.txt' in text and 'Start-Process' in text, \
            '失败路径要留痕并重新拉起旧版本'

        # 2026-11-15 真机：MAA.exe 把 _internal 里的 VCRUNTIME140*.dll 捞去加载，
        # robocopy 镜像 rc=9，装到一半回滚，用户看到「更新完还是旧版本」还不知
        # 道为什么。脚本必须重试，并把 robocopy 点名的文件写进错误提示。
        assert 'install-robocopy.log' in text, '镜像失败要留下 robocopy 明细，别只剩一个 rc'
        assert 'for ($i = 1; $i -le 4; $i++)' in text, '_internal 镜像要重试，不能一次失败就回滚'
        assert 'Start-Sleep -Seconds 2' in text, '重试之间要等占用方释放文件'

        # 7. 安装前预检：MAA 在跑时必须拦下并点名 MAA，别让用户白重启一次
        #（不去逐个试开 _internal：MAA-PRTS 自己就锁着二十多个，那样恒误报）
        import inspect as _inspect
        assert 'precheck()' in _inspect.getsource(A.install), 'install() 必须先跑预检'
        from core import maa as M
        was = M.is_running
        M.is_running = lambda: True
        try:
            why = A.precheck()
            assert 'MAA' in why, 'MAA 在跑时预检必须拦住并点名 MAA，实际：%r' % why
        finally:
            M.is_running = was

        # 拉起方式：PowerShell + 无窗口，且不能再走 cmd
        import inspect
        src = inspect.getsource(A.launch) + inspect.getsource(A._powershell)
        assert 'powershell.exe' in src and 'install.ps1' in src, '应该用 PowerShell 跑安装脚本'
        assert 'cmd.exe' not in src, '不要再回到 cmd 批处理'
        assert 'CREATE_NO_WINDOW' in src, '必须无窗口拉起，否则用户会看到黑窗口'

        # 6. API 不通时的兜底：按命名规则拼地址，照样能下载
        fb = A._fallback_asset('v2.4.0')
        assert fb['degraded'] and fb['sha256'] == '' and fb['size'] == 0, fb
        assert fb['name'] == 'MAA-PRTS-v2.4.0-win-%s.zip' % A._arch(), fb['name']
        assert fb['urls'][0].endswith('/releases/download/v2.4.0/' + fb['name']), fb['urls'][0]
        assert len(fb['urls']) == 3, '直链 + 两个反代都要有：%s' % fb['urls']

        # 没有 size/sha256 时不能把残包当「已下载」，否则解压必失败
        bad = os.path.join(tmp, 'broken.zip')
        with open(bad, 'wb') as f:
            f.write(b'not a zip')
        assert not A._match(bad, {'size': 0, 'sha256': ''}), '残包被当成了已下载'
    finally:
        A.update_dir = backup
        shutil.rmtree(tmp, ignore_errors=True)

# ---------------------------------------------------------------- B19 主线难度变体
def check_mainline_difficulty_variants():
    """主线难度体系（按章梳理，作业站按完整 stageId 索引作业）：

      0-8 章  main_N-M（普通）+ #f#（突袭，不单独成行，raid 标记挂主关）
      9 章    easy_N-M（简单）+ main_N-M（标准，带突袭）
      10-14 章 easy_/main_/tough_ 三套独立 id（简单/标准/磨难），搜代号默认磨难在前
      15-17 章 main_N-M（普通）+ main_N-M#s（险地，独立 stage_name 成行）
    """
    from core import copilot, resources

    # 搜代号返回全部难度变体；默认档（normal）用来出标题
    r = resources.resolve('12-7')
    assert r['mode'] == 'stage' and len(r['stages']) == 3, \
        '12-7 应有简单/标准/磨难三行，实际 %d' % len(r['stages'])
    byid = {s['stageId']: s for s in r['stages']}
    assert set(byid) == {'easy_12-06', 'main_12-06', 'tough_12-06'}, set(byid)
    assert byid['easy_12-06']['difficulty'] == 'easy' and byid['easy_12-06']['difficultyCN'] == '简单'
    assert byid['tough_12-06']['difficulty'] == 'tough' and byid['tough_12-06']['difficultyCN'] == '磨难'
    assert byid['main_12-06']['difficulty'] == 'normal'
    assert byid['main_12-06']['difficultyCN'] == '标准', '有简单档的章节，标准行应标「标准」'
    assert '简单' not in r['title'] and '平议生死' in r['title']

    # 15-17 章：普通 + #s 险地两行；粘 #s id 直接命中险地行（不再回落主关）
    r = resources.resolve('15-3')
    assert len(r['stages']) == 2, '15-3 应有普通/险地两行，实际 %d' % len(r['stages'])
    risky = [s for s in r['stages'] if s['stageId'] == 'main_15-02#s']
    assert risky and risky[0]['difficulty'] == 'risky' and risky[0]['difficultyCN'] == '险地'
    r = resources.resolve('main_15-02#s')
    assert [s['stageId'] for s in r['stages']] == ['main_15-02#s']
    # 险地行不带 raid 标记（15+ 章没有 #f#），普通行也不带
    assert not any(s['raid'] for s in resources.resolve('15-3')['stages'])

    # 9 章：简单 + 标准（标准带突袭 raid 标记，徽标叫「标准」不叫「普通」）
    r = resources.resolve('9-7')
    assert {s['stageId'] for s in r['stages']} == {'easy_09-06', 'main_09-06'}
    m9 = [s for s in r['stages'] if s['stageId'] == 'main_09-06'][0]
    assert m9['raid'] is True and m9['difficultyCN'] == '标准'

    # 0-8 章行为不变：只有主关一行，raid 标记挂主关，徽标仍叫「普通」（difficultyCN 空）
    r = resources.resolve('1-7')
    assert [s['stageId'] for s in r['stages']] == ['main_01-07'] and r['stages'][0]['raid'] is True
    assert r['stages'][0]['difficultyCN'] == ''

    # 系列视图：10-14 章要按简单/标准/磨难分开导入，简单行得看得见；
    # 9 章及以下仍不摆（0-9 章的导入菜单只分普通/突袭），磨难/险地始终保留
    r = resources.resolve('12-1')
    assert r['mode'] == 'activity'
    assert [s for s in r['stages'] if s['difficulty'] == 'easy'], '10-14 章系列视图要有简单行'
    assert any(s['difficulty'] == 'tough' for s in r['stages'])
    assert not [s for s in resources.resolve('9-1')['stages'] if s['difficulty'] == 'easy'], \
        '0-9 章系列视图不该有简单行'

    # 拆行：磨难/简单各一行（variant=normal、不按位标志筛）；险地一行（variant=raid）
    rows = [{'id': 1, 'difficulty': 0, 'mode': 'ready'},   # 位标志没标也照收
            {'id': 2, 'difficulty': 3, 'mode': 'ready'}]   # 标了通用也不筛掉
    tough = copilot.stage_variants(dict(byid['tough_12-06']), rows, limit=10)
    assert len(tough) == 1 and tough[0]['stage']['variant'] == 'normal'
    assert [o['id'] for o in tough[0]['ops']] == [1, 2], '磨难行不该按位标志筛作业'
    risky_row = copilot.stage_variants(dict(risky[0]), rows, limit=10)
    assert len(risky_row) == 1 and risky_row[0]['stage']['variant'] == 'raid'

    # 写 MAA：险地一条 IsRaid=true（MaaCore 15+ 章用它切险地）；磨难/简单一条 IsRaid=false
    assert copilot.entry_variants(0, None, 'main_15-02#s') == [True]
    assert copilot.entry_variants(3, 'normal', 'main_15-02#s') == [True]
    assert copilot.entry_variants(3, None, 'tough_12-06') == [False], '磨难没有突袭，不许按通用位展开两条'
    assert copilot.entry_variants(0, None, 'easy_12-06') == [False]
    assert copilot.entry_variants(3, 'normal') == [False], '不带 stage_name 的旧语义不变'
    assert copilot.difficulty_text_for('main_15-02#s', 0) == '险地'
    assert copilot.difficulty_text_for('tough_12-06', 0) == '磨难'
    assert copilot.difficulty_text_for('easy_12-06', 0) == '简单'
    assert copilot.difficulty_text_for('main_01-07', 3) == '通用'

    # 行排序：同代号内 磨难 → 标准（→ 突袭/险地）→ 简单；代号间按流程位置
    def pack(sid, diff, variant=None):
        return {'stage': {'stageId': sid, 'difficulty': diff, 'variant': variant}}
    keys = [copilot.row_sort_key(pack(*k)) for k in [
        ('easy_12-06', 'easy', 'normal'), ('tough_12-06', 'tough', 'normal'),
        ('main_12-06', 'normal', 'normal'), ('main_12-06', 'normal', 'raid'),
        ('main_15-02#s', 'risky', 'raid'), ('main_15-02', 'normal', 'normal')]]
    assert keys[1] < keys[2] < keys[3] < keys[0], '磨难→标准→突袭→简单 的顺序不对：%r' % keys
    assert keys[4] < keys[5], '险地是 15+ 章的主难度，应排在普通行前面'

    # 流程顺序：关卡按游戏内先后排，TR 教学关插到 stage_table 记的解锁前置关后面
    def codes(kw):
        rows = []
        for s in resources.resolve(kw)['stages']:
            rows.extend(copilot.stage_variants(s, [], limit=1))
        rows.sort(key=copilot.row_sort_key)
        return [r['stage']['code'] for r in rows]

    tl = codes('TL')
    assert tl[:2] == ['TL-TR-1', 'TL-1'], 'TL-TR-1 应排在 TL-1 前面：%r' % tl[:4]
    dh = codes('DH')
    assert dh[0] == 'DH-TR-1', dh[:4]
    assert dh[dh.index('DH-5') + 1] == 'DH-TR-2', 'DH-TR-2 应紧跟 DH-5：%r' % dh[:10]
    tr = codes('TR-')
    assert tr[:3] == ['TR-1', 'TR-2', 'TR-3'], '主线 TR 应按章顺序排：%r' % tr[:8]
    assert tr.index('TR-11') == tr.index('TR-10') + 1, 'TR-11 位置未知，排在本章最前面即可'
    assert tr[-3:] == ['TR-26', 'TR-27', 'TR-28'], '15-17 章的 TR 排最后：%r' % tr[-4:]
    assert tr.index('TR-13') < tr.index('TR-15'), 'TR-13 落在 2 章（S2-7 之后），不该跑到 3 章后面'

    # 主线 S 支线关也是主线关：位置来自 stage_table 的解锁前置关，列表和「下一关」
    # 都按解锁顺序插进主线（2-1 → S2-1 → 2-2 → S2-2 → S2-3 → S2-4 → 2-3）
    ch2 = [s['code'] for s in resources.resolve('2')['stages']]
    assert ch2[:8] == ['TR-11', '2-1', 'S2-1', '2-2', 'S2-2', 'S2-3', 'S2-4', '2-3'], \
        '搜章节号 2 应按推图顺序带上 S2 和 TR：%r' % ch2[:10]
    assert ch2[-1] == '2-10' and 'S2-12' in ch2 and 'TR-S-2' in ch2, ch2[-4:]
    assert len(resources.resolve('S2')['stages']) == 12, 'S2 系列应有 12 关'
    # 纯章节号（2 / 2-）都能搜，且不夹带别的章 / 活动
    assert {s['code'] for s in resources.resolve('2-')['stages']} == set(ch2)
    assert not [s for s in resources.resolve('2')['stages']
                if s['zoneId'].startswith('act')], '章节视图不该混入活动关'
    # 主线 S 关必须全部登记解锁位置，漏一条就会掉到列表末尾
    sub_ids = {s['stageId'] for s in resources._stages()
               if re.match(r'^S\d+-\d+$', s['code'])}
    assert sub_ids and not (sub_ids - set(resources.SUB_AFTER)), \
        '主线 S 关没登记解锁位置：%r' % (sub_ids - set(resources.SUB_AFTER))

    # 下一关：同系列同难度推进；剧情关空缺跳过；章末返回 None；TR 参与推进
    def nxt(sid, diff):
        return resources.next_stage({'stageId': sid, 'difficulty': diff})
    assert nxt('tough_12-06', 'tough') == {
        'code': '12-8', 'stageId': 'tough_12-07', 'difficulty': 'tough',
        'difficultyCN': '磨难'}, '磨难行下一关应是 12-8 磨难'
    assert nxt('tough_12-09', 'tough')['code'] == '12-12', '12-11 是剧情关，下一关应跳到 12-12'
    assert nxt('main_15-02#s', 'risky')['code'] == '15-4', '险地行下一关应是 15-4 险地'
    assert nxt('main_01-07', 'normal')['code'] == '1-8'
    assert nxt('tough_12-18', 'tough') is None, '12 章磨难末关（12-20）没有下一关'
    # 活动关按活动内顺序推进（活动 id 数字没零填充，自然排序不能乱）
    act = resources.resolve('act13side')['stages']
    pair = next((act[i], act[i + 1]) for i in range(len(act) - 1)
                if act[i]['code'] == 'NL-9')
    got = resources.next_stage(pair[0])
    assert got and got['code'] == pair[1]['code'], \
        'NL-9 的下一关应是 %s，实际 %r' % (pair[1]['code'], got)

    # TR 教学关参与推进（位置来自 TR_AFTER）：TL-TR-1 在 TL-1 前面；主线
    # 0-1 → TR-1 → 0-2；未登记位置的 TR 排系列最前面
    # 2026-12-02 资源包补上 TL-EX/TL-S 系列之后，TL-10 后面接的是 TL-EX-1
    # （以前包里没有这些关卡，TL-10 直接是末关）；真正的末关是 TL-S-4。
    assert nxt('act55side_10', 'normal')['code'] == 'TL-EX-1', \
        'TL-10 之后应是 TL-EX-1（EX 系列 2026-12-02 起在包里）'
    assert nxt('act55side_s04', 'normal') is None, 'TL-S-4 是这套活动的末关'
    assert nxt('act13side_tr01', 'normal')['stageId'] == 'act13side_01', \
        'NL-TR-1 的下一关应是 NL-1'
    assert nxt('main_00-01', 'normal')['stageId'] == 'tr_01', '0-1 后面紧跟 TR-1'
    assert nxt('tr_01', 'normal')['stageId'] == 'main_00-02', 'TR-1 后面是 0-2'
    assert nxt('main_02-01', 'normal')['code'] == 'S2-1', '2-1 后面是 S2-1'
    assert nxt('sub_02-01', 'normal')['code'] == '2-2', 'S2-1 后面是 2-2'
    assert nxt('sub_02-04', 'normal')['code'] == '2-3', 'S2-4 打完才开 2-3'
    assert nxt('tr_13', 'normal')['code'] == '2-5', 'TR-13 后面是 2-5'
    assert nxt('main_02-10', 'normal') is None, '2-10 是第 2 章末关'
    # TR 判定覆盖全部 id 形态（tr_01 / _tr01 / -tr01 / lt_tr_01）
    for sid in ('tr_01', 'lt_tr_01', 'act55side_tr01', 'act2vmulti-tr01', 'act18side_tr_02'):
        assert resources._is_tr(sid), '%s 应判为 TR' % sid
    for sid in ('act55side_10', 'main_12-06', 'tough_12-06', 'main_15-02#s', 'hard_15-01'):
        assert not resources._is_tr(sid), '%s 不该判为 TR' % sid
    # TR_AFTER 是人工维护的扩展点：改完清一次缓存（flow 懒计算）就该生效
    old = resources.TR_AFTER.get('act55side_tr01')
    resources.TR_AFTER['act55side_tr01'] = 'act55side_05'
    resources.clear_cache()
    try:
        got = nxt('act55side_05', 'normal')
        assert got and got['stageId'] == 'act55side_tr01', \
            '登记后 TL-TR-1 应插在 TL-5 后面，实际 %r' % got
        got = nxt('act55side_tr01', 'normal')
        assert got and got['code'] == 'TL-6', '登记后的 TR 应能推进到锚点下一关'
    finally:
        if old is None:
            resources.TR_AFTER.pop('act55side_tr01', None)
        else:
            resources.TR_AFTER['act55side_tr01'] = old
        resources.clear_cache()


# ------------------------------------------------- B28 推荐排序与详情缺谁提示
def check_copilot_rank_band():
    """推荐排序：只有「可直接抄且评分 >= 9」才压过借人作业。

    用户反馈（2026-11-16）：最优推荐长期被低分全齐作业占住，旁边 10 分只差一个
    助战的作业反而排在后面。规则改成 mode_band：0 = 可直接抄 9 分以上、
    1 = 能打的（可直接抄但分不够 / 差一人可借）、2 = 需补练度、3 = 打不了，
    档内仍按账号选的算法（评分 / 少人 / 单核）。

    顺带断言详情弹窗的数据源：detail_opers 要给出 owned/ok（缺人与缺练度分得开），
    没传账号练度时两者必须是 None——否则整份作业都会被标成缺卡。
    """
    from core import copilot, resources

    def row(mode, rating, **kw):
        r = {'mode': mode, 'rating': rating, 'views': 0, 'total': 6,
             'weight': 0.0, 'singleCore': False}
        r.update(kw)
        return r

    # 分档：9 分是分水岭
    assert copilot.mode_band(row('ready', 10)) == 0
    assert copilot.mode_band(row('ready', 9)) == 0
    assert copilot.mode_band(row('ready', 8)) == 1, '8 分的全齐作业不该独占第一档'
    assert copilot.mode_band(row('borrow', 10)) == 1
    assert copilot.mode_band(row('train', 10)) == 2
    assert copilot.mode_band(row('blocked', 10)) == 3

    rows = [row('ready', 3, views=9999), row('borrow', 10),
            row('borrow', 9, views=5), row('ready', 10),
            row('train', 10), row('blocked', 10)]
    got = [(r['mode'], r['rating'])
           for r in sorted(rows, key=lambda r: copilot.rank_key(r, 'rating'))]
    assert got == [('ready', 10), ('borrow', 10), ('borrow', 9),
                   ('ready', 3), ('train', 10), ('blocked', 10)], \
        '评分优先的推荐顺序不对：%r' % (got,)

    # 少人 / 单核两种算法同样守分档：低分 ready 不能跳过一条高分 borrow
    for algo in ('fewer', 'single'):
        keys = {m: copilot.rank_key(row(m, 8 if m == 'ready' else 10), algo)[0]
                for m in ('ready', 'borrow', 'train')}
        assert keys['ready'] == keys['borrow'] == 1 and keys['train'] == 2, \
            '%s 算法的分档不对：%r' % (algo, keys)

    # 详情：谁缺练度、谁没有（借人对象），口径与搜索侧一致
    names = [c['name'] for c in (resources.char_table() or {}).values()
             if isinstance(c, dict) and int(c.get('rarity') or 0) + 1 == 6][:2]
    assert len(names) == 2, '资源包里找不到两个六星干员'
    weak, absent = names
    content = {'opers': [
        {'name': weak, 'skill': 1, 'requirements': {'elite': 2, 'level': 90}},
        {'name': absent, 'skill': 1, 'requirements': {'elite': 2, 'level': 60}},
    ]}
    owned = {copilot.norm(weak): {
        'name': weak, 'rarity': 6, 'elite': 1, 'level': 60, 'mainSkillLevel': 7,
        'masteryLevels': [0, 0, 0], 'moduleLevels': {}, 'skillKnown': True}}
    d = copilot.detail_opers(content, owned)
    assert d[0]['owned'] is True and d[0]['ok'] is False, '练度不够的要标 ok=False'
    assert d[1]['owned'] is False and d[1]['ok'] is False, '没有的干员要标 owned=False'
    assert d[0]['req'].get('elite') == 2, '详情里的要求仍按作业原文'
    d2 = copilot.detail_opers(content, None)
    assert all(o['owned'] is None and o['ok'] is None for o in d2), \
        '没传账号练度时不能声称谁缺谁有'


# ---------------------------------------------------------------- B23 作业黑名单
def check_story_stages(_tmp):
    """B29：剧情关双视图 + 森空岛进度解析

    剧情关（资源包里 story=True 的 208 条）以前被 _stages() 整条丢掉，导致
    两件事：搜 9-1 / TL-ST-1 这类「只有剧情关才有的代号」会落空；森空岛
    activity.zones 的 totalStage 含剧情关，两边口径永远对不上。
    """
    from core import progress, resources as R

    plain = R._stages()
    full = R._stages(True)
    assert all(not s['story'] for s in plain), '默认视图里混进了剧情关'
    stories = [s for s in full if s['story']]
    # 2026-12-02 资源包同步到 2026.11.27：新活动 act56side 带 3 个剧情关
    # （DS-ST-1/2/3），208 → 211
    assert len(stories) == 211, '剧情关应为 211 条，实际 %d' % len(stories)
    assert len(full) - len(plain) == len(stories), '两个视图的差应正好是剧情关条数'

    # 剧情关代号精确命中：TL-ST-1 这种前缀不可能被章节抢占；
    # 主线剧情关用 stageId 精确查（9-1 这个代号要让位给「第 9 章系列」展开，
    # 因为 9-10 ~ 9-19 都以它开头，见 B18 的 4.5）
    r = R.resolve('TL-ST-1')
    assert r['mode'] == 'story' and r['stages'][0]['stageId'] == 'act55side_st01'
    r = R.resolve('st_09-01')
    assert r['mode'] == 'story' and r['stages'][0]['code'] == '9-1', \
        'stageId 精确查剧情关失败：%r' % r['mode']

    # 系列搜索不带剧情关，但能算出「这一段里有几个剧情关」
    r = R.resolve('TL-')
    assert r['stages'] and not any(s['story'] for s in r['stages']), 'TL- 系列混进了剧情关'
    tips = R.stories_between(r['stages'])
    assert {s['code'] for s in tips} >= {'TL-ST-1', 'TL-ST-2'}, 'TL 系列的剧情关没找出来'
    assert all(s['story'] for s in tips), 'stories_between 返回了非剧情关'

    # 推图不能跳进剧情关
    nxt = R.next_stage({'stageId': 'main_09-01', 'difficulty': 'normal'})
    assert nxt and not R.story_of(nxt['stageId']), 'next_stage 指到了剧情关'
    after = R.stages_after('st_09-01')
    assert after and after[0]['code'] == '9-2', '剧情关之后应该是 9-2'
    assert not any(s['story'] for s in after), 'stages_after 里混进了剧情关'

    # 森空岛进度解析（结构取自 player/info 的真实返回）
    probe = {
        'status': {'level': 71, 'mainStageProgress': 'st_09-01',
                   'ap': {'current': 561, 'max': 127}},
        'campaign': {'records': [{'campaignId': 'camp_01', 'maxKills': 400},
                                 {'campaignId': 'camp_03', 'maxKills': 271}]},
        'activity': [{'actId': 'act55side', 'actReplicaId': 'act55side',
                      'zones': [{'zoneReplicaId': 'act55side_zone1',
                                 'clearedStage': 3, 'totalStage': 6}]}],
        'routine': {'daily': {'current': 1, 'total': 10},
                    'weekly': {'current': 0, 'total': 13}},
    }
    pr = progress.parse(probe)
    assert pr['main']['story'] is True and pr['main']['remaining'] > 0, '主线进度没解析出来'
    assert pr['main']['next']['code'] == '9-2', '主线下一关应是 9-2'
    assert [c['id'] for c in pr['campaign']] == ['camp_03', 'camp_01'], '没打满的剿灭应排前面'
    assert pr['campaign'][0]['full'] is False and pr['campaign'][1]['full'] is True
    assert pr['campaign'][0]['name'] == '龙门市区', 'camp_03 应叫龙门市区'
    a = pr['activities'][0]
    assert a['left'] == 3 and a['matched'] is True, '活动 zone 余量算错'
    assert a['name'] == '时间啊，向前！', '活动名应取正式名'
    assert pr['ap']['current'] == 561 and pr['routine']['daily']['total'] == 10
    assert progress.summary(pr)['mainRemaining'] == pr['main']['remaining']


# ---------------------------------------------------------------- B30 日志观测
def check_asstlog(_tmp):
    """B30：MAA 日志观测（增量读 / 轮转 / 事件归一 / 停滞判定 / 运行记录）

    这一层完全靠日志，不认识图。所以 MAA 升级改了格式，最坏结果只能少几个
    事件，不能抛异常——下面每条断言都在守这件事。
    """
    import time as _t
    from core import asstlog as A

    maa_dir = os.path.join(_tmp, 'obs')
    dbg = os.path.join(maa_dir, 'debug')
    os.makedirs(dbg, exist_ok=True)
    asst = os.path.join(dbg, 'asst.log')
    gui = os.path.join(dbg, 'gui.log')

    def stamp(ts):
        return _t.strftime('%Y-%m-%d %H:%M:%S', _t.localtime(ts)) \
            + '.%03d' % int((ts % 1) * 1000)

    def line(ts, body, tag='INF'):
        return '[%s][%s][Px1][Tx1] %s' % (stamp(ts), tag, body)

    now = _t.time()
    stage_body = ('SubTaskExtraInfo {"class":"asst::MultiCopilotTaskPlugin",'
                  '"details":{"file_name":"config\\\\copilot\\\\TL-1_101.json","id":0,'
                  '"stage_name":"act55side_01"},"subtask":"MultiCopilotTask",'
                  '"taskchain":"Copilot","taskid":1,'
                  '"what":"CopilotListLoadTaskFileSuccess"}')
    node_body = ('{"class":"asst::ProcessTask","cur_task":"Copilot@WaitUntilEndOfAction",'
                 '"details":{"cur_retry":18,"retry_times":20,'
                 '"to_be_recognized":["Copilot@SkipThePreBattlePlot",'
                 '"Copilot@EndOfAction"]},"subtask":"ProcessTask",'
                 '"taskchain":"Copilot","taskid":1}')
    with open(asst, 'w', encoding='utf-8') as f:
        f.write(line(now - 40, stage_body) + '\n')
        f.write(line(now - 30, node_body) + '\n')
    with open(gui, 'w', encoding='utf-8') as f:
        f.write(line(now - 45, 'AsstProxy | <2> Start Task Chain: Copilot, Task ID: 1') + '\n')

    w = A.Watcher(maa_dir, live=False)
    snap = w.poll()
    assert snap['state'] == 'running', '有链起点 + 新日志应判在跑：%r' % snap['state']
    assert snap['stage'] == 'act55side_01', snap['stage']
    assert snap['index'] == 0, snap['index']
    assert snap['node'] == 'Copilot@WaitUntilEndOfAction', snap['node']
    assert (snap['retry'], snap['retryTotal']) == (18, 20), snap['retry']

    # 增量：只读新追加的那一行，旧的不重复计数
    with open(asst, 'a', encoding='utf-8') as f:
        f.write(line(now - 5, stage_body.replace('act55side_01', 'act55side_02')
                     .replace('"id":0', '"id":1')) + '\n')
    snap = w.poll()
    assert snap['newEvents'] == 1, '增量读多算了：%d' % snap['newEvents']
    assert snap['stage'] == 'act55side_02', snap['stage']

    # 轮转：asst.log 被清空重写（变小）后要能从头读，不能卡在旧 offset
    # （用单独的目录，否则前面造的两关数据会被这一步冲掉）
    d3 = os.path.join(_tmp, 'obs3')
    os.makedirs(os.path.join(d3, 'debug'), exist_ok=True)
    f3 = os.path.join(d3, 'debug', 'asst.log')
    with open(f3, 'w', encoding='utf-8') as f:
        f.write(line(now - 40, stage_body) + '\n')
    w3 = A.Watcher(d3, live=False)
    assert w3.poll()['stage'] == 'act55side_01'
    with open(f3, 'w', encoding='utf-8') as f:
        f.write(line(now - 2, stage_body.replace('act55side_01', 'act55side_09')) + '\n')
    assert w3.poll()['stage'] == 'act55side_09', '轮转后没重新读'

    # 停滞：最后一条日志停在 200 秒前、重试已经打满 → stalled（不是 running）
    d2 = os.path.join(_tmp, 'obs2')
    os.makedirs(os.path.join(d2, 'debug'), exist_ok=True)
    with open(os.path.join(d2, 'debug', 'gui.log'), 'w', encoding='utf-8') as f:
        f.write(line(now - 200, 'AsstProxy | <2> Start Task Chain: Copilot, Task ID: 1') + '\n')
    with open(os.path.join(d2, 'debug', 'asst.log'), 'w', encoding='utf-8') as f:
        f.write(line(now - 195, node_body) + '\n')
    snap2 = A.Watcher(d2, live=False).poll()
    assert snap2['state'] == 'stalled', '停了 3 分钟该判停滞：%r' % snap2['state']
    ex = A.explain(snap2)
    assert ex['level'] == 'bad' and '卡' in ex['text'], ex
    assert ex['hint'], '停滞要给下一步提示'

    # clean_done：链跑完就收工，不能一直挂在 running
    with open(os.path.join(d2, 'debug', 'gui.log'), 'a', encoding='utf-8') as f:
        f.write(line(now - 1, 'AsstProxy | <2> Completed Task Chain: Copilot, Task ID: 1') + '\n')
    snap3 = A.Watcher(d2, live=False).poll()
    assert snap3['state'] == 'done', snap3['state']
    assert A.explain(snap3)['level'] == 'ok'

    # 运行记录：每换一关切一段，同一关的重复上报合并
    rows = A.failures(maa_dir, limit=10)
    assert len(rows) >= 2, '应能还原出至少两关：%r' % rows
    assert rows[0]['stageId'] == 'act55side_01', rows[0]
    assert all(r['code'] for r in rows), '运行记录要带关卡代号（查不到就回退 stageId）'

    # 认不出的行一律跳过，绝不抛
    for junk in ('', '乱七八糟一行', '[2026-11-16 10:00:00.000][ERR][Px1][Tx1] 报错',
                 '{"class":"asst::X"', '[]'):
        assert A.norm_asst(junk) is None, '非事件行不该产出事件：%r' % junk
        assert A.norm_gui(junk) is None


# ---------------------------------------------------------------- B31 多账号
def check_multiacct(tmp):
    """B31：多账号编排（切号名归一 / 一账号一档案 / AccountName 写入）"""
    from core import copilot, multiacct as M, settings

    _reset_config(tmp)
    # 切号名：MAA 是子串匹配，官方说明允许「123****4567 / 4567 / 23****45」
    # 三种写法。以前只认 3 位+4 星+4 位，用户照文档只给尾号就被判非法，
    # 助手只能反复追问，最后任务出不来（2026-11-17）。
    from core import acctname
    assert M.norm_account_name('5505') == '5505', '尾号要原样保留（MAA 认）'
    assert M.norm_account_name('1815505') == '181****5505'
    assert M.norm_account_name('18112345505') == '181****5505', '完整手机号也要能补成掩码'
    assert M.norm_account_name('181****5505') == '181****5505'
    assert M.norm_account_name('23****45') == '23****45', '部分掩码别被压星号'
    # 星号数量 / 全角 / 分隔符都不该让用户重填
    for raw, want in (('181＊5505', '181****5505'), ('181*5505', '181****5505'),
                      ('181***5505', '181****5505'), ('181 5505', '181****5505'),
                      ('181-5505', '181****5505'), ('（181）5505', '181****5505'),
                      ('１２３＊５５０５', '123****5505'),
                      ('181****  5505', '181****5505')):
        assert M.norm_account_name(raw) == want, (raw, M.norm_account_name(raw))
    assert M.norm_account_name('示例昵称') == '示例昵称'
    assert M.norm_account_name('abc示例#0384') == 'abc示例#0384', 'B 服用户名带 # 别被吃掉'
    assert M.norm_account_name('') == ''
    # 校验：官服只拦昵称，格式问题不归用户
    assert acctname.check('5505', '官服') == ('5505', '')
    assert acctname.check('136', '官服') == ('136', ''), '本机档案里就有 3 位片段'
    assert acctname.check('23****45', '官服')[0] == '23****45'
    nm, why = acctname.check('示例昵称', '官服')
    assert nm is None and '后 4 位' in why, (nm, why)
    assert acctname.check('示例昵称', 'bilibili服')[0] == '示例昵称'
    assert acctname.is_official_channel('') is True, '渠道缺失按官服算'
    assert acctname.is_official_channel('B服') is False
    # 档案名撞了就加序号，不覆盖用户原来的档案
    # 一律带 PRTS- 前缀：绝不覆盖用户自己那份档案
    taken = {'PRTS-a', 'PRTS-a_2'}
    assert M._profile_name('a', 'x', taken) == 'PRTS-a_3'
    assert M._profile_name('', '', set()) == 'PRTS-acct'

    # 排不出方案时必须明确说缺什么，不能悄悄返回一个空方案
    p = M.plan({'keyword': '', 'accounts': []})
    assert not p['ok'] and (p.get('missing') or p.get('error')), \
        '排不出方案要说明原因：%r' % p

    # 账号绑的 maaProfile 是**档案名**（moren / 136），不是切号名。拿它填
    # StartUp.AccountName，MAA 切号必然失败，整轮挂机死在「登录」这一步。
    old_c = M.candidates
    M.candidates = lambda: [{'file': 'x.json', 'name': '测试号',
                             'nickName': '测试号', 'channel': '官服',
                             'maaProfile': 'moren', 'accountName': '',
                             'maaDir': '', 'progress': {}}]
    try:
        pl = M.plan({'keyword': '', 'accounts': []})
        whys = {m.get('what') for m in pl['missing']}
        assert 'accountName' in whys, pl
        assert all(not r.get('accountName') for r in pl['accounts']), \
            '档案名不能冒充切号名：%r' % pl['accounts']
        # 用户给尾号就能过，且原样写进 rows
        pl = M.plan({'keyword': '', 'accounts': [], 'names': {'x.json': '5505'}})
        assert pl['accounts'][0]['accountName'] == '5505', pl['accounts'][0]
    finally:
        M.candidates = old_c

    # 假 MAA 目录：一个账号 → 一个档案，AccountName 与开关都写进去
    md = os.path.join(tmp, 'fakemaa')
    os.makedirs(os.path.join(md, 'config'), exist_ok=True)
    cfg = {'Current': 'Default', 'Configurations': {'Default': {
        'TaskQueue': [{'$type': 'StartUpTask', 'AccountName': '',
                       'AccountSwitchEnabled': False, 'TaskType': 'StartUp',
                       'Name': '开始唤醒', 'IsEnable': True}],
        'Copilot': {'TaskList': []},
    }}}
    with open(os.path.join(md, 'config', 'gui.new.json'), 'w', encoding='utf-8') as f:
        json.dump(cfg, f, ensure_ascii=False)

    old_fetch = copilot.fetch_prepared
    # 不联网：假装作业已经下好了
    copilot.fetch_prepared = lambda cid, *a, **k: (
        {'stage_name': 'main_01-07', 'opers': []}, 1, 'main_01-07', [], True)
    try:
        plan = {'maaDir': md, 'accounts': [{
            'file': 'x.json', 'name': '测试号', 'accountName': '181****5505',
            'profile': '181****5505', 'reuse': False,
            'ops': [{'copilotId': 1, 'stageCode': '1-7', 'title': 't'}],
        }]}
        res = M.apply(plan)
        assert res['profiles'] == ['PRTS-181****5505'], res
        with open(os.path.join(md, 'config', 'gui.new.json'), encoding='utf-8') as f:
            cfg2 = json.load(f)
        prof = cfg2['Configurations']['PRTS-181****5505']
        su = prof['TaskQueue'][0]
        assert su['AccountName'] == '181****5505', '切号名没写进 StartUpTask'
        assert su['AccountSwitchEnabled'] is True, '没打开切号开关'
        tl = prof['Copilot']['TaskList']
        assert len(tl) == 1 and tl[0]['CopilotId'] == 1, tl
        # 模板档案本身不能被改动
        assert cfg2['Configurations']['Default']['Copilot']['TaskList'] == []

        # set_tasklist / set_current：续跑与切号的底层，索引要重排
        from core import maa
        maa.set_current('PRTS-181****5505', md, close_first=False)
        assert maa.profiles(md)['current'] == 'PRTS-181****5505'
        maa.set_tasklist(tl, 'PRTS-181****5505', md, close_first=False)
        got = maa.tasklist('PRTS-181****5505', md)['items']
        assert len(got) == 1 and got[0]['Index'] == 0
        try:
            maa.set_current('不存在', md, close_first=False)
            raise AssertionError('切到不存在的档案应该报错')
        except ValueError:
            pass
    finally:
        copilot.fetch_prepared = old_fetch


# ---------------------------------------------------------------- B32 助手与 CLI
def check_agent_cli(tmp):
    """B32：内置助手的工具白名单 + 写操作闸门 + CLI 契约"""
    import contextlib
    import io as _io
    import time as _t

    from core import agent, settings
    import cli

    _reset_config(tmp)
    _patch_settings(tmp)      # 造账号/读账号都落在 tmp/config，别碰隔离根
    # 工具表与实现必须一一对应：多一个没实现 = 模型调到就崩
    names = {t['function']['name'] for t in agent.TOOLS}
    handlers = set(agent._HANDLERS) | set(agent._WRITE_HANDLERS)
    assert names == handlers, '工具表与实现不一致：%r' % (names ^ handlers)
    for t in agent.TOOLS:
        fn = t['function']
        assert fn.get('description'), '工具缺描述：' + fn['name']
        assert fn['parameters']['type'] == 'object'

    # 模型给错工具名不能把 loop 炸掉
    r = agent.run_tool('does_not_exist', {})
    assert isinstance(r, dict) and r.get('error'), '未知工具应返回 error'

    # 工具内部异常也要兜住
    r = agent.run_tool('op_detail', {'copilot_id': 'not-a-number'})
    assert isinstance(r, dict) and r.get('error'), '坏参数应兜成 error'
    assert r.get('hint'), '内部异常要带 hint，否则模型会原样重试同一个调用'

    # 账号字段对齐：list_accounts() 给的是 nickName/alias/channelName，
    # progress.summary() 给的是 mainRemaining/activityLeft。助手工具曾直接
    # 下标 'name'（KeyError，一问进度就报错）、又去取不存在的 'mainLeft' /
    # 'activityZones'（全是 null）。同一个坑踩过两次（CLI 一次、助手一次），
    # 这里用真实账号文件钉住字段名。
    acc = {
        'account': {'uid': '123', 'nickName': '测试号#0001',
                    'channelName': '官服', 'game': 'arknights', 'level': 120},
        'progress': {
            'main': {'stageId': 'main_15-17', 'code': '15-19', 'name': '直至，此刻',
                     'remaining': 5,
                     'next': {'code': '15-20', 'stageId': 'main_15-18',
                              'name': '得以重回'}},
            'campaign': [],
            'activities': [{'name': '孤星', 'left': 3, 'matched': True}],
        },
    }
    with open(os.path.join(tmp, 'config', '测试号#0001 官服.json'),
              'w', encoding='utf-8') as f:
        json.dump(acc, f, ensure_ascii=False)
    rows = agent.run_tool('list_accounts', {})['accounts']
    assert len(rows) == 1, '账号列表应读到造的账号：%r' % rows
    row = rows[0]
    assert row['name'] == '测试号#0001', '账号名要取 nickName/alias：%r' % row
    assert row['channel'] == '官服', row
    assert row['mainLeft'] == 5, 'mainLeft 要取 summary 的 mainRemaining：%r' % row
    assert row['mainKnown'] is True and row['activityLeft'] == 1, row
    pg = agent.run_tool('account_progress', {'account': row['file']})
    assert pg['summary']['mainRemaining'] == 5, pg
    assert pg['summary']['mainKnown'] is True, pg
    # 主线缺数据时不能靠 0 推断「已推完」
    acc['progress']['main'] = None
    with open(os.path.join(tmp, 'config', '测试号#0001 官服.json'),
              'w', encoding='utf-8') as f:
        json.dump(acc, f, ensure_ascii=False)
    pg = agent.run_tool('account_progress', {'account': row['file']})
    assert pg['summary']['mainKnown'] is False, 'main=null 要标成没数据：%r' % pg

    # 切号名：助手只问尾号，用户给什么格式都得吃下（原来 3+4 星+4 的死正则
    # 把「照 MAA 文档填的 5505」判成非法，助手反复追问，任务出不来）
    f = row['file']
    got, miss, err = agent._roster([], {f: '5505'}, '')
    assert not err and not miss and got[0]['accountName'] == '5505', (got, miss)
    for raw in ('181 5505', '181＊5505', '18112345505', '1815505'):
        got, miss, _ = agent._roster([], {f: raw}, '')
        assert got and got[0]['accountName'] == '181****5505', (raw, got, miss)
    # 清掉上面几轮写回账号文件的切号名，否则会走「saved」分支蒙过去
    from core import accounts as _accounts
    _accounts.save_maa_meta(f, {'accountName': ''})
    got, miss, _ = agent._roster([], {f: '测试号#0001'}, '')
    assert not got and miss, ('官服填昵称必须拦下（否则切号死循环）', got, miss)
    assert '后 4 位' in miss[0]['question'], miss[0]['question']

    # 写操作在 autoApply 关闭时必须停下来等用户点确认
    settings.save({'agent': {'baseUrl': 'https://api.deepseek.com/v1',
                             'model': 'deepseek-chat', 'autoApply': False}})
    agent._plans['t1'] = {'at': _t.time(), 'plan': {
        'maaDir': '', 'totalStages': 1, 'totalOps': 1,
        'accounts': [{'name': '测试号', 'accountName': '181****5505',
                      'ops': [{'stageCode': '1-7', 'copilotId': 1}]}],
    }}
    s = agent.Session()
    out = agent.run_tool('apply_plan', {'plan_id': 't1'}, s)
    assert out.get('need_confirm') is True, out
    assert s.pending and s.pending['action'] == 'apply_plan', s.pending
    assert '测试号' in (out.get('summary') or ''), '确认文案要写清楚给谁挂什么'

    # 助手没配 Key 时，状态要如实说「不能用」，不能假装可用
    st = agent.status()
    assert st['configured'] is False and st['hasKey'] is False
    # apiKey 绝不回显
    assert 'apiKey' not in st and 'key' not in st, st

    # CLI：输出形状 + 退出码是给外部 harness 的契约
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli.main(['doctor', '--maa-dir', os.path.join(tmp, 'nope')])
    body = json.loads(buf.getvalue())
    assert body['command'] == 'doctor' and 'ok' in body, body
    assert body['data']['ready'] is False, '空目录不该判就绪'
    assert rc in (0, 1, 2, 3), rc

    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli.main(['no_such_cmd'])
    assert rc == 2, '未知命令应回 2'
    assert json.loads(buf.getvalue())['ok'] is False

    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli.main(['stages'])
    assert rc == 2, '缺参数应回 2'
    assert 'hint' in json.loads(buf.getvalue())['error'], '错误要带 hint'

    # 关卡命令的出口必须过 resources：模型/脚本给的代号查不到就明确报错
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli.main(['stages', 'TL-'])
    body = json.loads(buf.getvalue())
    assert rc == 0 and body['data']['stages'], body
    assert any(s['code'] == 'TL-1' for s in body['data']['stages'])

    # 位置参数要跳过 --opt value：``ops --account 号.json TL-5`` 曾经把账号名
    # 当成关卡关键词
    assert cli._positionals(['--account', '号.json', 'TL-5']) == ['TL-5']
    assert cli._positionals(['TL-5', '--limit', '2']) == ['TL-5']

    # ``plan --stages TL-5`` 是文档里的写法，但 --stages 同时被当成数量上限，
    # 于是 int('TL-5') 直接炸 ValueError。不联网：把 plan 换成假的抓参数。
    seen = {}
    old_plan = cli.multiacct.plan
    cli.multiacct.plan = lambda req: (seen.update(req)
                                      or {'ok': False, 'warnings': ['测试']})
    try:
        buf = _io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(['plan', '--stages', 'TL-5', '--limit', '2'])
    finally:
        cli.multiacct.plan = old_plan
    assert rc == cli.EXIT_DECIDE, '排不出方案应回 3（该问用户），实际 %r' % rc
    assert seen.get('keyword') == 'TL-5', seen
    assert seen.get('limitStages') == 2, '--limit 要进 limitStages：%r' % seen



# ---------------------------------------------------------------- B33 任务编排
def check_maaplan(tmp):
    """B33：任务编排（GUI 队列 / 直连序列 / 档案隔离）

    两条路线各自的契约：
    - GUI 路线写 ``<档案>.TaskQueue``，**绝不能**放 Copilot —— MAA 的
      ``TaskQueueViewModel.InitializeItems`` 不认识 CopilotTask，会抛
      NotImplementedException，整个任务列表变空白（连别的任务也看不见）。
    - 直连路线 ``core_tasks`` 生成 MaaCore 的任务序列，Copilot 的
      ``filename`` 必须是绝对路径（相对路径不报错，就是静默不入队）。
    """
    from core import copilot, maacore, maaplan

    _reset_config(tmp)
    md = os.path.join(tmp, 'fakemaa3')
    os.makedirs(os.path.join(md, 'config', 'copilot'), exist_ok=True)
    user_prof = {
        'TaskQueue': [
            {'$type': 'StartUpTask', 'TaskType': 'StartUp', 'Name': '开始唤醒',
             'IsEnable': True, 'AccountName': 'mine', 'AccountSwitchEnabled': False},
            {'$type': 'FightTask', 'TaskType': 'Fight', 'Name': '理智作战',
             'IsEnable': True, 'StagePlan': ['1-7']},
            {'$type': 'RecruitTask', 'TaskType': 'Recruit', 'Name': '自动公招',
             'IsEnable': True},
            {'$type': 'InfrastTask', 'TaskType': 'Infrast', 'Name': '基建换班',
             'IsEnable': True},
        ],
        'Copilot': {'TaskList': []},
        'Gui': {'ConnectSettings': {'AdbPath': 'adb.exe', 'Address': 'emulator-5554',
                                    'Config': 'LDPlayer'},
                'StartUpSettings': {'RunDirectly': False}},
    }
    cfg = {'Current': 'mine',
           'Configurations': {'mine': json.loads(json.dumps(user_prof))}}
    with open(os.path.join(md, 'config', 'gui.new.json'), 'w', encoding='utf-8') as f:
        json.dump(cfg, f, ensure_ascii=False)

    # 1) GUI 队列：Copilot 必须被剔出去
    q, skipped = maaplan.build_queue(
        {'tasks': ['startup', 'copilot', 'fight'], 'stages': ['TL-5'],
         'ops': [{'copilotId': 1}]},
        user_prof['TaskQueue'])
    types = [t['TaskType'] for t in q]
    assert 'Copilot' not in types, 'GUI 队列不能有 CopilotTask：%r' % types
    assert 'StartUp' in types and 'Fight' in types, types
    assert any('自动战斗' in s for s in skipped), skipped

    # 2) 关卡写进 FightTask，模板里其它参数原样保留
    fq = next(t for t in q if t['TaskType'] == 'Fight')
    assert fq['StagePlan'] == ['TL-5'], fq
    assert fq['IsEnable'] is True

    # 3) 建档案：只多一份 PRTS-，用户那份一个字段都不变
    info = maaplan.ensure_profile(
        {'profile': '活动', 'accountName': '181****5505',
         'tasks': ['startup', 'fight'], 'stages': ['TL-5'], 'maaDir': md}, md)
    assert info['profile'] == 'PRTS-活动', info
    with open(os.path.join(md, 'config', 'gui.new.json'), encoding='utf-8') as f:
        cfg2 = json.load(f)
    assert 'PRTS-活动' in cfg2['Configurations']
    assert cfg2['Configurations']['mine'] == user_prof, '用户档案被改了'
    ours = cfg2['Configurations']['PRTS-活动']
    assert ours['Gui']['StartUpSettings']['RunDirectly'] is True, '没打开启动即跑'
    su = next(t for t in ours['TaskQueue'] if t['TaskType'] == 'StartUp')
    assert su['AccountName'] == '181****5505', su
    assert su['AccountSwitchEnabled'] is True, '没打开切号开关'

    # 4) 档案名：带前缀、保留 *（官服切号名就靠它）
    assert maaplan._profile_name({'accountName': '181****5505'}) == 'PRTS-181****5505'
    assert maaplan._profile_name({'profile': 'PRTS-x'}) == 'PRTS-x'
    assert maaplan._profile_name({}) == 'PRTS-挂机'

    # 5) 直连序列：StartUp 带切号、Fight 带关卡、渠道映射对
    seq = maaplan.core_tasks({'tasks': ['startup', 'fight'], 'stages': ['TL-5'],
                              'accountName': '181****5505',
                              'channel': 'bilibili服'})
    assert [t for t, _ in seq] == ['StartUp', 'Fight'], seq
    assert seq[0][1]['client_type'] == 'Bilibili', seq[0]
    assert seq[0][1]['account_name'] == '181****5505'
    # MaaCore 的 StartUpTask 只认 account_name/client_type/start_game_enabled
    # 三个键（给了非空 account_name 就切号），不许再发它不认的假参数
    assert 'account_switch_enabled' not in seq[0][1], seq[0][1]
    # 明说了不切号（switchAccount=False）时，切号名整个不发
    seq2 = maaplan.core_tasks({'tasks': ['startup'], 'accountName': '5505',
                               'switchAccount': False})
    assert 'account_name' not in seq2[0][1], seq2[0][1]
    assert seq[1][1]['stage'] == 'TL-5'

    # 6) 抄作业：filename 必须绝对路径（相对路径会被 MaaCore 静默丢掉）
    old = copilot.fetch_prepared
    copilot.fetch_prepared = lambda cid, *a, **k: (
        {'stage_name': 'act55side_05', 'opers': []}, 1, 'act55side_05', [], True)
    try:
        rows = maaplan.prepare_copilot([{'copilotId': 108609, 'stageCode': 'TL-5'}], md)
    finally:
        copilot.fetch_prepared = old
    assert rows, '作业列表是空的'
    assert os.path.isabs(rows[0]['filename']), rows[0]
    assert rows[0]['filename'].endswith('TL-5_108609.json'), rows[0]
    assert rows[0]['stage_name'] == 'TL-5', rows[0]
    # 必须是**关卡代号**不是作业内部 id（act55side_05）：MaaCore 的
    # MultiCopilotTaskPlugin 拿它去拼 `<代号>@Copilot@ClickStageName`，
    # 传内部 id 拼出来的 pipeline 不存在，OCR 永远匹配不上
    assert os.path.isfile(rows[0]['filename']), '作业文件没落盘'
    cq = maaplan.core_tasks({'tasks': ['copilot'], 'copilotList': rows,
                             'copilot': {'formation': True}})
    # core_tasks 会自动补一个 StartUp 在最前面（没有唤醒什么都跑不了）
    assert [t for t, _ in cq] == ['StartUp', 'Copilot'], cq
    cp = cq[-1][1]
    assert cp['copilot_list'][0]['filename'] == rows[0]['filename']
    assert cp['formation'] is True

    # 7) 渠道 → client_type
    for cn, code in [('官服', 'Official'), ('bilibili服', 'Bilibili'),
                     ('B服', 'Bilibili'), ('日服', 'YoStarJP'), ('', 'Official')]:
        assert maaplan.client_type_of(cn) == code, (cn, maaplan.client_type_of(cn))

    # 8) 引擎事件翻译（纯函数，不碰设备）
    eng = maacore.Engine.__new__(maacore.Engine)
    eng.connected = False
    eng._chain_starts = 0
    ev = eng._translate(maacore.MSG_CONNECTION_INFO, {'what': 'Connected'})
    assert ev['kind'] == 'connected' and eng.connected, ev
    ev = eng._translate(maacore.MSG_CONNECTION_INFO, {'what': 'ConnectFailed'})
    assert ev['kind'] == 'error', ev
    assert eng._translate(maacore.MSG_ALL_TASKS_COMPLETED, {})['kind'] == 'done'
    assert '自动战斗' in eng._translate(
        maacore.MSG_TASK_START, {'taskchain': 'Copilot'})['text']
    assert maacore._chain_cn('Fight') == '理智作战'

    # 9) 停挂机：直连跑的时候机器上没有 MAA 进程，只能让引擎自己 AsstStop。
    #    空表返回 0 就够——真停要设备，这里钉住「有这个出口且不会炸」。
    assert maacore.stop_all_live() == 0

    # 10) capabilities 带上核心版本位（GUI 6.20.1 但核心可能单独更新过，
    #     版本对不上时 AsstAppendTask 会静默不收，所以前端要能看到）
    cap = maaplan.capabilities(md)
    assert 'coreVersion' in cap and isinstance(cap['coreVersion'], str), cap
    assert len(cap['tasks']) == 9, len(cap['tasks'])
    assert all('available' in t for t in cap['tasks']), cap['tasks'][:1]

    # 11) build_run(start=false)：只建档案，不启动、不连模拟器
    from core import agent
    res = agent._start_build({
        'rows': [{'name': '测号', 'accountName': '181****5505'}],
        'tasks': ['startup', 'fight', 'copilot'], 'fightStages': ['TL-5'],
        'formation': True, 'start': False, 'maaDir': md, 'profileHint': '只配不跑',
    })
    assert res['started'] is False, res
    assert res['profiles'] == ['PRTS-只配不跑'], res
    assert 'copilotNote' in res, '抄作业配不进档案，必须如实告诉用户'
    with open(os.path.join(md, 'config', 'gui.new.json'), encoding='utf-8') as f:
        cfg3 = json.load(f)
    assert cfg3['Configurations']['mine'] == user_prof, '用户档案被改了'
    assert cfg3['Configurations']['PRTS-只配不跑']['TaskQueue'], '队列是空的'


def check_op_blacklist(tmp):
    """作业黑名单：条目按 MAA 代码存（maa://12345），归一化容错（裸数字补全、
    去重、非法丢弃）；fetch_ops 出口按代码滤，与作者黑名单同一出口"""
    from core import copilot, settings

    _reset_config(tmp)

    saved = settings.save({'opBlacklist': ['maa://1', '456', 456, 'x', 'maa://abc', '']})
    assert saved['opBlacklist'] == ['maa://1', 'maa://456'], saved['opBlacklist']
    settings.save({'opBlacklist': []})      # 归一化段存的条目别带进下面的过滤段

    # fetch_ops 出口过滤：patch 掉网络层，只验证过滤逻辑
    fake = [
        {'meta': {'id': 1, 'uploader_id': '10'}},
        {'meta': {'id': 2, 'uploader_id': '20'}},
        {'meta': {'id': 3, 'uploader_id': '30'}},
    ]
    orig = copilot._fetch_ops_raw
    copilot._fetch_ops_raw = lambda stage, pages=2, min_rating=0, force=False: list(fake)
    try:
        stage = {'stageId': 's', 'code': 'c'}
        got = [i['meta']['id'] for i in copilot.fetch_ops(stage)]
        assert got == [1, 2, 3], got
        settings.save({'opBlacklist': ['maa://2']})
        got = [i['meta']['id'] for i in copilot.fetch_ops(stage)]
        assert got == [1, 3], got                          # 作业黑名单按代码滤
        settings.save({'authorBlacklist': [{'id': '30', 'name': ''}]})
        got = [i['meta']['id'] for i in copilot.fetch_ops(stage)]
        assert got == [1], got                            # 作者黑名单同一出口
    finally:
        copilot._fetch_ops_raw = orig


# ---------------------------------------------------------------- B24 抽卡统计
def _grec(ts, pid, pname, rarity, name='干员'):
    return {'category': 'cat', 'poolId': pid, 'poolName': pname, 'charId': 'ch_' + name,
            'charName': name, 'rarity': rarity, 'isNew': False,
            'gachaTs': str(ts), 'pos': 0}


def check_gacha_stats(tmp):
    """抽卡统计（纯本地逻辑，不联网）：

    - 星级归一：明日方舟 0 基、终末地口径未知，统一到 1~6
    - 保底按 **池子 id** 连续计数、出六星清零；展示按池名合并（同名不同期不刷屏）
    - 缓存视图：有/无 token 都能看已有缓存，抽卡数/六星数与记录一致
    - 两个游戏账号即便 uid 相同也不能互相认领对方的文件
    """
    from core import api, gacha, updater

    _reset_config(tmp)

    # 1) 星级归一
    assert gacha._norm_rarity(5) == 6, '0 基 5 应该是六星'
    assert gacha._norm_rarity(0) == 0
    assert gacha._norm_rarity(6) == 6, '已是 1 基的 6 不能再 +1'
    assert gacha._norm_rarity(None) == 0 and gacha._norm_rarity('x') == 0

    # 2) 汇总：P1 抽 4 次出 2 个六星、P2 抽 1 次出 1 个六星，交替顺序不能串池
    base = 1700000000000
    recs = [
        _grec(base + 60000, 'P1', '标准寻访', 3),
        _grec(base + 120000, 'P1', '标准寻访', 6, '六星甲'),
        _grec(base + 180000, 'P1', '标准寻访', 5),
        _grec(base + 240000, 'P2', '限定寻访', 6, '六星乙'),
        _grec(base + 300000, 'P1', '标准寻访', 6, '六星丙'),
    ]
    s = gacha.summarize(list(reversed(recs)))     # 故意打乱输入顺序
    assert s['total'] == 5, s['total']
    assert s['sixCount'] == 3, s['sixCount']
    assert s['byRarity']['6'] == 3 and s['byRarity']['5'] == 1 and s['byRarity']['3'] == 1, s['byRarity']
    assert [x['charName'] for x in s['sixStars']] == ['六星丙', '六星乙', '六星甲'], s['sixStars']
    assert [x['pity'] for x in s['sixStars']] == [2, 1, 2], s['sixStars']
    assert s['avgPity'] == 1.7, s['avgPity']
    assert s['lastSixGap'] == 0, s['lastSixGap']       # 最新一条就是六星
    assert s['rate6'] == 0.6, s['rate6']
    assert [(p['poolName'], p['count'], p['six']) for p in s['pools']] == [
        ('标准寻访', 4, 2), ('限定寻访', 1, 1)], s['pools']

    # 2b) 卡池按最近抽卡时间倒序：抽得少但更近的池子排最上面（不按抽数排）
    late = [
        _grec(base + 10000, 'PA', '老池', 3),
        _grec(base + 20000, 'PA', '老池', 3),
        _grec(base + 30000, 'PA', '老池', 3),
        _grec(base + 40000, 'PB', '新池', 4),
    ]
    order = [p['poolName'] for p in gacha.summarize(late)['pools']]
    assert order == ['新池', '老池'], order           # 新池只 1 抽也排前面
    assert 'lastMs' not in gacha.summarize(late)['pools'][0], '排序字段不该外泄'
    assert s['records'][0]['charName'] == '六星丙', s['records'][0]
    assert s['firstAt'] and s['lastAt'] and s['firstAt'] < s['lastAt'], (s['firstAt'], s['lastAt'])

    # 3) 缓存视图：缓存与 token 相互独立（没 token 也能看历史）
    path = gacha.cache_path('测试 官服.json')
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump({'version': 1, 'updatedAt': '2026-11-10T18:00:00+08:00',
                   'game': 'arknights', 'uid': '1', 'records': recs}, f)
    meta = {'game': 'arknights', 'uid': '1', 'nickName': '测试'}
    v = gacha.view('测试 官服.json', 'TOKEN', meta)
    assert v['hasToken'] is True and v['count'] == 5 and v['summary']['total'] == 5, v
    v2 = gacha.view('测试 官服.json', '', meta)
    assert v2['hasToken'] is False and v2['summary']['sixCount'] == 3, v2

    # 4) 终末地账号快照：game/roleId 落盘，不写练度段
    snap = updater._ef_snapshot(
        {'uid': '697277796', 'roleId': '1447867726', 'nickName': '红颜断清梦',
         'channelName': '官服', 'serverName': 'China', 'level': 57}, 'TOKEN')
    assert snap['account']['game'] == 'endfield', snap['account']
    assert snap['account']['roleId'] == '1447867726'
    assert snap['stats'] == {} and snap['chars'] == [] and snap['missing'] == []

    # 5) 同 uid 跨游戏不串号：scan_accounts 必须按 game 隔离
    cfg = os.path.join(tmp, 'config')
    with open(os.path.join(cfg, 'A 官服.json'), 'w', encoding='utf-8') as f:
        json.dump({'account': {'uid': '999', 'game': 'arknights', 'nickName': 'A'}}, f)
    with open(os.path.join(cfg, 'A 终末地.json'), 'w', encoding='utf-8') as f:
        json.dump({'account': {'uid': '999', 'game': 'endfield', 'nickName': 'A'}}, f)
    ark = updater.scan_accounts(cfg)
    ef = updater.scan_accounts(cfg, 'endfield')
    assert list(ark) == ['999'] and ark['999'].endswith('A 官服.json'), ark
    assert list(ef) == ['999'] and ef['999'].endswith('A 终末地.json'), ef

    # 6) 路由已注册（前端抽卡统计的入口）
    assert '/api/gacha' in api.ROUTES and '/api/gacha/sync' in api.ROUTES

    # 7) 终末地星级是 1 基（4/5/6），不能套明日方舟那套 +1；非抽卡记录要丢掉
    assert gacha._norm_ef_rarity(4) == 4 and gacha._norm_ef_rarity(6) == 6
    assert gacha._norm_ef_rarity(None) == 0 and gacha._norm_ef_rarity(9) == 0
    assert gacha._ef_norm({'kind': 'gift_intel_book', 'seqId': '9'}, 'C') == {}
    w = gacha._ef_norm({'kind': 'draw', 'poolId': 'weaponbox_1_6_1', 'poolName': '篆玉申领',
                        'weaponId': 'wpn_1', 'weaponName': '呼啸守卫', 'rarity': 6,
                        'gachaTs': '1792038254646', 'seqId': '740'},
                       gacha.EF_WEAPON_CATEGORY)
    assert w['kind'] == 'weapon' and w['charName'] == '呼啸守卫' and w['charId'] == 'wpn_1', w
    assert w['rarity'] == 6 and w['pos'] == 740, w

    # 8) 终末地翻页：服务端只认 seq_id 游标（size/limit 全被忽略、每页固定 5 条），
    #    不传游标就永远只拿到最新一页；stop_below 接上本地缓存要立刻停
    calls = []

    def _fake_get(url, headers=None, timeout=25):
        q = dict(urllib.parse.parse_qsl(url.split('?', 1)[1]))
        calls.append(q)
        end = int(q.get('seq_id') or 21)
        rows = [{'kind': 'draw', 'seqId': str(i), 'rarity': 4, 'poolId': 'p',
                 'poolName': '池', 'gachaTs': str(1700000000000 + i)}
                for i in range(end - 1, max(0, end - 6), -1)]
        return {'code': 0, 'data': {'list': rows, 'hasMore': len(rows) >= 5}}

    _orig_get = gacha._get_json
    gacha._get_json = _fake_get
    try:
        full = gacha._ef_drain('http://x', {'token': 't'}, 'C', '测试')
        assert len(full) == 20, len(full)              # seq 21..1 一路翻到底
        assert calls[0].get('seq_id') is None, calls[0]
        assert 'size' not in calls[0] and 'page' not in calls[0], calls[0]
        assert len(calls) == 5, len(calls)
        calls.clear()
        part = gacha._ef_drain('http://x', {'token': 't'}, 'C', '测试', stop_below=17)
        assert len(part) == 5 and len(calls) == 1, (len(part), len(calls))
    finally:
        gacha._get_json = _orig_get

    # 9) 终末地两套口径：角色寻访与武器申领分开算（保底/出率不能混），总数是两者之和
    ef_recs = [
        {'category': 'c', 'kind': 'char', 'poolId': 'c1', 'poolName': '限定寻访',
         'charName': '角色甲', 'rarity': 6, 'gachaTs': str(base + 1000), 'pos': 11},
        {'category': 'c', 'kind': 'char', 'poolId': 'c1', 'poolName': '限定寻访',
         'charName': '角色乙', 'rarity': 4, 'gachaTs': str(base + 2000), 'pos': 12},
        {'category': 'w', 'kind': 'weapon', 'poolId': 'w1', 'poolName': '篆玉申领',
         'charName': '武器甲', 'rarity': 6, 'gachaTs': str(base + 3000), 'pos': 21},
    ]
    s2 = gacha.summarize(ef_recs)
    assert s2['total'] == 3 and s2['sixCount'] == 2, s2
    # 两套口径各给一份完整汇总（前端按 tab 分别渲染整套面板）
    assert s2['char']['total'] == 2 and s2['char']['sixCount'] == 1, s2['char']
    assert s2['weapon']['total'] == 1 and s2['weapon']['sixCount'] == 1, s2['weapon']
    assert s2['char']['rate6'] == 0.5 and s2['weapon']['rate6'] == 1.0, s2
    assert s2['char']['avgPity'] == 1 and s2['weapon']['avgPity'] == 1, s2
    # 每个 tab 的「按卡池」只含自己那一套，池子下面挂着自己的六星记录
    assert [p['poolName'] for p in s2['char']['pools']] == ['限定寻访'], s2['char']['pools']
    assert [p['poolName'] for p in s2['weapon']['pools']] == ['篆玉申领'], s2['weapon']['pools']
    wpool = s2['weapon']['pools'][0]
    assert wpool['kind'] == 'weapon' and wpool['six'] == 1, wpool
    assert [(x['charName'], x['pity']) for x in wpool['sixItems']] == [('武器甲', 1)], wpool
    assert [x['charName'] for x in s2['weapon']['sixStars']] == ['武器甲'], s2['weapon']['sixStars']
    assert [x['charName'] for x in s2['weapon']['records']] == ['武器甲'], s2['weapon']['records']
    assert s2['char']['firstAt'] and s2['weapon']['firstAt'] == s2['weapon']['lastAt'], s2
    # 全是角色记录时 weapon 为 None（前端据此决定要不要给武器池 tab）
    assert gacha.summarize(ef_recs[:2])['weapon'] is None
    assert {p['poolName']: p['kind'] for p in s2['pools']} == {
        '限定寻访': 'char', '篆玉申领': 'weapon'}, s2['pools']

    # 10) 旧版终末地缓存（version 1，只取了每池第一页且星级错位）直接作废重建
    ef_path = gacha.cache_path('旧 终末地.json')
    os.makedirs(os.path.dirname(ef_path), exist_ok=True)
    with open(ef_path, 'w', encoding='utf-8') as f:
        json.dump({'version': 1, 'game': 'endfield', 'uid': '9',
                   'records': [_grec(base, 'P', '限定寻访', 5)]}, f)
    assert gacha.load_cache('旧 终末地.json') == {}, 'v1 终末地缓存必须丢弃'
    with open(ef_path, 'w', encoding='utf-8') as f:
        json.dump({'version': 2, 'game': 'endfield', 'uid': '9',
                   'records': [_grec(base, 'P', '限定寻访', 5)]}, f)
    assert len(gacha.load_cache('旧 终末地.json').get('records') or []) == 1


# ---------------------------------------------------------------- B25 森空岛签到
def check_signin(_tmp):
    """森空岛签到（不联网，全用假客户端）：

    - 两套口径：方舟 POST {uid, gameId:1}；终末地 POST + header
      sk-game-role: 3_<roleId>_<serverId>（拿 uid 打方舟接口会 403）
    - 今天签过（方舟 records 里有今天的 ts / 终末地 hasToday）就不发签到请求
    - 签到撞 HTTP 403 = 今天已签到，算 already 不算失败
    - 没 token / 解不开 token / 终末地缺 roleId 一律跳过；坏 token 只登录一次
    - 同一角色被两个账号文件指向时只签一次
    """
    import types
    import urllib.error

    from core import accounts, api, signin

    now = time.time()
    rows = [
        {'file': 'a 官服.json', 'nickName': 'A', 'game': 'arknights', 'uid': '1', 'hasToken': True},
        {'file': 'b 官服.json', 'nickName': 'B', 'game': 'arknights', 'uid': '2', 'hasToken': True},
        {'file': 'c 终末地.json', 'nickName': 'C', 'game': 'endfield', 'uid': '9',
         'roleId': '1715413040', 'serverId': '1', 'hasToken': True},
        {'file': 'a-dup 官服.json', 'nickName': 'A2', 'game': 'arknights', 'uid': '1', 'hasToken': True},
        {'file': 'no-token.json', 'nickName': 'N', 'game': 'arknights', 'uid': '3', 'hasToken': False},
        {'file': 'bad 官服.json', 'nickName': 'X', 'game': 'arknights', 'uid': '4', 'hasToken': True},
        {'file': 'bad2 官服.json', 'nickName': 'Y', 'game': 'arknights', 'uid': '5', 'hasToken': True},
        {'file': 'd 官服.json', 'nickName': 'D', 'game': 'arknights', 'uid': '6', 'hasToken': True},
        {'file': 'e 终末地.json', 'nickName': 'E', 'game': 'endfield', 'uid': '10', 'hasToken': True},
        {'file': 'f 终末地.json', 'nickName': 'F', 'game': 'endfield', 'uid': '11',
         'roleId': '222', 'serverId': '2', 'hasToken': True},
    ]
    tokens = {'a 官服.json': 'T1', 'b 官服.json': 'T2', 'c 终末地.json': 'T3',
              'a-dup 官服.json': 'T1', 'no-token.json': '', 'bad 官服.json': 'BAD',
              'bad2 官服.json': 'BAD', 'd 官服.json': 'T403', 'e 终末地.json': 'T4',
              'f 终末地.json': 'T5'}

    class FakeSk:
        """假的森空岛客户端：记录请求，按 token 决定「今天签没签」"""

        made = []
        inst = {}

        def __init__(self, token, log=None):
            if token == 'BAD':
                raise RuntimeError('token 无效')
            FakeSk.made.append(token)
            FakeSk.inst[token] = self
            self.token = token
            self.posts = []

        def api_get(self, path, **kw):
            if path.startswith(signin.EF_PATH):
                assert kw.get('headers', {}).get('sk-game-role'), '终末地必须带 sk-game-role'
                return {'code': 0, 'data': {'hasToday': self.token != 'T5'}}
            return {'code': 0, 'data': {
                'records': ([{'ts': str(int(now))}] if self.token == 'T2' else [])}}

        def api_post(self, path, body=None, headers=None, **kw):
            self.posts.append((path, body, headers))
            if self.token == 'T403':
                raise urllib.error.HTTPError('u', 403, 'Forbidden', None, None)
            if path == signin.EF_PATH:
                return {'code': 0, 'data': {
                    'awardIds': [{'id': 'x'}],
                    'resourceInfoMap': {'x': {'name': '折金票', 'count': 2000}}}}
            return {'code': 0, 'data': {
                'awards': [{'resource': {'name': '合成玉'}, 'count': 300}]}}

    # 0) 纯函数：日期判定与终末地身份头
    assert signin._is_today(now) is True, '今天的时间戳应该判成今天'
    assert signin._is_today(now - 3 * 86400) is False, '三天前不是今天'
    assert signin._is_today('') is False and signin._is_today('x') is False
    h = signin._ef_headers({'roleId': '1', 'serverId': '2'})
    assert h['sk-game-role'] == '3_1_2', h          # gameId_roleId_serverId
    assert '/api/signin/run' in api.ROUTES, '签到接口没挂上 ROUTES'

    orig_rows, orig_tok = accounts.list_accounts, accounts.token_for
    orig_sk, orig_time = signin.skland.Skland, signin.time
    try:
        accounts.list_accounts = lambda: [dict(r) for r in rows]
        accounts.token_for = lambda f: tokens.get(f, '')
        signin.skland.Skland = FakeSk
        signin.time = types.SimpleNamespace(sleep=lambda s: None)   # 别真睡 0.4 秒 × 10

        res = signin.run('', log=lambda s: None)
        c = res['counts']
        assert c == {'ok': 2, 'already': 3, 'fail': 2, 'skip': 3}, c
        assert len(res['items']) == len(rows), len(res['items'])

        # 每个 token 只登录一次（a-dup 直接跳过，没有多登录一次 T1）
        assert FakeSk.made == ['T1', 'T2', 'T3', 'T403', 'T4', 'T5'], FakeSk.made

        # 方舟：POST {uid, gameId:1}
        path, body, _h = FakeSk.inst['T1'].posts[-1]
        assert path == signin.ARK_PATH and body == {'uid': '1', 'gameId': 1}, (path, body)

        # 终末地：body 为空，身份在头上
        path, body, hdr = FakeSk.inst['T5'].posts[-1]
        assert path == signin.EF_PATH and body is None, (path, body)
        assert hdr['sk-game-role'] == '3_222_2', hdr
        assert hdr['Origin'] == 'https://game.skland.com/', hdr

        # 今天签过的号不发签到请求
        assert FakeSk.inst['T2'].posts == [], FakeSk.inst['T2'].posts

        # 403 记成「已签到」而不是失败
        states = {i['file']: i['state'] for i in res['items']}
        assert states['d 官服.json'] == 'already', states
        assert states['e 终末地.json'] == 'skip', states     # 缺 roleId
        assert states['no-token.json'] == 'skip' and states['a-dup 官服.json'] == 'skip', states
        assert states['bad 官服.json'] == 'fail', states

        # 单号签到：只打这一个号
        one = signin.run('a 官服.json', log=lambda s: None)
        assert one['counts'] == {'ok': 1, 'already': 0, 'fail': 0, 'skip': 0}, one['counts']

        # 不存在的账号要报错，而不是悄悄当全局签
        try:
            signin.run('不存在.json', log=lambda s: None)
        except RuntimeError:
            pass
        else:
            raise AssertionError('不存在的账号应该报错')
    finally:
        accounts.list_accounts, accounts.token_for = orig_rows, orig_tok
        signin.skland.Skland, signin.time = orig_sk, orig_time

def check_skland_http_body(_tmp):
    """skland HTTP 错误响应体进任务日志（不联网，假 urlopen）：

    - 可重签名请求的 401：每轮重试行带响应体，重试耗尽抛出前再单记一行
    - 登录链（dict headers）的 401：不重试，抛出前只记一行响应体
    - 空响应体：不加 [HTTP] 行，重试行不带尾巴
    """
    import io
    import types
    import urllib.error
    from core import skland

    calls, logs = [], []
    body = b'{"code":10001,"message":"invalid sign"}'

    def fake_urlopen(req, timeout=None):
        calls.append(req)
        raise urllib.error.HTTPError(req.full_url, 401, 'Unauthorized', {},
                                     io.BytesIO(body))

    orig_urlopen, orig_time = urllib.request.urlopen, skland.time
    try:
        urllib.request.urlopen = fake_urlopen
        skland.time = types.SimpleNamespace(sleep=lambda s: None)

        # 可重签名请求：重签两轮后抛出，每轮日志都带响应体
        try:
            skland._http('GET', 'https://x/api', lambda: {}, note=logs.append)
        except urllib.error.HTTPError:
            pass
        else:
            raise AssertionError('401 重试耗尽应抛 HTTPError')
        assert len(calls) == 3, len(calls)
        assert logs == [
            '    [签名重试 1/2] HTTP 401 ' + body.decode(),
            '    [签名重试 2/2] HTTP 401 ' + body.decode(),
            '    [HTTP 401] ' + body.decode(),
        ], logs

        # 登录链：dict headers 的 401 直接抛出，只记一行响应体、不重试
        calls.clear(); logs.clear()
        try:
            skland._http('POST', 'https://x/auth', {}, body={'t': 1}, note=logs.append)
        except urllib.error.HTTPError:
            pass
        else:
            raise AssertionError('登录链 401 应直接抛出')
        assert len(calls) == 1, len(calls)
        assert logs == ['    [HTTP 401] ' + body.decode()], logs

        # 空响应体：不加 [HTTP] 行，重试行也不带尾巴
        def no_body(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 401, 'Unauthorized', {},
                                         io.BytesIO(b''))
        urllib.request.urlopen = no_body
        logs.clear()
        try:
            skland._http('GET', 'https://x/api', lambda: {}, retries=2, note=logs.append)
        except urllib.error.HTTPError:
            pass
        assert logs == ['    [签名重试 1/1] HTTP 401'], logs
    finally:
        urllib.request.urlopen = orig_urlopen
        skland.time = orig_time


def check_applog_capture(_tmp):
    """B27：失败现场落 debug/app.log（core 侧写入端 applog）

    - applog.log 写 settings.LOG_PATH（隔离根下，不碰真实用户数据）
    - skland HTTP 401：界面任务日志维持 200 截断口径不变，app.log 记
      完整响应体，且只记 host+path（query 带 uid，不落盘）
    - 后台任务失败：finish 时摘要 + traceback 落 app.log
    """
    import io
    import types
    import urllib.error
    from core import applog, settings, skland, tasks

    def read_log():
        try:
            with open(settings.LOG_PATH, encoding='utf-8') as f:
                return f.read()
        except FileNotFoundError:
            return ''

    applog.log('B27 自检标记 xyz123')
    assert 'B27 自检标记 xyz123' in read_log(), 'applog 没写进 settings.LOG_PATH'

    # skland 401：任务日志 200 截断、app.log 全量
    long_tail = 'T' * 300
    body = '{"code":10001,"message":"invalid sign","detail":"' + long_tail + '"}'

    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 401, 'Unauthorized', {},
                                     io.BytesIO(body.encode('utf-8')))

    logs = []
    orig_urlopen, orig_time = urllib.request.urlopen, skland.time
    try:
        urllib.request.urlopen = fake_urlopen
        skland.time = types.SimpleNamespace(sleep=lambda s: None)
        try:
            skland._http('GET', 'https://x/api/v1/game/player/info?uid=1',
                         lambda: {}, note=logs.append)
        except urllib.error.HTTPError:
            pass
    finally:
        urllib.request.urlopen = orig_urlopen
        skland.time = orig_time

    assert logs and logs[-1].endswith(body[:200]), logs[-1]
    assert 'T' * 220 not in ''.join(logs), '任务日志不该带完整响应体'
    filed = read_log()
    assert '[森空岛] HTTP 401 GET x/api/v1/game/player/info' in filed, 'app.log 缺 401 行'
    assert body in filed, 'app.log 应记完整响应体（不截 200）'
    assert 'uid=1' not in filed, 'app.log 不该带 query（账号参数不落盘）'

    # 后台任务失败：摘要 + traceback 落 app.log
    def boom():
        raise RuntimeError('炸给 B27 看')

    tid = tasks.create('B27 失败任务', boom)
    for _ in range(50):
        st = tasks.get(tid)
        if st and st['status'] != 'running':
            break
        time.sleep(0.1)
    assert st and st['status'] == 'error', st
    filed = read_log()
    assert '[任务失败] B27 失败任务：RuntimeError: 炸给 B27 看' in filed, '缺任务失败摘要'
    assert 'boom' in filed, '缺 traceback 现场'


# ---------------------------------------------------------------- B34 活动关导航
def check_stagenav(tmp):
    """B34：活动关导航（区域行号推算 / 页面判别 / 商店保护）

    这块全靠固定坐标 + 截图判断，最容易被"顺手改一下"改坏，所以把两条稳定
    契约钉住：代号→区域行号、当前页面的分类。
    """
    from core import stagenav

    # 1) 代号 → 区域行号（0=残阳终尽 1=长冬初青 2=世纪之春）
    cases = {
        'TL-S-1': 2,        # 当期新关，本地资源库还没收录 → 走后缀规则
        'TL-S-3': 2,
        'TL-EX-1': 1,       # EX 挑战关在第二个区域
        'TL-5': 0,          # 本地查得到 zoneId → 走精确路径
        '1-7': None,        # 主线关不归这段导航管
        '15-3': None,
        'S4-1': None,       # 「1 个字母 + 章节号」的主线特殊关
        'R8-2': None,
        'act55side_s01': None,   # 作业内部 id，调用方本来就该传代号
    }
    for code, want in cases.items():
        got = stagenav.zone_rows_of(code)
        assert got == want, (code, got, want)

    # 2) 导航点齐全（少一个就是 KeyError 直接炸导航）
    p = stagenav.points()
    for k in ('tabTerminal', 'activityCard', 'themeZone', 'zoneRows',
              'backCorner'):
        assert k in p, '缺导航点：%s' % k
    assert len(p['zoneRows']) == 3, p['zoneRows']

    # 3) 页面判别：造四张图钉阈值（底部白占比 / 中部纯白 + 亮度）
    import io

    from PIL import Image, ImageDraw

    class Shot:
        def __init__(self, data):
            self._d = data

        def shot(self):
            return self._d

    def png(tab_white, mid_pure=0.0, mid_fill=(60, 60, 60)):
        im = Image.new('RGB', (1280, 720), (60, 60, 60))
        d = ImageDraw.Draw(im)
        x1, y1 = int(0.01 * 1280), int(0.86 * 720)
        x2, y2 = int(0.35 * 1280), int(0.94 * 720)
        if tab_white > 0:
            d.rectangle([x1, y1, x1 + int((x2 - x1) * tab_white), y2],
                        fill=(255, 255, 255))
        mx1, my1 = int(0.30 * 1280), int(0.35 * 720)
        mw, mh = int(0.40 * 1280), int(0.20 * 720)
        d.rectangle([mx1, my1, mx1 + mw, my1 + mh], fill=mid_fill)
        if mid_pure > 0:
            d.rectangle([mx1, my1, mx1 + int(mw * mid_pure), my1 + mh],
                        fill=(255, 255, 255))
        buf = io.BytesIO()
        im.save(buf, 'PNG')
        return Shot(buf.getvalue())

    assert stagenav.probe(png(0.0)) == 'map', '底部全暗应判成活动地图'
    assert stagenav.probe(png(0.30)) == 'home', '底部半白应判成主界面'
    assert stagenav.probe(png(0.85, 0.0, (225, 225, 225))) == 'theme', \
        '底部大半白 + 中部亮应判成活动主题页'
    assert stagenav.probe(png(0.50, 0.40)) == 'store', \
        '中部成片纯白（商品卡片）应判成活动商店'

    # 4) 主线关：交给 mainnav（2026-11-24 之前是直接返回 False「不导航」，
    #    现在真导航了）。**绝不能掉进活动分支去点活动入口**——那才是乱点。
    from core import mainnav
    called = []
    old_run = mainnav.run
    mainnav.run = lambda t, code, log=None: (called.append(code), (True, 'stub'))[1]

    class NullTouch:
        def __init__(self):
            self.hits = []

        def tap(self, x, y):
            self.hits.append((x, y))
            return True

        def shot(self):
            return b''

    try:
        nt = NullTouch()
        ok, why = stagenav.goto_stage_list(nt, '1-7')
        assert ok is True and called == ['1-7'], (ok, why, called)
        assert nt.hits == [], '主线关不该产生任何点击：%s' % (nt.hits,)
    finally:
        mainnav.run = old_run


# ---------------------------------------------------------------- B35 老故事集导航
def check_story_nav(tmp):
    """B35：老故事集导航（曲谱入口 / 卡片模板匹配）

    MN 这类老活动 MAA 资源里没有导航配置，``Fight`` 直接拒收（实测
    ``AsstAppendTask`` 返回 0），只能自己从「曲谱 → 乐章收录」的网格里按图
    找活动卡片。这里钉住三件事：模板找得到、匹配定位准、曲谱页判据。
    """
    import io as _io

    from PIL import Image, ImageDraw

    from core import stagenav

    # 1) 模板查找：MN 有卡片模板，当期活动（TL）不该有
    assert stagenav.tpl_path_of('MN-7'), 'MN-7 应该能找到卡片模板'
    assert stagenav.tpl_path_of('MN-EX-1'), 'MN-EX-1 也该命中同一个模板'
    assert stagenav.tpl_path_of('TL-9') == '', 'TL-9 不该有卡片模板'
    assert stagenav.tpl_path_of('1-7') == '', '主线关不该有卡片模板'

    tpl_path = stagenav.tpl_path_of('MN-7')
    tpl = Image.open(tpl_path).convert('L')

    class Shot:
        def __init__(self, data):
            self._d = data

        def shot(self):
            return self._d

    # 2) 模板匹配：贴到黑底大图的固定位置，得能找回那个位置
    canvas = Image.new('L', (1920, 1080), 8)
    px, py = 520, 380
    canvas.paste(tpl, (px, py))
    buf = _io.BytesIO()
    canvas.save(buf, 'PNG')
    x, y, s = stagenav.find_card(Shot(buf.getvalue()), tpl_path)
    want = (px + tpl.width // 2, py + tpl.height // 2)
    assert x and abs(x - want[0]) <= 12 and abs(y - want[1]) <= 12, \
        ('模板定位偏了', (x, y), want, s)
    assert s <= stagenav._CARD_MAX_SCORE, ('分数应该很低才对', s)

    # 3) 曲谱页判据：暗底 True / 亮底 False（实测 曲谱 42 / 网格 53 / 主界面 99~130）
    def gray(v):
        im = Image.new('L', (1280, 720), v)
        b = _io.BytesIO()
        im.save(b, 'PNG')
        return Shot(b.getvalue())

    assert stagenav.in_story_page(gray(45)) is True, '暗底应判成曲谱页'
    assert stagenav.in_story_page(gray(128)) is False, '亮底不该判成曲谱页'

    # 只靠「左上角够暗」会把主界面判成曲谱页：皮肤立绘压在左边，实测灰度
    # 98.5，正好卡在旧阈值 100 下面。后果是登录后一步都没走就开始翻三十几屏，
    # 最后报「翻了几十屏都没找到」——2026-11-17 用户报的跳转失败就是这个。
    # 这里造一张「左上暗 + 左下角那块礼包白卡」的主界面：必须判 False。
    im = Image.new('RGB', (1280, 720), (45, 45, 45))
    dr = ImageDraw.Draw(im)
    dr.rectangle([int(0.02 * 1280), int(0.86 * 720),
                  int(0.35 * 1280), int(0.98 * 720)],
                 fill=(255, 255, 255))
    b = _io.BytesIO()
    im.save(b, 'PNG')
    assert stagenav.in_story_page(Shot(b.getvalue())) is False, \
        '左下角有白色功能卡的是主界面，不能判成曲谱页'

    # 3.5) 「乐章收录」网格判据 + 进网格必点「默认进度」。
    #      这一页会记住上次选的标签：停在「完成进度」时每张卡左上角都盖着
    #      进度徽章（38/39 那种蓝色菱形），卡片图被改掉一块，模板匹配从 5 分
    #      涨到 20 分以上——整轮扫描白跑（2026-11-18 用户报 RI 导航失败，
    #      现场截图正停在「完成进度」）。判据就是顶部三个标签必有一个蓝字。
    def rgb_box(blue):
        im = Image.new('RGB', (1920, 1080), (18, 18, 22))
        dr = ImageDraw.Draw(im)
        if blue:
            dr.rectangle([int(0.57 * 1920), int(0.04 * 1080),
                          int(0.62 * 1920), int(0.085 * 1080)],
                         fill=(60, 170, 255))
        b = _io.BytesIO()
        im.save(b, 'PNG')
        return Shot(b.getvalue())

    assert stagenav.in_score_grid(rgb_box(True)) is True, \
        '有蓝色标签的应该是乐章收录网格'
    assert stagenav.in_score_grid(rgb_box(False)) is False, \
        '没有蓝色标签的（曲谱时间轴）不该判成网格'

    p = stagenav.points()
    assert 'tabProgress' in p and len(p['tabProgress']) == 2, \
        ('要有一个「默认进度」标签的点击点', p.get('tabProgress'))
    # 2026-11-24：「主界面→曲谱→乐章收录→默认进度」抽成了 to_score_grid，
    # 活动卡和主线导航共用，所以这条断言要打在它身上。
    src = inspect.getsource(stagenav.to_score_grid)
    assert "p['tabProgress']" in src, '进网格后必须点一下「默认进度」'
    assert 'in_score_grid' in src, '点完「乐章收录」要确认真的进了网格'

    # 3.6) 扫描要「等画面停稳再截图」：滑动惯性能吃好几秒，中途截到的帧整屏
    #      带拖影（卡片被拉成两半），匹配分数虚高 → 明明在屏幕上却报没找到。
    assert hasattr(stagenav, '_settled_shot'), '截图前要先等画面停稳'
    assert '_settled_shot' in inspect.getsource(stagenav.goto_story_activity), \
        '扫描循环必须用 _settled_shot 取帧'

    # 3.7) 回顶要甩够（旧写法从列表底部到不了顶，扫描会从中间开始漏上半张表），
    #      卡片位置缓存读不到时要安静返回 0（不能因为少个 json 就导航不了）。
    assert hasattr(stagenav, '_scroll_top'), '要有「甩到顶」的辅助函数'
    assert '_scroll_top' in inspect.getsource(stagenav.goto_story_activity), \
        '整页扫之前必须先回顶'
    assert stagenav._load_card_offset('ZZZ') == 0, '缓存读不到要返回 0'

    # 4) 九张老活动的卡片模板都在（少一张就意味着那个活动导航不了）
    for code, name in (('MN-1', 'MN'), ('WD-1', 'WD'), ('DM-1', 'DM'),
                       ('MB-1', 'MB'), ('BI-1', 'BI'), ('TW-1', 'TW'),
                       ('RI-1', 'RI'), ('SV-1', 'SV'), ('WR-1', 'WR')):
        assert stagenav.tpl_path_of(code), '缺卡片模板：%s' % name

    # 5) EX / S / MO 关识别与「分区图标」坐标
    #    活动地图右下角不是「一个 EX 开关」，是 2~4 个分区图标（基础 / EX /
    #    S / MO），点哪个切哪个；EX 也不总在最右边（DM/BB/MT/PV 在中间）。
    assert stagenav.is_extra('MN-EX-1') is True
    assert stagenav.is_extra('MN-EX-8') is True
    assert stagenav.is_extra('MN-7') is False
    assert stagenav.is_extra('TL-S-1') is False
    assert stagenav.ex_point('MN-EX-1') == (1199, 620), stagenav.ex_point('MN-EX-1')
    assert stagenav.ex_point('WD-EX-3') == (1199, 620)

    # 分区类型：EX / S / MO / ST / 基础
    assert stagenav.zone_kind('DM-EX-1') == 'ex', stagenav.zone_kind('DM-EX-1')
    assert stagenav.zone_kind('OF-EX1') == 'ex', '火蓝之心是 EX1 写法'
    assert stagenav.zone_kind('BB-S-1') == 's', stagenav.zone_kind('BB-S-1')
    assert stagenav.zone_kind('MT-S-2') == 's'
    assert stagenav.zone_kind('DM-MO-1') == 'mo', stagenav.zone_kind('DM-MO-1')
    assert stagenav.zone_kind('MN-ST-1') == 'st', stagenav.zone_kind('MN-ST-1')
    assert stagenav.zone_kind('DM-1') == 'base'

    # 分区序号 = 资源库 zoneId 排序（基础 0 / EX 1 / S、MO 2），和界面上
    # 那排图标的左右顺序一致——这是「不用 OCR 也能选对格子」的根据。
    for code, want in (('DM-1', 0), ('DM-EX-1', 1), ('DM-MO-1', 2),
                       ('BB-S-1', 2), ('PV-EX-3', 1), ('GA-EX-1', 1),
                       ('BB-ST-1', 0), ('MT-S-1', 2)):
        got = stagenav.zone_rows_of(code)
        assert got == want, '分区序号错了：%s → %s（应为 %d）' % (code, got, want)

    # 已经标定过的活动：图标数与分区数一致，坐标都在 1280×720 内
    for code, n in (('DM-EX-1', 3), ('BB-S-1', 3), ('MT-S-1', 3), ('PV-EX-1', 3),
                    ('WD-EX-1', 2), ('GA-EX-1', 2), ('HE-EX-1', 2),
                    ('BI-EX-1', 2), ('RS-EX-1', 2), ('GO-EX-1', 2),
                    ('MN-EX-1', 2),
                    # 2026-11-18 第二批（用户逐活动截图标的 EX / S 入口）
                    ('NL-EX-1', 3), ('NL-S-1', 3),
                    ('HS-EX-1', 3), ('HS-S-1', 3), ('HS-MO-1', 3),
                    ('OR-EX-1', 3), ('OR-S-1', 3), ('OR-MO-1', 3),
                    ('CW-EX-1', 2), ('DV-EX-1', 2), ('MB-EX-1', 2),
                    # 2026-11-18 第三批（老故事集剩下这批，用户逐活动截图标的）
                    ('SV-EX-1', 2), ('BP-EX-1', 2), ('EP-EX-1', 2),
                    ('TW-EX-1', 3), ('TW-MO-1', 3), ('LE-EX-1', 2),
                    ('ZT-EX-1', 3), ('ZT-S-1', 3), ('FC-EX-1', 2),
                    ('EA-EX-1', 2), ('OF-EX1', 3), ('OF-F1', 3),
                    ('RI-EX-1', 2), ('DH-EX-1', 3), ('DH-S-1', 3),
                    ('IC-EX-1', 3), ('IC-S-1', 3), ('SL-EX-1', 3),
                    ('SL-MO-1', 3), ('AS-EX-1', 3), ('AS-S-1', 3),
                    ('AT-EX-1', 3), ('AT-S-1', 3), ('CB-EX1', 2),
                    ('CV-EX-1', 2), ('AD-EX-1', 2)):
        pts = stagenav.zone_icons_of(code)
        assert len(pts) == n, '%s 应该标定了 %d 个分区图标，实际 %d' % (code, n, len(pts))
        for x, y in pts:
            assert 0 < x < 1280 and 0 < y < 720, ('分区图标坐标越界', code, x, y)
        # 同一个活动的图标必须左→右有序、且互不重叠（MT 的「谒见神祇」离
        # 「瞻望圣堂」只有 87px，所以门槛按图标宽度的下限定 70）
        for a, b in zip(pts, pts[1:]):
            assert b[0] - a[0] >= 70, ('分区图标间距过小', code, a, b)

    # 分区栏式活动：序号要落在资源库算出来的那一格上（错了就点到隔壁分区）
    for code, want in (('NL-EX-1', 1), ('NL-S-1', 2), ('HS-EX-1', 1),
                       ('HS-MO-1', 2), ('OR-EX-1', 1), ('OR-MO-1', 2),
                       ('CW-EX-1', 1), ('DV-EX-1', 1), ('MB-EX-1', 1),
                       # 第三批
                       ('SV-EX-1', 1), ('BP-EX-1', 1), ('EP-EX-1', 1),
                       ('TW-EX-1', 1), ('TW-MO-1', 2), ('LE-EX-1', 1),
                       ('ZT-EX-1', 1), ('ZT-S-1', 2), ('FC-EX-1', 1),
                       ('EA-EX-1', 1), ('OF-EX1', 2), ('OF-F1', 1),
                       ('RI-EX-1', 1), ('DH-EX-1', 1), ('DH-S-1', 2),
                       ('IC-EX-1', 1), ('IC-S-1', 2), ('SL-EX-1', 1),
                       ('SL-MO-1', 2), ('AS-EX-1', 1), ('AS-S-1', 2),
                       ('AT-EX-1', 1), ('AT-S-1', 2), ('AT-MO-1', 2),
                       ('CB-EX1', 1), ('CV-EX-1', 1), ('AD-EX-1', 1)):
        assert stagenav.zone_rows_of(code) == want, \
            ('分区序号错了：%s → %s' % (code, stagenav.zone_rows_of(code)))

    # OF 是「地区切换」面板：①基础 / ②OF-F / EX，三格都是按钮
    assert stagenav.zone_kind('OF-F1') == 'f', stagenav.zone_kind('OF-F1')
    assert stagenav.zone_kind('OF-EX1') == 'ex'
    # SV 复刻过，资源库里两套基础区都收着，EX 排出来会是第 3 格；界面上只有
    # 两格，靠 zoneRowByCode 硬指。IC-P-1/P-2 同理（自成一区，界面挂在基础区）。
    assert stagenav.zone_rows_of('SV-EX-1') == 1, stagenav.zone_rows_of('SV-EX-1')
    assert stagenav.zone_rows_of('SV-1') == 0
    assert stagenav.zone_rows_of('IC-P-1') == 0, stagenav.zone_rows_of('IC-P-1')
    # 前缀要按整段匹配：'TW-S' 不能把 TW-ST-1 也算进去，'IC-P' 不能认 IC-PX
    assert stagenav._row_override('TW-S-1') is None
    assert stagenav._row_override('IC-P-1') == 0
    assert stagenav._row_override('IC-PX-1') is None

    # 只有「基础区 + 一个 EX 按钮」的活动：不进 zoneIcons，按活动覆盖单点。
    # 这类界面上右边那块是活动名/副标题，不是格子，硬按分区栏下标点会点空。
    for code, pt in (('WR-EX-1', (1073, 605)), ('WB-EX-1', (1005, 628)),
                     ('IW-EX-1', (1175, 620)), ('GT-EX-1', (1171, 605))):
        assert stagenav.zone_icons_of(code) == [], \
            ('%s 不是分区栏，不该进 zoneIcons' % code)
        assert stagenav.ex_point(code) == pt, (code, stagenav.ex_point(code))
        assert stagenav.zone_rows_of(code) == 1, code

    # GT-HX 与 GT-EX 同属 act13d2_zone2（界面上共用一个 EX 图标）：代号归一成 ex
    assert stagenav.zone_kind('GT-HX-1') == 'ex', stagenav.zone_kind('GT-HX-1')
    assert stagenav.zone_rows_of('GT-HX-1') == 1
    assert stagenav.is_extra('GT-HX-1') is True

    # CW 的第 3 格（S 分区）故意不标：那套 UI 不是常规战斗列表，MAA 跑不了，
    # 标了会把它点开。留给 goto_subzone 报「只标了 2 个」。
    assert len(stagenav.zone_icons_of('CW-S-1')) == 2

    # 切入必须走独立函数，而且要在「进入活动」之后
    src = inspect.getsource(stagenav.goto_story_activity)
    assert 'goto_subzone(touch, stage_code' in src, '进地图后要调 goto_subzone 切分区'
    assert hasattr(stagenav, 'goto_subzone') and callable(stagenav.goto_subzone)
    sub = inspect.getsource(stagenav.goto_subzone)
    assert '先归位' in sub or '归位到第 1 个分区' in sub, '要先点第 1 格归位再切目标格'
    assert '_snap_icon' in sub, '点之前要用图像识别校正图标位置'
    # 图像识别本身：真图上要能认出图标列（用 2026-11-18 用户截图标定的坐标自检）
    assert hasattr(stagenav, '_icon_peaks') and hasattr(stagenav, '_snap_icon')

    # 6) 扫描覆盖与步长：整张表（主线 + 各 Story Line 分组 + 未归组新活动）
    #    实测 15 屏、约 12000 像素高（1080 口径）。覆盖要留几倍余量，但
    #    **步长不能贪大**：560 那版会漏屏（玛莉娅·临光正好落在两张截图之间）；
    #    360 仍会截断卡片（截断卡匹配分从 4 涨到 19，掉出阈值），
    #    240（1080 口径 360px）保证每行至少有一屏基本完整（2026-11-17）。
    assert stagenav._MAX_SCREENS * stagenav._SWIPE_STEP >= 10000, \
        ('扫描覆盖要够整个曲谱网格', stagenav._MAX_SCREENS, stagenav._SWIPE_STEP)
    assert 200 <= stagenav._SWIPE_STEP <= 460, \
        ('步长太大漏屏、太小翻不完', stagenav._SWIPE_STEP)
    # 加载竞态必须有兜底：卡片图是网络异步加载的，滚到那屏时可能还是黑色占位
    # （2026-11-17 实测 DH/GA/GO/HE/MT 稳定 999）。2026-11-18 把「预滚一遍」
    # 换成了逐屏「整屏无候选就补拍一帧」，代码里必须还留着这道补拍。
    assert 'wait=0.9' in inspect.getsource(stagenav.goto_story_activity), \
        ('整屏没有候选时要补拍一帧，兜住缩略图加载竞态',)

    # 7) adb 通道自检：地址写错时要能自己换一个，连不上要明确说「连不上」，
    #    而不是让上层一路点空、最后误报「翻了几十屏没找到卡片」。
    assert hasattr(stagenav.Touch, 'ready'), 'Touch 要有 ready() 自检'

    # 8) 活动总表（EVENTS）与分发：乐章收录网格里全部有关卡的活动都在表里。
    #    2026-11-17 打包版踩过：PYZ 里模板目录解析不到 → tpl_path_of 返回空 →
    #    MN-7 被当成当期活动去点区域列表。所以分发必须「模板 or 总表」双闸。
    #    代号全部经真机落图核对（2026-11-17，46 个），易错代号在此钉死。
    assert len(stagenav.EVENTS) >= 45, ('活动总表不该缩水', len(stagenav.EVENTS))
    assert stagenav.event_of('SV-EX-1') == ('SV', '覆潮之下')
    assert stagenav.event_of('DM-2') == ('DM', '生于黑夜')
    assert stagenav.event_of('15-3') == ('', ''), '主线关不该进活动表'
    assert stagenav.event_of('H15-1') == ('', ''), '突袭关不该进活动表'
    assert stagenav._navtpl_dirs(), '模板目录一个都没找到'
    # 真机落图核出的易错代号（2026-11-17）：别再回退成按英文缩写猜的旧表
    assert stagenav.event_of('BP-1') == ('BP', '生路'), '生路=BP（RS 是银心湖列车）'
    assert stagenav.event_of('RS-1') == ('RS', '银心湖列车')
    assert stagenav.event_of('WR-1') == ('WR', '画中人')
    assert stagenav.event_of('WB-2') == ('WB', '登临意')
    assert stagenav.event_of('CV-1') == ('CV', '不义之财')
    assert stagenav.event_of('ZT-3') == ('ZT', '崔林特尔梅之金')
    assert stagenav.event_of('EP-1') == ('EP', '出苍白海')
    assert stagenav.event_of('MT-1') == ('MT', '众生行记')
    assert stagenav.event_of('EA-1') == ('EA', '挽歌燃烧殆尽')
    assert stagenav.event_of('ME-1') == ('ME', '雅赛努斯复仇记')
    assert stagenav.event_of('AW-1') == ('AW', '日暮寻路')
    assert stagenav.event_of('TG-1') == ('TG', '去咧嘴谷')
    assert stagenav.event_of('KR-1')[1] == '熔炉"还魂"记'
    assert stagenav.event_of('OS-1') == ('OS', '雪山降临1101')
    assert stagenav.event_of('UR-1') == ('UR', '未许之地')
    assert stagenav.event_of('AT-1') == ('AT', '墟')
    # 46 张模板都随包带上
    tpldir = stagenav._navtpl_dirs()[0]
    missing = [c for c in stagenav.EVENTS
               if not any(os.path.isfile(os.path.join(d, c + '.png'))
                          for d in stagenav._navtpl_dirs())]
    assert not missing, ('这些活动缺模板图', missing)
    assert len([f for f in os.listdir(tpldir) if f.endswith('.png')]) >= 40


# ---------------------------------------------------------------- B36 打关预检
def check_stage_precheck(tmp):
    """B36：开打前预检（前置关 / 练度 / 连锁 / 卡在哪一关）

    2026-11-18 用户实测：练度不够还硬挂 BB-S-1~4，MAA 跑 8 分钟 0/1，
    第一关就打不过，后面三关根本没解锁。预检必须做到：
      1) 按游戏流程排，目标关的前置关自动补进计划；
      2) 练度不够 / 缺干员的关不排队；
      3) 前面的关打不了，后面的关标「前置未通」（不是「能打」）；
      4) 一关都打不了时，skill_fight 直接报错，不碰设备；
      5) 真开打了要知道卡在哪一关（作业文件名 → 代号）。
    """
    sys.path.insert(0, os.path.join(REPO, 'backend'))
    from core import stageplan, skills, maaplan

    # 1) 顺序与分区：代号后缀决定类型，同活动同类型按序号排
    assert stageplan.kind_of('BB-S-3') == 's'
    assert stageplan.kind_of('MN-EX-1') == 'ex'
    assert stageplan.kind_of('OF-EX1') == 'ex', '火蓝之心没有横杠也要认'
    assert stageplan.kind_of('BB-MO-1') == 'mo'
    assert stageplan.kind_of('BB-1') == 'base'
    assert stageplan.chain('BB-S-3') == ['BB-S-1', 'BB-S-2', 'BB-S-3']
    assert stageplan.chain('BB-EX-3') == ['BB-EX-1', 'BB-EX-2', 'BB-EX-3']
    # 主线不展开（一章十几关，用户没这个预期）
    assert stageplan.chain('1-7') == ['1-7']

    # 2) 要打 S3 时 S1、S2 自动补进计划，并标成「前置」而不是用户点名
    plan = stageplan.expand(['BB-S-3'])
    assert [(p['code'], p['prereq']) for p in plan] == [
        ('BB-S-1', True), ('BB-S-2', True), ('BB-S-3', False)], plan
    # 跨分区按游戏顺序：EX 在 S 前面
    codes = [p['code'] for p in stageplan.expand(['BB-S-1', 'BB-EX-2'])]
    assert codes == ['BB-EX-1', 'BB-EX-2', 'BB-S-1'], codes
    # 基础关默认**不**补前置（刷 BB-7 的材料不该顺手排 BB-1~BB-6），
    # 但计划里必须出现「没补前置」的提示；显式 fill_base=True 才补。
    assert [p['code'] for p in stageplan.expand(['BB-7'])] == ['BB-7']
    assert len(stageplan.expand(['BB-7'], fill_base=True)) == 7
    assert any('没补前置' in n for n in stageplan.review(['BB-7'], mode='fight')['notes'])

    # 3) 练度判定 + 前置连锁（不联网，直接喂 lookup 结果）
    orig = stageplan._lookup
    try:
        stageplan._lookup = lambda code, snap, **kw: {
            'state': 'train' if code == 'BB-S-2' else 'ready',
            'reason': '练度不足' if code == 'BB-S-2' else '',
            'notes': ['缺 精二 60'] if code == 'BB-S-2' else [],
            'op': {'copilotId': 1, 'stageCode': code, 'variant': 'normal'},
            'rating': 9, 'title': 'x'}
        rep = stageplan.review(['BB-S-4'], '', use_cache=False)
        states = [(i['code'], i['state']) for i in rep['plan']]
        assert states == [('BB-S-1', 'ready'), ('BB-S-2', 'train'),
                          ('BB-S-3', 'locked'), ('BB-S-4', 'locked')], states
        assert rep['playable'] == ['BB-S-1'], rep['playable']
        assert [b['code'] for b in rep['blocked']] == ['BB-S-2', 'BB-S-3', 'BB-S-4']
        assert 'BB-S-2' in rep['blocked'][0]['reason'] or \
            rep['blocked'][0]['reason'] == '练度不足'
    finally:
        stageplan._lookup = orig

    # 4) 一关都打不了：直接报错，绝不能把空队列交给 MAA
    orig_rev = stageplan.review
    orig_acc = skills._account_file
    try:
        stageplan.review = lambda stages, *a, **k: {
            'plan': [], 'playable': [], 'blocked': [{'code': 'BB-S-1',
                                                     'reason': '练度不足',
                                                     'notes': []}],
            'ops': {}, 'notes': ['练度不够'], 'summary': '能打 0 关'}
        skills._account_file = lambda n: 'x.json'
        try:
            skills.skill_fight({'stages': ['BB-S-1']}, lambda *_: None)
        except ValueError as e:
            assert '一关都打不了' in str(e), e
        else:
            raise AssertionError('一关都打不了还继续排队了')

        # 4.1) 纯刷关（fight）默认不补前置：刷 S-3 的材料不该顺手打 S-1、S-2
        cap = {}

        def fake_review(stages, *a, **k):
            cap.update(k)
            return {'plan': [], 'playable': [], 'blocked': [],
                    'ops': {}, 'notes': [], 'summary': 'x'}
        stageplan.review = fake_review
        try:
            skills.skill_fight({'stages': ['BB-S-3'], 'mode': 'fight',
                                'account': 'x.json'}, lambda *_: None)
        except ValueError:
            pass
        assert cap.get('with_prereq') is False, cap
        cap.clear()
        try:
            skills.skill_fight({'stages': ['BB-S-3'], 'mode': 'copy',
                                'account': 'x.json'}, lambda *_: None)
        except ValueError:
            pass
        # 2026-11-19 用户口径：默认「点名的关就是全部」，copy 模式也不再
        # 自动补前置（他要打 S-3、S-4，结果 S-1、S-2 也被打了一遍）
        assert cap.get('with_prereq') is False, cap
        cap.clear()
        try:
            skills.skill_fight({'stages': ['BB-S-3'], 'mode': 'copy',
                                'autoPrereq': True,
                                'account': 'x.json'}, lambda *_: None)
        except ValueError:
            pass
        assert cap.get('with_prereq') is True, cap
    finally:
        stageplan.review = orig_rev
        skills._account_file = orig_acc

    # 4.2) 没账号快照时不能把「缺干员」当结论：那会把所有关都拦住
    from core import copilot as cp
    orig_search = cp.search
    try:
        cp.search = lambda *a, **k: {
            'mode': 'stage',
            'stages': [{'stage': {'code': 'BB-S-1', 'variant': 'normal'},
                        'ops': [{'copilotId': 1, 'mode': 'blocked',
                                 'missing': ['甲', '乙', '丙'], 'training': [],
                                 'total': 11, 'rating': 9, 'title': 'x'}],
                        'best': {'copilotId': 1, 'mode': 'blocked',
                                 'missing': ['甲', '乙', '丙'], 'training': [],
                                 'total': 11, 'rating': 9, 'title': 'x'}}]}
        rep = stageplan.review(['BB-S-1'], '', use_cache=False)
        assert rep['playable'] == ['BB-S-1'], rep
        assert not rep['blocked'], rep['blocked']
        assert rep['plan'][0]['state'] == 'unknown'
    finally:
        cp.search = orig_search

    # 4.3) 同样能打时优先突袭行：通用位（difficulty=3）作业以前永远落
    #      variant=normal，写进 MAA 一律 IsRaid=false，挂 IW-EX 打的全是
    #      普通难度（2026-11-18 用户实测「只推荐普通难度，说突袭打不了」，
    #      其实作业就叫「IW-EX-1突袭五人」）。可打性仍优先于变体：突袭行
    #      全打不了、普通行能打时，照旧选普通。
    try:
        good = {'copilotId': 9, 'mode': 'ready', 'missing': [], 'training': [],
                'total': 11, 'rating': 9, 'title': 'x', 'difficulty': 3}
        cp.search = lambda *a, **k: {'mode': 'stage', 'stages': [
            {'stage': {'code': 'IW-EX-1', 'variant': 'normal'},
             'ops': [dict(good)], 'best': dict(good)},
            {'stage': {'code': 'IW-EX-1', 'variant': 'raid'},
             'ops': [dict(good)], 'best': dict(good)}]}
        v = stageplan._lookup('IW-EX-1', {'chars': []}, use_cache=False)
        assert (v.get('op') or {}).get('variant') == 'raid', v
        bad = dict(good, copilotId=2, mode='blocked', missing=['甲', '乙'])
        cp.search = lambda *a, **k: {'mode': 'stage', 'stages': [
            {'stage': {'code': 'IW-EX-1', 'variant': 'normal'},
             'ops': [dict(good)], 'best': dict(good)},
            {'stage': {'code': 'IW-EX-1', 'variant': 'raid'},
             'ops': [dict(bad)], 'best': dict(bad)}]}
        v = stageplan._lookup('IW-EX-1', {'chars': []}, use_cache=False)
        assert (v.get('op') or {}).get('variant') == 'normal', v
    finally:
        cp.search = orig_search

    # 5) 卡在哪一关：作业文件名 → 代号（MAA 只给文件路径）
    assert maaplan._stage_of_file({'file_name': r'C:\x\BB-S-3_10531.json'}) == 'BB-S-3'
    assert maaplan._stage_of_file(
        {'file_name': 'BB-S-3_10531.json'},
        {'by_file': {'BB-S-3_10531.json': 'BB-S-3'}}) == 'BB-S-3'
    assert 'failed_stage' in inspect.getsource(maaplan.run_core), \
        'run_core 要回报卡在哪一关'

    # 6) 失败原因要翻译成人话（认不出来就原样返回，不许瞎猜）
    assert '解锁' in stageplan.explain_failure('关卡未解锁')
    assert '练度' in stageplan.explain_failure('未达到三星')
    assert stageplan.explain_failure('') == ''

    # 7) 助手侧：确认卡里必须先写清「哪几关打不了」，一关都打不了就别摆卡
    from core import agent
    orig_rev2 = stageplan.review
    try:
        stageplan.review = lambda *a, **k: {
            'plan': [{'code': 'BB-S-1', 'state': 'train', 'reason': '练度不足',
                      'notes': ['星熊 需 精二 60 级'], 'prereq': False,
                      'kind': 's', 'story': False}],
            'playable': [], 'blocked': [{'code': 'BB-S-1', 'reason': '练度不足',
                                         'notes': []}],
            'ops': {}, 'notes': [], 'summary': '能打 0 关'}
        out = agent._skill_via_guard('fight', {'stages': ['BB-S-1']}, None)
        assert out.get('error') and 'precheck' in out, out
        assert '练度不足' in out['precheck'], out['precheck']
    finally:
        stageplan.review = orig_rev2


# ---------------------------------------------------------------- B37 环境检测
def check_envcheck(_tmp):
    """B37：开跑前环境检测（配置来源 / 静默 / 替用户启动 / 闸门）

    2026-11-18 用户要求：每次跑任务前先看模拟器在不在，路径优先从 MAA 的
    配置里读；检测本身「不显示出来」，只有真没启动、真替他启动了才说话。
    所以这组断言的语气很明确——**正常路径必须一行日志都没有**。
    """
    sys.path.insert(0, os.path.join(REPO, 'backend'))
    from unittest import mock
    from core import envcheck, skills, tasks

    cfg = {'adb': 'adb', 'address': 'emulator-5554', 'kind': 'LDPlayer',
           'emu_dir': 'D:\\LDPlayer\\', 'index': 0, 'name': '雷电模拟器',
           'source': 'MAA 配置'}
    empty = {'adb': '', 'address': '', 'kind': '', 'emu_dir': '', 'index': 0,
             'name': '', 'source': ''}

    # 1) 读不到 MAA 配置（还没引导过）：放行，别把任务堵死
    with mock.patch.object(envcheck, 'read_config', lambda *a, **k: empty):
        logs = []
        ok, why = envcheck.ensure(log=logs.append)
        assert ok and not logs, ('没配置时应静默放行', logs)

    # 2) 已经连上：零日志（「不显示出来」就是这条）
    with mock.patch.multiple(
            envcheck, read_config=lambda *a, **k: cfg,
            adb_now=lambda cfg=None: (True, 'emulator-5554', 'adb 正常')):
        logs = []
        ok, why = envcheck.ensure(log=logs.append)
        assert ok and why == 'adb 正常', (ok, why)
        assert not logs, ('已连上时不该刷日志', logs)

    # 3) 用户关了自动启动：只提示，绝不发启动命令
    started = []
    with mock.patch.multiple(
            envcheck, read_config=lambda *a, **k: cfg,
            adb_now=lambda cfg=None: (False, '', '没有在线设备'),
            instance_up=lambda cfg: False,
            launch=lambda c: started.append(c) or (True, 'x')):
        with mock.patch.object(envcheck, 'settings',
                               mock.Mock(load=lambda: {'emulatorAutoStart': False})):
            ok, why = envcheck.ensure(log=lambda *_: None)
        assert not ok and '自动启动' in why, why
        assert not started, '关了自动启动还去点启动器'

    # 4) 没开就替用户启动；起了才放行，日志里要说清「帮你了」
    seq = []

    def fake_adb(cfg=None):
        seq.append(1)
        return (len(seq) > 1, 'emulator-5554', 'adb 正常（emulator-5554）')
    logs = []
    with mock.patch.multiple(
            envcheck, read_config=lambda *a, **k: cfg, adb_now=fake_adb,
            instance_up=lambda cfg: False,
            launch=lambda c: (True, 'ldconsole.exe launch --index 0')):
        with mock.patch.object(envcheck, 'settings',
                               mock.Mock(load=lambda: {'emulatorAutoStart': True})):
            ok, why = envcheck.ensure(log=logs.append, wait=3)
    assert ok, why
    assert any('帮你启动' in l for l in logs), logs
    assert any('adb 就绪' in l for l in logs), logs

    # 5) 启动器找不到 / 类型不认识：说清原因，别静默往下走
    with mock.patch.multiple(
            envcheck, read_config=lambda *a, **k: dict(cfg, emu_dir='D:\\nope\\'),
            adb_now=lambda cfg=None: (False, '', '没有在线设备'),
            instance_up=lambda cfg: False):
        with mock.patch.object(envcheck, 'settings',
                               mock.Mock(load=lambda: {'emulatorAutoStart': True})):
            ok, why = envcheck.ensure(log=lambda *_: None)
        assert not ok and '目录不存在' in why, why
    with mock.patch.multiple(
            envcheck, read_config=lambda *a, **k: dict(cfg, kind='Weird'),
            adb_now=lambda cfg=None: (False, '', '没有在线设备'),
            instance_up=lambda cfg: False):
        with mock.patch.object(envcheck, 'settings',
                               mock.Mock(load=lambda: {'emulatorAutoStart': True})):
            ok, why = envcheck.ensure(log=lambda *_: None)
        assert not ok and '不认识' in why, why

    # 6) 进程在、adb 连不上（模拟器还在开机 / adb 端口被占）：等一小会再给话术
    with mock.patch.multiple(
            envcheck, read_config=lambda *a, **k: cfg,
            adb_now=lambda cfg=None: (False, 'emulator-5554', '设备 offline'),
            instance_up=lambda cfg: True):
        ok, why = envcheck.ensure(log=lambda *_: None, wait=1)
        assert not ok and 'adb' in why and 'MAA' in why, why

    # 7) 闸门挂对了：除签到（森空岛网页）外都要先查环境
    assert set(skills._NEEDS_GAME) == set(skills.SKILLS) - {'signin'}, \
        skills._NEEDS_GAME
    # /api/skill/list 和助手工具表都按 (desc, fn) 二元组取值，形状不能变
    for name, entry in skills.SKILLS.items():
        assert len(entry) == 2 and callable(entry[1]), name

    # 8) 真挡一次：环境没过，任务直接 error，skill 本体一次都不该被调
    boom = []
    entry = skills.SKILLS['wakeup']
    skills.SKILLS['wakeup'] = (entry[0], lambda *a, **k: boom.append(1))
    try:
        with mock.patch.object(skills.envcheck, 'ensure',
                               lambda *a, **k: (False, '模拟器没起来')):
            tid = skills.run_skill('wakeup', {})
            t = None
            for _ in range(300):
                t = tasks.get(tid)
                if t and t['status'] != 'running':
                    break
                time.sleep(0.02)
    finally:
        skills.SKILLS['wakeup'] = entry
    assert not boom, '环境没过还是把 skill 本体跑了'
    assert t and t['status'] == 'error', (t or {}).get('status')
    assert '环境没准备好' in (t.get('error') or ''), t.get('error')


def check_settings_panel(tmp):
    """B38：设置页改版后的接口口径（账号 token / 账号级 MAA 绑定）

    2026-11-18 设置从「一列到底」改成左 tab 右内容，账号页开始展示 token、
    MAA 页开始按账号写切号名。这两处都直接改账号文件，口径错一点就是
    「把别的号的凭证写进来」或「把昵称当切号名写进去，MAA 在账号列表里
    死找 4 分钟」，所以单独一组建言。
    """
    sys.path.insert(0, os.path.join(REPO, 'backend'))
    from core import accounts, api

    _reset_config(tmp)
    cfg = os.path.join(tmp, 'config')
    path = os.path.join(cfg, 'smoke-acc.json')
    with open(path, 'w', encoding='utf-8') as f:
        json.dump({'account': {'uid': '9', 'nickName': '冒烟', 'channelName': '官服',
                               'game': 'arknights'}}, f, ensure_ascii=False)

    # 1) 没存过 token：要判「没有」，不能跟「坏了」混成一句
    st = accounts.token_state('smoke-acc.json')
    assert st['has'] is False and st['broken'] is False and st['token'] == '', st
    d = api.api_account_token({}, {'file': 'smoke-acc.json'})
    assert d['has'] is False and d['mask'] == '' and d['token'] == '', d

    # 2) 写 token：密文落盘、能读回、掩码只露尾 4 位
    accounts.set_token('smoke-acc.json', 'SMOKE_TOKEN_ABCD')
    st = accounts.token_state('smoke-acc.json')
    assert st['has'] and not st['broken'] and st['token'] == 'SMOKE_TOKEN_ABCD', st
    raw = open(path, encoding='utf-8').read()
    assert 'SMOKE_TOKEN_ABCD' not in raw, 'token 明文落盘'
    d = api.api_account_token({}, {'file': 'smoke-acc.json'})
    assert d['mask'].endswith('ABCD') and 'SMOKE_TOKEN' not in d['mask'], d
    # 换 token 只动 skd 段，账号本体（uid/昵称）与备注必须原样
    snap = accounts.get_account('smoke-acc.json')
    assert snap['account']['uid'] == '9' and snap['account']['nickName'] == '冒烟'
    accounts.update('smoke-acc.json', lambda s2: s2['skd'].__setitem__('alias', '大号'))
    accounts.set_token('smoke-acc.json', 'SMOKE_TOKEN_WXYZ')
    snap = accounts.get_account('smoke-acc.json')
    assert snap['skd']['alias'] == '大号', '换 token 不该把备注冲掉'
    assert accounts.token_state('smoke-acc.json')['token'] == 'SMOKE_TOKEN_WXYZ'

    # 3) 密文解不开：点名「本机解不开」，而不是「没有 token」
    snap['skd'] = {'data': base64.b64encode(b'not-dpapi').decode('ascii')}
    accounts.save_account('smoke-acc.json', snap)
    st = accounts.token_state('smoke-acc.json')
    assert st['has'] and st['broken'] and st['token'] == '', st
    assert '解不开' in st['error'], st['error']

    # 4) 切号名：归一化、清空、官服填昵称要拦、B 服用户名不许动
    m = api.api_account_maa({}, {'file': 'smoke-acc.json',
                                 'patch': {'accountName': '181 5505'}})['maa']
    assert m['accountName'] == '181****5505', m
    assert m['accountNameFrom'] == 'manual', '没写来源的按手填存'
    # 前 3 位 + 后 4 位（2026-11-22 用户要求）：157 3635 / 157****3635 都归一
    for raw in ('157 3635', '1573635', '157****3635'):
        m = api.api_account_maa({}, {'file': 'smoke-acc.json',
                                     'patch': {'accountName': raw}})['maa']
        assert m['accountName'] == '157****3635', (raw, m)
    m = api.api_account_maa({}, {'file': 'smoke-acc.json',
                                 'patch': {'accountName': ''}})['maa']
    assert m['accountName'] == '', '清空切号名是合法操作，不能拦'
    # 配置文件：只记名字（不校验存在性——MAA 没装也能先存），来源跟着改
    m = api.api_account_maa({}, {'file': 'smoke-acc.json',
                                 'patch': {'profile': ' moren ',
                                           'accountName': '1573635',
                                           'accountNameFrom': 'profile'}})['maa']
    assert m['profile'] == 'moren' and m['accountNameFrom'] == 'profile', m
    # 来源字段只认两个值，乱传一律清空（别把脏值写进账号文件）
    m = api.api_account_maa({}, {'file': 'smoke-acc.json',
                                 'patch': {'accountNameFrom': 'whatever'}})['maa']
    assert m['accountNameFrom'] == '', m
    try:
        api.api_account_maa({}, {'file': 'smoke-acc.json',
                                 'patch': {'accountName': '冒烟'}})
        raise AssertionError('官服填昵称没被拦下')
    except ValueError as e:
        assert '切号名' in str(e), e
    snap = accounts.get_account('smoke-acc.json')
    snap['account']['channelName'] = 'B服'
    accounts.save_account('smoke-acc.json', snap)
    m = api.api_account_maa({}, {'file': 'smoke-acc.json',
                                 'patch': {'accountName': 'abc示例#7986'}})['maa']
    assert m['accountName'] == 'abc示例#7986', m

    # 5) bootstrap 要把日志目录一起给界面（「数据与日志」页要用）
    boot = api.bootstrap({}, {})
    assert {'root', 'accounts', 'config', 'logs', 'appLog'} <= set(boot['paths']), boot['paths']
    assert boot['paths']['logs'].replace('/', '\\').endswith('debug')

    # 6) 主窗口几何：只收合法数值/布尔，坏值丢弃（位置是否还在屏幕上由
    #    main.py 启动时用 webview.screens 判断）
    from core import settings
    settings.save({'windowGeom': {'x': '-100', 'y': 'bad', 'width': 1600,
                                  'height': 900, 'max': 'yes'}})
    g = settings.load()['windowGeom']
    assert g == {'x': -100, 'width': 1600, 'height': 900, 'max': True}, g
    settings.save({'windowGeom': {'x': 1e9, 'width': 10, 'height': 900}})
    assert settings.load()['windowGeom'] == {'height': 900}, settings.load()['windowGeom']
    settings.save({'windowGeom': 'nope'})
    assert settings.load()['windowGeom'] == {}, settings.load()['windowGeom']


# ---------------------------------------------------------------- B39 培养干员
def check_oper_train(tmp):
    """B39：培养干员（练度导入 / 材料不足暂停 / 续跑 / 战斗日志补全）

    2026-11-18 用户要求「新增培养干员 skill：导入需要培养的练度，材料不足
    会暂停」，同时报「自动战斗没有日志」。这里钉住四件最容易错的：

    ① 专精目标是**绝对等级**（``[0,3,0]`` = 二技能专三），不是「再升三级」；
    ② 已经达标的项要从计划里剔掉，否则 MAA 白跑一趟还报一串「失败」；
    ③ 材料不足 = 暂停而不是失败：剩下的计划要落盘，``resume`` 能接着来；
    ④ 战斗过程（编队 / 部署 / 开技能）必须出日志，重复动作不能刷屏。
    """
    sys.path.insert(0, os.path.join(REPO, 'backend'))
    from core import accounts, maalog, maaplan, skills

    _reset_config(tmp)
    cfg = os.path.join(tmp, 'config')
    path = os.path.join(cfg, 'smoke-acc.json')
    with open(path, 'w', encoding='utf-8') as f:
        json.dump({'account': {'uid': '1', 'nickName': '冒烟',
                               'channelName': '官服'},
                   'chars': [
                       {'name': '泥岩', 'profession': '重装', 'elite': 1,
                        'skillLevel': 4,
                        'skills': [{'mastery': 0}, {'mastery': 1}, {'mastery': 0}]},
                       {'name': '银灰', 'profession': '近卫', 'elite': 2,
                        'skillLevel': 7,
                        'skills': [{'mastery': 0}, {'mastery': 3}, {'mastery': 3}]},
                   ]}, f, ensure_ascii=False)

    # 1) 专精写法统一吃下（列表 / 字典 / 冒号 / 中文）
    assert skills._norm_mastery([0, 3, 0]) == [0, 3, 0]
    assert skills._norm_mastery({'2': 3}) == [0, 3, 0]
    assert skills._norm_mastery('2:3') == [0, 3, 0]
    assert skills._norm_mastery('技能2专精3') == [0, 3, 0]
    assert skills._norm_mastery('二技能专三') == [0, 3, 0]
    assert skills._norm_mastery(None) is None
    for bad in ('看不懂', [0, 9, 0], {'9': 1}):
        try:
            skills._norm_mastery(bad)
            raise AssertionError('非法专精目标没被拦：%r' % (bad,))
        except ValueError:
            pass

    # 2) 入参三种写法 → 同一条计划；已达标项剔掉；未知干员当场拦
    rows = skills._train_rows({'operator': '泥岩', 'elite': 2,
                               'skillLevel': 7, 'mastery': [0, 3, 0]})
    assert rows == [{'name': '泥岩', 'elite': 2, 'skillLevel': 7,
                     'mastery': [0, 3, 0]}], rows
    logs = []
    plans = skills._train_plans(rows, 'smoke-acc.json', log=logs.append)
    assert plans == [{'name': '泥岩', 'role': 'Tank', 'elite': 2,
                      'skill_level': 7, 'skill_mastery': [0, 3, 0]}], plans

    done_rows = skills._train_rows({'operator': '银灰', 'elite': 2,
                                    'skillLevel': 7, 'mastery': [0, 3, 0]})
    assert skills._train_plans(done_rows, 'smoke-acc.json',
                               log=logs.append) == []
    assert any('不用培养' in x for x in logs), logs
    try:
        skills._train_plans([{'name': '不存在的干员'}], 'smoke-acc.json',
                            log=lambda *_: None)
        raise AssertionError('未知干员没被拦')
    except ValueError as e:
        assert '没有' in str(e), e

    # 3) core_tasks：plans 原样进 OperProgress；noStartUp 时不补唤醒
    seq = maaplan.core_tasks({'tasks': ['operprogress'], 'plans': plans,
                              'noStartUp': True})
    assert seq == [('OperProgress', {'plans': plans})], seq
    seq = maaplan.core_tasks({'tasks': ['operprogress'], 'plans': plans,
                              'accountName': '5505'})
    assert [t for t, _ in seq] == ['StartUp', 'OperProgress'], seq

    # 4) 材料不足 → 暂停（不是失败），剩下计划落盘、resume 读得回来
    calls = []
    st = {'plans': plans, 'done': {}, 'stop': lambda: calls.append('stop')}
    maaplan._on_core_event({'kind': 'extra', 'what': 'OperProgressDetail',
                            'data': {'name': '泥岩', 'result': 'Success',
                                     'elite': 2}}, lambda *_: None, 't', st)
    assert st['done']['泥岩']['elite'] == 2, st['done']
    maaplan._on_core_event({'kind': 'extra', 'what': 'OperProgressDetail',
                            'data': {'name': '泥岩', 'result': 'Failed',
                                     'result_detail': 'ResourceInsufficient'}},
                           lambda *_: None, 't', st)
    assert '材料不足' in st['pause'], st
    assert calls == ['stop'], calls
    left = skills._remain_plans(plans, st['done'])
    # 精英化已经做完 → 只剩技能与专精（绝对等级，不扣减）
    assert left == [{'name': '泥岩', 'role': 'Tank', 'skill_level': 7,
                     'skill_mastery': [0, 3, 0]}], left
    skills._save_train_plan('smoke-acc.json', left)
    got = skills._load_train_plan()
    assert got and got['account'] == 'smoke-acc.json' and got['plans'] == left, got
    skills._save_train_plan('smoke-acc.json', [])
    assert skills._load_train_plan() is None

    # 4b) 缺芯片 = 「该去补芯片」，不是崩。MaaCore 6.20.1 在 E0→E1 缺普通
    #     芯片时直接返回 ChipNotCraftable、不去加工站合成（上游 issue #18612，
    #     MAA 自己的界面跑也一样）。2026-11-19 用户看到的「卡在升级界面报错」
    #     就是这条 + 下面 start 的误判。日志要写清「缺什么、怎么补」，
    #     精英化没成之后的连环 PrerequisiteNotMet 不许刷屏。
    calls2 = []
    st3 = {'plans': plans, 'done': {}, 'stop': lambda: calls2.append('stop')}
    out3 = []
    maaplan._on_core_event({'kind': 'extra', 'what': 'OperProgressDetail',
                            'data': {'name': '泥岩', 'result': 'Failed',
                                     'result_detail': 'ChipNotCraftable'}},
                           out3.append, 't', st3)
    assert '芯片' in st3['pause'], st3
    assert any('加工站' in x for x in out3), out3
    assert calls2 == ['stop'], calls2
    out4 = []
    maaplan._on_core_event({'kind': 'extra', 'what': 'OperProgressDetail',
                            'data': {'name': '泥岩', 'result': 'Failed',
                                     'result_detail': 'PrerequisiteNotMet'}},
                           out4.append, 't', st3)
    assert out4 == [], out4

    # 4c) 暂停后 _wait_run 不许「重排一次」把刚停下的任务又拉起来
    class _StubEng:
        starts = 0

        def wait(self, timeout=None, poll=1.0):
            return False

        def running(self):
            return False

        def start(self, settle=15.0):
            type(self).starts += 1
            return True

    assert maaplan._wait_run(_StubEng(), 5, lambda *_: None,
                             {'pause': '泥岩 缺精英化芯片'}) is False
    assert _StubEng.starts == 0, '暂停还被重排了'

    # 5) MAA 日志桥：只翻有信息量的行，噪音（识别框为空 / 缺 pipeline）全丢
    tap = maalog.Tap(None)
    msg = tap.translate('[2026-11-18 14:41:00.533][ERR][Px1][Tx2] '
                        'asst::MultiCopilotTaskPlugin::confirm_stage_name '
                        'confirm stage name failed after retrying 3 times, '
                        'stage name: MN-EX-6')
    assert msg and 'MN-EX-6' in msg[1], msg
    assert tap.translate('[2026-11-18 14:41:00.533][WRN][Px1][Tx2] '
                         'asst::VisionHelper::correct_rect roi is empty') is None
    assert tap.translate('[2026-11-18 14:41:00.533][ERR][Px1][Tx2] '
                         'Unknown task: FightSeries-OldMethodFlag') is None
    assert tap.translate('[2026-11-18 14:41:00.533][TRC][Px1][Tx2] x') is None

    # 6) 战斗过程要有日志：编队 / 部署 / 开技能各一条，重复的部署不刷屏
    out = []
    st2 = {'actions': {}, 'deployed': {}}
    for ev in ({'kind': 'extra', 'what': 'BattleFormation',
                'data': {'formation': ['银灰', '泥岩']}},
               {'kind': 'extra', 'what': 'CopilotAction',
                'data': {'action': 'Deploy', 'target': '银灰'}},
               {'kind': 'extra', 'what': 'CopilotAction',
                'data': {'action': 'Deploy', 'target': '银灰'}},
               {'kind': 'extra', 'what': 'CopilotAction',
                'data': {'action': 'UseSkill'}}):
        maaplan._on_core_event(ev, out.append, 't', st2)
    assert out == ['[银灰, 泥岩]', '当前步骤: 部署 银灰',
                   '当前步骤: 使用技能'], out
    # Output / SkillUsage 这类内部记账不该把英文原文写进面板
    out = []
    maaplan._on_core_event({'kind': 'extra', 'what': 'CopilotAction',
                            'data': {'action': 'Output'}},
                           out.append, 't', {'actions': {}})
    assert out == [], out

    # 7) SubTaskStart 的 pipeline 名必须跟真实 asst.log 对得上。
    #    2026-11-18 踩过：映射表的键是照源码猜的（Copilot@BattleStartPreFlag），
    #    而 asst.log 里 first[0] 实际是 BattleStartAll / BattleQuickFormation，
    #    结果战斗一整段没日志。这里把「真实 JSON → maacore._translate →
    #    中文进度」整条链走一遍，键再错位会直接红。
    from core import maacore
    eng = object.__new__(maacore.Engine)   # 不 open，只借 _translate（不碰 DLL）
    samples = [
        ({'first': ['Copilot@WaitUntilEndOfAction'], 'taskchain': 'Copilot'}, '战斗中'),
        ({'first': ['Copilot@FullStageNavigation'], 'taskchain': 'Copilot'}, '找关卡'),
        ({'first': ['Copilot@StageNavigationSlowlySwipeLeft'],
          'taskchain': 'Copilot'}, '滑动找关卡'),
        ({'first': ['BattleStartAll'], 'taskchain': 'Copilot'}, '已开始行动'),
        ({'first': ['BattleQuickFormation'], 'taskchain': 'Copilot'}, '快速编队'),
        ({'first': ['UseMedicine'], 'taskchain': 'Fight'}, '吃理智药'),
        ({'first': ['OperProgress@EliteUp'], 'taskchain': 'OperProgress'}, '精英化'),
    ]
    for d, want in samples:
        ev = eng._translate(maacore.MSG_SUBTASK_START, d)
        assert ev and ev.get('kind') == 'node', (d, ev)
        out = []
        maaplan._on_core_event(ev, out.append, 't', {'nodes': {}})
        assert out == [want], (d, out)   # MAA 面板里阶段就是单独一行，没有前缀
    # 插件类名节点（不是用户能看懂的阶段）静默
    ev = eng._translate(maacore.MSG_SUBTASK_START,
                        {'first': ['BattleProcessTask'], 'taskchain': 'Copilot'})
    out = []
    maaplan._on_core_event(ev, out.append, 't', {'nodes': {}})
    assert out == [], out
    # 按职业筛选的十几种后缀统一归一类
    assert (maaplan._subtask_label('Copilot@BattleQuickFormationRole-Caster')
            == '编队·按职业筛选')

    # 8) 切号名来源（2026-11-22 改）：没绑配置文件时**完全不碰**用户的 MAA
    #    配置；绑了配置文件（用户点名的那份）才读它 StartUp 的 AccountName。
    #    手填过的值（accountNameFrom=manual）优先，档案里的旧号码不许盖回去。
    #    全程只读——`_save_cfg` 必须一次都没被调用。
    from core import maa as maa_mod

    def _forbidden(*a, **k):
        raise AssertionError('没绑配置文件时不许读用户的 MAA 配置')

    orig_load = maa_mod._load_cfg
    maa_mod._load_cfg = _forbidden
    try:
        assert skills._account_name_tail('smoke-acc.json') == '', \
            '没绑定切号名 → 空串（且全程没读 MAA 配置）'
        accounts.save_maa_meta('smoke-acc.json', {'accountName': '5505'})
        assert skills._account_name_tail('smoke-acc.json') == '5505', \
            '账号绑定的切号名要能读到'
    finally:
        maa_mod._load_cfg = orig_load

    fake_cfg = {'Current': 'moren',
                'Configurations': {'moren': {'TaskQueue': [
                    {'TaskType': 'StartUp', 'AccountName': '157****3635',
                     'AccountSwitchEnabled': True}]}}}

    def _no_write(*a, **k):
        raise AssertionError('读配置档案时不许写回用户的 gui.new.json')

    orig_save = maa_mod._save_cfg
    maa_mod._load_cfg = lambda *a, **k: fake_cfg
    maa_mod._save_cfg = _no_write
    try:
        accounts.save_maa_meta('smoke-acc.json', {'profile': 'moren',
                                                  'accountName': '5505',
                                                  'accountNameFrom': 'profile'})
        assert skills._account_name_tail('smoke-acc.json') == '157****3635', \
            '选了配置文件就要按档案里的 AccountName 来'
        # 用户在设置里手改过 → 以他填的为准
        accounts.save_maa_meta('smoke-acc.json', {'accountName': '5505',
                                                  'accountNameFrom': 'manual'})
        assert skills._account_name_tail('smoke-acc.json') == '5505', \
            '手填的切号名不能被档案里的旧号码盖回去'
    finally:
        maa_mod._load_cfg = orig_load
        maa_mod._save_cfg = orig_save
        accounts.save_maa_meta('smoke-acc.json',
                               {'profile': '', 'accountName': '',
                                'accountNameFrom': ''})

    # 9) Engine.wait 的启动宽限：AsstStart 异步生效，刚 start 完 AsstRunning
    #    还是 False——以前这里直接 return，把「还没开始跑」当「跑完」，
    #    run_core 收尾 close，培养任务排进队列的同一毫秒就被析构（17:02
    #    用户实测：OperProgress 一步没跑，任务报错）。
    from types import SimpleNamespace
    from core import maacore
    eng = object.__new__(maacore.Engine)
    eng._done = threading.Event()
    eng._handle = 1
    calls = {'n': 0}

    def _running():
        calls['n'] += 1
        if calls['n'] > 4:             # running 生效后任务正常跑完
            eng._done.set()
            return True
        return False                   # 前 4 次 False（AsstStart 还没生效）

    eng._lib = SimpleNamespace(AsstRunning=lambda h: _running())
    assert eng.wait(timeout=10, poll=0.01) is True, '启动宽限内等到 running'
    eng2 = object.__new__(maacore.Engine)
    eng2._done = threading.Event()
    eng2._handle = 1
    flip = {'n': 0}

    def _flip():
        flip['n'] += 1
        return flip['n'] <= 3          # 先跑起来，然后被停

    eng2._lib = SimpleNamespace(AsstRunning=lambda h: _flip())
    assert eng2.wait(timeout=10, poll=0.01) is False, \
        '跑过之后 running 变 False → 停（_done 未 set）'

    # 10) Engine.start 的收尾重试：上一次任务刚跑完时 AsstStart 会返回 false
    #     （AllTasksCompleted 早于工作线程收尾，AsstRunning 仍为 true）——
    #     run_core 第二段「唤醒完了再排培养」正好撞这个窗口，用户 2026-11-18
    #     看到的就是 StartUp 完成 → 排队培养 → AsstStart 返回失败。
    eng3 = object.__new__(maacore.Engine)
    eng3._done = threading.Event()
    eng3._handle = 1
    eng3._chain_starts = 0
    st = {'start_calls': 0, 'running': 3}

    def _asst_start(h):
        st['start_calls'] += 1
        return st['running'] <= 0        # 还没退干净就拒

    def _asst_running(h):
        if st['running'] > 0:
            st['running'] -= 1
            return True
        return False

    eng3._lib = SimpleNamespace(AsstStart=_asst_start, AsstRunning=_asst_running)
    assert eng3.start(settle=5) is True, '退干净后要能重试成功'
    assert st['start_calls'] == 2, st

    # AsstStart 被拒、但实例一直在跑：这是「上一批还在收尾、队列继续被消费」，
    # **不是**失败。2026-11-19 用户报「培养卡在升级界面报错」，三次全是这条：
    # asst.log 里 00:25:09.674 Start | block（返回 false）→ 00:25:09.776
    # TaskChainStart（任务照跑），我们在 15 秒后把它判成失败抛错。
    eng4 = object.__new__(maacore.Engine)
    eng4._done = threading.Event()
    eng4._handle = 1
    eng4._chain_starts = 0
    eng4._lib = SimpleNamespace(AsstStart=lambda h: False,
                                AsstRunning=lambda h: True)
    assert eng4.start(settle=0.2) is True, \
        '一直 running = 队列还在被消费，不许判成「AsstStart 返回失败」'

    # 更准的判据：新任务链开始（_chain_starts 增加）就立刻返回，不干等 settle
    eng5 = object.__new__(maacore.Engine)
    eng5._done = threading.Event()
    eng5._handle = 1
    eng5._chain_starts = 0

    def _deny_then_chain(h):
        threading.Timer(0.1, lambda: setattr(eng5, '_chain_starts', 1)).start()
        return False

    eng5._lib = SimpleNamespace(AsstStart=_deny_then_chain,
                                AsstRunning=lambda h: True)
    t0 = time.time()
    assert eng5.start(settle=5) is True
    assert time.time() - t0 < 2, '看到新链开始就该立刻返回'

    # 11) 账号列表要带出已绑定的切号名：用户设置里配过尾号，助手还追问过一次
    #     （2026-11-18）——列表里有值，模型才不会重复问
    from core import agent as agent_mod
    lc = agent_mod._tool_list_accounts({})
    row = next((a for a in lc['accounts'] if a['file'] == 'smoke-acc.json'), None)
    assert row is not None, lc
    assert 'accountName' in row, '账号列表少了 accountName 字段'
    assert 'accountName' in (lc.get('hint') or ''), 'hint 没提示已有尾号就别问'


def check_config_globals(tmp):
    """B40：config/ 里的全局 json 不许把账号列表炸掉

    2026-11-19 01:24 用户实测「突然无法自动战斗」：培养暂停时 skills 把
    ``train-plan.json`` 落进 config/（里面 ``account`` 是**文件名字符串**），
    ``accounts.list_accounts`` 的 ``(snap.get('account') or {}).get('uid')``
    正好撞上字符串 → 整个账号列表抛 AttributeError → 唤醒 / 战斗 / 培养
    全部报「'str' object has no attribute 'get'」。

    这里把「我们自己的全局文件」和「畸形 account 段」都摆进目录，断言只有
    真账号被列出、且谁都不抛。
    """
    _reset_config(tmp)
    from core import accounts, skills, updater
    cfg = os.path.join(tmp, 'config')

    def dump(name, obj):
        with open(os.path.join(cfg, name), 'w', encoding='utf-8') as f:
            json.dump(obj, f, ensure_ascii=False)

    dump('good.json', {'account': {'uid': '42', 'nickName': '冒烟',
                                   'channelName': '官服'},
                       'maa': {'accountName': '181****5505'},
                       'stats': {'charCount': 3}})
    # 真正踩雷的那个：account 是文件名字符串
    dump('train-plan.json', {'account': 'good.json', 'savedAt': '',
                             'plans': [{'name': '山'}]})
    dump('str-account.json', {'account': 'oops'})
    dump('list-account.json', {'account': ['oops']})
    dump('bad-segs.json', {'account': {'uid': '43'},
                           'stats': 'oops', 'maa': 'oops', 'skd': 'oops'})
    dump('arr.json', [1, 2, 3])

    assert 'train-plan.json' in updater.NON_ACCOUNT_JSON, \
        '培养计划文件必须登记成全局文件，不是账号'

    rows = accounts.list_accounts()
    files = sorted(r['file'] for r in rows)
    assert files == ['bad-segs.json', 'good.json'], files

    bad = next(r for r in rows if r['file'] == 'bad-segs.json')
    assert bad['stats']['charCount'] is None, 'stats 是字符串时应当当空'
    assert bad['maaAccountName'] == '', 'maa 是字符串时应当当空'
    assert bad['hasToken'] is False

    good = next(r for r in rows if r['file'] == 'good.json')
    assert good['maaAccountName'] == '181****5505'

    # 每个 skill 开跑第一句都是 _account_file('')
    assert skills._account_file('') == 'good.json'
    assert skills._account_file('冒烟') == 'good.json'

    # 同步侧扫描 / 同名改名也不能被这些文件带崩
    assert sorted(updater.scan_accounts(cfg)) == ['42', '43']


def check_raid_order(tmp):
    """B41：每关只打真正要打的那一档（默认突袭、可逐关指定）

    用户 2026-11-19 03:13 实测反馈：「说好只排突袭，结果又从头挂了一遍普通
    EX-1」。asst.log 01:42 证明 MaaCore 拿到 is_raid=true 会自己点
    ChangeToRaidDifficulty 切难度，不需要前面垫一条普通；上一版排
    「普通 → 突袭」两条，用户看到的就是白打一次普通。

    这里钉六件事：
    ① 默认 raid='auto'：**活动 EX / S 关排普通+突袭**（2026-12-10 用户口径：
       这两档突袭必打，首通奖励都在突袭那档），其它关卡只排普通；显式
       raid='normal' 才是只普通（2026-11-23：说「挂 1 到 5 普通」却不许排突袭）；
       raid='raid' 只排突袭；
    ② raid='both'：普通 → 突袭两条，顺序不能反；
    ③ raid=False / 'normal'：只排普通；
    ④ stages 支持 @raid / @both / @normal 逐关覆盖（agent 承诺的
      「EX-1~5 只打突袭、EX-6/7 普通+突袭」要能落地）；
    ⑤ prepare_copilot 不再自动给突袭垫普通；
    ⑥ 主线险地（#s）仍是单条 is_raid=true。
    """
    _reset_config(tmp)
    from core import copilot, maaplan, skills

    stage_name = {}

    def fake_search(st, snap, pages=1, limit=6):
        st = st.upper()
        base = sum(ord(c) for c in st) * 100
        stage_name[base] = st
        stage_name[base + 1] = st
        return {'stages': [
            {'stage': {'code': st, 'variant': 'normal'},
             'ops': [{'copilotId': base, 'mode': 'ready', 'rating': 9,
                      'title': '普通作业', 'difficulty': copilot.DIFF_NORMAL}]},
            {'stage': {'code': st, 'variant': 'raid'},
             'ops': [{'copilotId': base + 1, 'mode': 'ready', 'rating': 8,
                      'title': '突袭作业', 'difficulty': copilot.DIFF_RAID}]},
        ]}

    def fake_fetch(cid):
        cid = int(cid)
        if cid == 301:      # 通用位作业：既能打普通也能打突袭
            return ({'stage_name': 'SV-EX-3'},
                    copilot.DIFF_NORMAL | copilot.DIFF_RAID, 'SV-EX-3', [], True)
        raid = cid % 100 == 1
        flags = copilot.DIFF_RAID if raid else copilot.DIFF_NORMAL
        return ({'stage_name': stage_name.get(cid, 'X')}, flags,
                stage_name.get(cid, 'X'), [], True)

    old = (copilot.search, copilot.fetch_prepared, skills._default_maa_dir)
    copilot.search, copilot.fetch_prepared = fake_search, fake_fetch
    skills._default_maa_dir = lambda: tmp
    try:
        logs = []
        rows, _retry, _miss = skills._prepare_ops(['SV-EX-1', 'SV-EX-2'], '',
                                                  logs.append)
        seq = [(r['stage_name'], r['is_raid']) for r in rows]
        # ① 2026-12-10 用户口径：活动 EX / S 关没明说难度就「普通+突袭」都打
        #    （这两档突袭必打，首通奖励都在突袭那档）；显式 'normal' 才是只普通
        assert seq == [('SV-EX-1', False), ('SV-EX-1', True),
                       ('SV-EX-2', False), ('SV-EX-2', True)], seq

        # ①a 普通关（不是 EX / S）默认仍只排普通，不许替他升级
        rows_pl, _, _mpl = skills._prepare_ops(['1-7'], '', logs.append)
        assert [(r['stage_name'], r['is_raid']) for r in rows_pl]             == [('1-7', False)]

        # ①b 显式 raid='raid' 才只排突袭
        rows_r, _, _m = skills._prepare_ops(['SV-EX-1'], '', logs.append,
                                            raid='raid')
        assert [(r['stage_name'], r['is_raid']) for r in rows_r] == [('SV-EX-1', True)]

        # ② both：普通 → 突袭两条，顺序不能反
        rows_b, _, _mb = skills._prepare_ops(['SV-EX-1'], '', logs.append,
                                             raid='both')
        seq_b = [(r['stage_name'], r['is_raid']) for r in rows_b]
        assert seq_b == [('SV-EX-1', False), ('SV-EX-1', True)], seq_b

        # ③ raid=False / 'normal'：只排普通
        rows2, _, _m2 = skills._prepare_ops(['SV-EX-1'], '', logs.append,
                                            raid=False)
        assert [(r['stage_name'], r['is_raid']) for r in rows2] == [('SV-EX-1', False)]
        rows2b, _, _m2b = skills._prepare_ops(['SV-EX-1'], '', logs.append,
                                              raid='normal')
        assert [(r['stage_name'], r['is_raid']) for r in rows2b] == [('SV-EX-1', False)]

        # ④ 逐关覆盖：EX-1 只突袭、EX-2 普通+突袭（agent 承诺的混合计划）
        want = {'SV-EX-1': 'raid', 'SV-EX-2': 'both'}
        rows_w, _, _mw = skills._prepare_ops(['SV-EX-1', 'SV-EX-2'], '',
                                            logs.append, raid='auto', wants=want)
        seq_w = [(r['stage_name'], r['is_raid']) for r in rows_w]
        assert seq_w == [('SV-EX-1', True), ('SV-EX-2', False),
                         ('SV-EX-2', True)], seq_w

        # 解析 @ 后缀与 dict 写法
        codes, wants = skills._parse_stages(
            ['SV-EX-1@raid', 'SV-EX-2@both', 'SV-EX-3@normal',
             {'stage': 'SV-EX-4', 'raid': True}, 'SV-EX-5'])
        assert codes == ['SV-EX-1', 'SV-EX-2', 'SV-EX-3', 'SV-EX-4', 'SV-EX-5'], codes
        assert wants == {'SV-EX-1': 'raid', 'SV-EX-2': 'both',
                         'SV-EX-3': 'normal', 'SV-EX-4': 'both'}, wants

        # 某一关没作业 / 搜挂了：跳过它继续，别拖垮整批（预检标 unknown
        # 的关卡、作业站抽风时靠这条，否则一发请求失败整次挂机都不跑）
        logs_skip = []

        def fake_search_mixed(st, snap, pages=1, limit=6):
            if st.upper() == 'XX-1':
                return {'stages': []}
            return fake_search(st, snap, pages=pages, limit=limit)

        copilot.search = fake_search_mixed
        rows_skip, _, _ms = skills._prepare_ops(['SV-EX-1', 'XX-1'], '',
                                                logs_skip.append)
        assert [(r['stage_name'], r['is_raid']) for r in rows_skip] == [
            ('SV-EX-1', False), ('SV-EX-1', True)], rows_skip
        assert any('跳过 XX-1' in x for x in logs_skip), logs_skip
        copilot.search = fake_search

        # ⑤ 突袭条目不再自动垫一条普通（上一版就是它让用户白打一遍普通）
        logs3 = []
        rows3 = maaplan.prepare_copilot(
            [{'copilotId': 301, 'stageCode': 'SV-EX-3', 'variant': 'raid'}],
            tmp, log=logs3.append)
        assert [(r['stage_name'], r['is_raid']) for r in rows3] == \
            [('SV-EX-3', True)], rows3
        assert not any('补一条普通' in x for x in logs3), logs3

        # 主线险地（#s）不是突袭：不补普通条目
        logs5 = []
        copilot.fetch_prepared = lambda cid: ({'stage_name': 'main_15-3#s'},
                                              copilot.DIFF_NORMAL | copilot.DIFF_RAID,
                                              'main_15-3#s', [], True)
        rows5 = maaplan.prepare_copilot(
            [{'copilotId': 501, 'stageCode': '15-3', 'variant': 'raid'}],
            tmp, log=logs5.append)
        assert [(r['stage_name'], r['is_raid']) for r in rows5] == [('15-3', True)], rows5
    finally:
        copilot.search, copilot.fetch_prepared, skills._default_maa_dir = old


def check_agent_tool_chain(tmp):
    """B42：工具调用历史断链 + 点名换作业真的生效（2026-11-19 03:00）

    用户报「老是存在这种报错」：服务端 400 `Messages with role 'tool' must be
    a response to a preceding message with 'tool_calls'`。三种断法：

    ① `_trim` 按条数裁剪，切点落在 tool_calls 与 tool 结果中间 → 开头孤儿 tool；
    ② 工具要确认、用户点取消 → tool_call 永远没有响应；
    ③ 工具抛异常 / 一批调用里后面几个没执行。

    历史断一次就每轮都 400（坏消息一直在 s.messages 里），所以发送前必须
    `_sanitize`：孤儿 tool 丢弃、缺响应的 tool_call 补占位。

    第二个问题：「换了作业但 MAA 还是用同一份」。skill_fight 新增 ops 参数
    钉住 copilotId，`_prepare_ops(fixed=...)` 不许再搜索。
    """
    _reset_config(tmp)
    from types import SimpleNamespace
    from core import agent, copilot, skills

    def ids(msgs):
        return [(m.get('role'), m.get('tool_call_id') or '') for m in msgs]

    tc = {'id': 'call_a', 'type': 'function',
          'function': {'name': 'skill_fight', 'arguments': '{}'}}
    msgs = [
        {'role': 'user', 'content': '开打'},
        {'role': 'tool', 'tool_call_id': 'orphan', 'content': '孤儿'},   # ①
        {'role': 'assistant', 'content': '', 'tool_calls': [tc]},
        {'role': 'user', 'content': '算了'},                              # ② 没响应
    ]
    out = agent._sanitize(msgs)
    assert ('tool', 'orphan') not in ids(out), '孤儿 tool 要丢掉'
    # 每个 tool 前面必须有带同名 tool_calls 的 assistant
    seen = set()
    for m in out:
        if m['role'] == 'assistant':
            seen |= {x.get('id') for x in (m.get('tool_calls') or [])}
        elif m['role'] == 'tool':
            assert m.get('tool_call_id') in seen, 'tool 前面没有对应 tool_calls'
    assert any(m['role'] == 'tool' and m.get('tool_call_id') == 'call_a'
               for m in out), '缺响应的 tool_call 要补占位'

    # 正常序列原样保留
    good = [{'role': 'user', 'content': 'q'},
            {'role': 'assistant', 'content': '', 'tool_calls': [tc]},
            {'role': 'tool', 'tool_call_id': 'call_a', 'content': 'ok'}]
    assert agent._sanitize(good) == good, '合法序列不许改动'

    # ③ 裁剪后不能以 tool 开头
    s = SimpleNamespace(messages=[{'role': 'user', 'content': 'q'}] +
                        [{'role': 'tool', 'tool_call_id': 't%d' % i,
                          'content': ''} for i in range(40)])
    agent._trim(s)
    assert s.messages[0]['role'] == 'user'
    assert all(m['role'] != 'tool' for m in s.messages[1:]), \
        '裁剪后开头不许是半截工具结果'

    # ---- 点名换作业：fixed 里给了 copilotId 就不再搜索 ----
    stage_name = {4242: 'SV-EX-1'}
    hits = {'search': 0}

    def fake_search(st, snap, pages=1, limit=6):
        hits['search'] += 1
        return {'stages': [{'stage': {'code': st, 'variant': 'raid'},
                            'ops': [{'copilotId': 4242, 'mode': 'ready',
                                     'rating': 9, 'title': '默认那份'}]}]}

    def fake_fetch(cid):
        cid = int(cid)
        return ({'stage_name': stage_name.get(cid, 'SV-EX-1')},
                copilot.DIFF_RAID, 'SV-EX-1', [], True)

    old = (copilot.search, copilot.fetch_prepared, skills._default_maa_dir)
    copilot.search, copilot.fetch_prepared = fake_search, fake_fetch
    skills._default_maa_dir = lambda: tmp
    try:
        logs = []
        rows, _, _m = skills._prepare_ops(['SV-EX-1'], '', logs.append,
                                          fixed={'SV-EX-1': 98765}, raid='raid')
        assert hits['search'] == 0, '指名作业后不许再搜作业站'
        assert rows[0]['filename'].endswith('98765.json'), rows
        assert rows[0]['is_raid'] is True, rows
        assert any('按指定作业 #98765' in x for x in logs), logs
    finally:
        copilot.search, copilot.fetch_prepared, skills._default_maa_dir = old


def check_battle_retry(tmp):
    """B43：换作业重挂 + 分段扫图 + 「不猜逐关成败」（2026-11-22 改口径）

    ① 不再把 StageDrops 当「这关成功」：MaaCore 在 Copilot 里根本不发这个
      回调，算出来的「成功 0 关」是假消息，`_mark_clear` 现在什么也不记
    ② 作业翻车时日志明确「✘ X 翻车：原因」，能看出是哪一关
    ③ 失败后换下一份作业，**从卡住的那关往后重挂**（前面的关不重打）
    ④ skill_sweep 的分段顺序：普通关 → EX 普通 → EX 突袭 → S 关
    ⑤ S 段默认也打突袭（2026-12-10 新口径：S 突袭必打），只有
       s_raid=False 才只普通
    ⑥ 复刻活动（2026-12-17 口径）：没打过全套（含 TR 教学关）；去年打过 →
       普通照打（不含 TR）+ EX 全部普通 + 最后一关 EX 再补突袭
    """
    _reset_config(tmp)
    from core import copilot, maaplan, resources, skills

    # ① 逐关成败不统计：掉落回调进来也不要写「战斗成功」、不记 results
    st = {'stage': 'SV-EX-1', 'cleared': {}, 'results': [], 'cur_cid': 41623}
    logs = []
    maaplan._mark_clear({'stats': [{'itemName': '固源岩', 'addQuantity': 2}]},
                        logs.append, st)
    assert st['results'] == [], st
    assert not any('成功' in x for x in logs), logs
    maaplan._on_core_event({'kind': 'extra', 'what': 'StageDrops',
                            'data': {'stats': [{'itemName': '固源岩',
                                                'addQuantity': 2}]}},
                           logs.append, None, st)
    assert any('掉落' in x for x in logs), logs
    assert not any('战斗成功' in x for x in logs), logs
    assert st['results'] == [], st

    # ② 翻车要说清是哪一关
    st2 = {'stage': 'SV-EX-2', 'cleared': {}, 'results': []}
    logs2 = []
    maaplan._mark_fail({'chain': 'Copilot', 'why': 'not enough operators'},
                       logs2.append, st2)
    assert st2['results'] and st2['results'][0]['ok'] is False, st2
    assert any('✘ SV-EX-2 翻车' in x for x in logs2), logs2
    # 不是 Copilot 链挂了（例如 StartUp）：没有「哪一关」，不记到关卡上
    st2b = {'stage': 'SV-EX-2', 'cleared': {}, 'results': []}
    maaplan._mark_fail({'chain': 'StartUp', 'why': 'x'}, logs2.append, st2b)
    assert st2b['results'] == [], st2b
    # 同一关先失败后成功：算成功
    ok, bad = maaplan._tally([{'stage': 'A', 'ok': False, 'why': 'x'},
                              {'stage': 'A', 'ok': True, 'why': ''}])
    assert ok == ['A'] and bad == [], (ok, bad)

    # ③ 换作业重挂：只挂没成功的那关，并且换成候选里的下一份
    def fake_fetch(cid):
        cid = int(cid)
        code = 'SV-EX-%d' % (2 if cid in (102, 202) else 1)
        return ({'stage_name': code}, copilot.DIFF_RAID, code, [], True)

    class Eng:
        def __init__(self):
            self.appended, self.chains = [], []

        def append(self, typ, params):
            self.appended.append((typ, params))
            self.chains.append({'chain': typ, 'ok': True, 'stopped': False})

        def start(self):
            return True

        def running(self):
            return False

        def wait(self, timeout=0, poll=0.5):
            return True

        def stop(self):
            pass

    old = (copilot.fetch_prepared, skills._default_maa_dir)
    copilot.fetch_prepared = fake_fetch
    skills._default_maa_dir = lambda: tmp
    old_leave = maaplan._leave_result
    # 这一段只关心「排了哪几份作业」；离开结算页的真实行为由 B56 ⑧ 用假 Touch 测
    maaplan._leave_result = lambda *a, **k: True
    try:
        eng = Eng()
        # 只记了「卡在 SV-EX-2」这一条失败（没有逐关成功记录）
        state = {'stage': 'SV-EX-2', 'cleared': {},
                 'results': [{'stage': 'SV-EX-2', 'ok': False, 'why': 'x',
                              'at': 0, 'cid': 102}],
                 'tried': {'SV-EX-1@raid': 101, 'SV-EX-2@raid': 102},
                 'by_file': {}, 'cid_of': {}, 'last_log': 0}
        spec = {'copilotList': [
                    {'filename': 'SV-EX-1_101.json', 'stage_name': 'SV-EX-1',
                     'is_raid': True},
                    {'filename': 'SV-EX-2_102.json', 'stage_name': 'SV-EX-2',
                     'is_raid': True}],
                'retry': {'maxRounds': 3,
                          'pool': {'SV-EX-1@raid': [101, 201],
                                   'SV-EX-2@raid': [102, 202]}}}
        logs3 = []
        swapped, mark = maaplan._retry_failed(eng, spec, state, logs3.append,
                                              tmp, time.time() + 600)
        # 换到候选 #202 就重排一次；桩里这一轮的链是 ok，所以按「没再报失败
        # 就收手」直接结束——不会把刚打完的关再排一遍。
        assert len(eng.appended) == 1, eng.appended
        rows = eng.appended[0][1]['copilot_list']
        assert [r['stage_name'] for r in rows] == ['SV-EX-2'], rows
        assert rows[0]['filename'].endswith('_202.json'), rows
        assert swapped and swapped[0]['to'] == 202, swapped
        assert mark is not None, '重试过就要给收尾一个 chains 分界'
        assert any('换作业重挂：SV-EX-2' in x for x in logs3), logs3
        assert not any('SV-EX-1' in x for x in logs3), '卡住之前的关不该重挂'

        # 候选用完又翻车：同一份再试一次（用户 2026-11-22：「翻车后 agent 要
        # 帮我重新挂」，不能因为没别的作业就把后面几关一起丢下）
        class EngBad(Eng):
            def append(self, typ, params):
                super().append(typ, params)
                self.chains[-1]['ok'] = False      # 这一轮又翻车

        eng2 = EngBad()
        state2 = {'stage': 'SV-EX-2',
                  'results': [{'stage': 'SV-EX-2', 'ok': False, 'why': '三星',
                               'at': 0, 'cid': 102}],
                  'tried': {'SV-EX-2@raid': 102},
                  'by_file': {}, 'cid_of': {}, 'last_log': 0}
        logs4 = []
        maaplan._retry_failed(eng2, {'copilotList': spec['copilotList']},
                              state2, logs4.append, tmp, time.time() + 600)
        assert len(eng2.appended) == 1, eng2.appended
        same_rows = eng2.appended[0][1]['copilot_list']
        assert same_rows[0]['filename'].endswith('_102.json'), same_rows
        assert any('同一份' in x for x in logs4), logs4
        # 同一份只补试一次；再失败就跳过这关（不死循环）
        assert state2.get('same_retry') == ['SV-EX-2@raid'], state2.get('same_retry')
        assert any('跳过 SV-EX-2' in x for x in logs4), logs4
    finally:
        copilot.fetch_prepared, skills._default_maa_dir = old
        maaplan._leave_result = old_leave

    # ④ 分段扫图：普通 → EX（每关普通+突袭连着）→ S（普通+突袭）
    # 2026-12-10 用户口径（覆盖 2026-11-23 的旧口径）：
    #   ① EX 段不再拆「先 8 关普通、再 8 关突袭」，合成一段、段内按关卡交错
    #      （EX-1 普 → EX-1 突 → EX-2 普…）：两档阵容常常一样，省一轮重新编队；
    #   ② 新活动的 EX / S 突袭**必打**（首通奖励都在突袭那档），S 段默认也
    #      排普通+突袭，只有用户明说「S 不要突袭」才 s_raid=False。
    old_res = resources.resolve
    resources.resolve = lambda kw: {
        'mode': 'activity', 'title': '测试活动', 'stages': [
            {'code': 'SV-1', 'story': False, 'stageId': 'act55side_01'},
            {'code': 'SV-2', 'story': False, 'stageId': 'act55side_02'},
            {'code': 'SV-EX-1', 'story': False, 'stageId': 'act55side_ex01'},
            {'code': 'SV-S-1', 'story': False, 'stageId': 'act55side_s01'},
            {'code': 'SV-ST-1', 'story': True, 'stageId': 'act55side_st01'}]}
    try:
        segs, title = skills._sweep_segments('SV', lambda *_: None)
        assert [s['name'] for s in segs] == ['普通关', 'EX 关·普通+突袭',
                                            'S 关·普通+突袭'], segs
        assert [s['variant'] for s in segs] == ['normal', 'both', 'both'], segs
        assert all('ST-' not in c for s in segs for c in s['codes']), segs
        # 交错靠 _select_ops 的 both 分支（每关 _add 普通 → _add 突袭），
        # 段里的 codes 仍然每关只出现一次，别自己展开成重复项
        exseg = next(s for s in segs if s['name'].startswith('EX 关'))
        assert exseg['codes'] == ['SV-EX-1'], exseg
        sseg = next(s for s in segs if s['name'].startswith('S 关'))
        assert sseg['codes'] == ['SV-S-1'], sseg
        segs2, _ = skills._sweep_segments('SV', lambda *_: None, raid='normal')
        assert [(s['name'], s['variant']) for s in segs2] == [
            ('普通关', 'normal'), ('EX 关', 'normal'),
            ('S 关', 'normal')], segs2
        segs3, _ = skills._sweep_segments('SV', lambda *_: None, tiers=['ex'])
        assert [s['name'] for s in segs3] == ['EX 关·普通+突袭'], segs3
        # ⑤ S 段默认打突袭（2026-12-10）；明确说不要才关；只突袭时 S 也突袭
        segs4, _ = skills._sweep_segments('SV', lambda *_: None, raid='raid')
        assert [(s['name'], s['variant']) for s in segs4] == [
            ('普通关', 'normal'), ('EX 关·突袭', 'raid'),
            ('S 关·突袭', 'raid')], segs4
        segs5, _ = skills._sweep_segments('SV', lambda *_: None, s_raid=False)
        assert [s['variant'] for s in segs5] == ['normal', 'both', 'normal'], segs5

        # ⑥ 复刻活动（2026-12-17 口径）：去年打过 → 普通照打（不含 TR 教学关）
        # + EX 全部普通 + 最后一关 EX 再补突袭；没打过 → 全套（含 TR 教学关）
        resources.resolve = lambda kw: {
            'mode': 'activity', 'title': '雪山降临1101', 'stages': [
                {'code': 'OS-1', 'story': False},
                {'code': 'OS-TR-1', 'story': False},
                {'code': 'OS-EX-2', 'story': False},
                {'code': 'OS-EX-8', 'story': False},
                {'code': 'OS-S-1', 'story': False}]}
        segs6, _ = skills._sweep_segments('OS', lambda *_: None,
                                          reprint_done=True)
        assert [(s['name'], s['variant'], s['codes']) for s in segs6] == [
            ('普通关', 'normal', ['OS-1']),
            ('EX 关', 'normal', ['OS-EX-2']),
            ('EX 关·末关普通+突袭', 'both', ['OS-EX-8'])], segs6
        # 去年没打过 = 新活动口径：普通关含 TR 教学关，EX / S 都普通+突袭
        segs6b, _ = skills._sweep_segments('OS', lambda *_: None)
        assert [(s['name'], s['variant'], s['codes']) for s in segs6b] == [
            ('普通关', 'normal', ['OS-1', 'OS-TR-1']),
            ('EX 关·普通+突袭', 'both', ['OS-EX-2', 'OS-EX-8']),
            ('S 关·普通+突袭', 'both', ['OS-S-1'])], segs6b
        # 不是复刻（DS 没标 reprint）：「去年打过」不生效，仍按全套排
        resources.resolve = lambda kw: {
            'mode': 'activity', 'title': '星星不愿入睡', 'stages': [
                {'code': 'DS-1', 'story': False},
                {'code': 'DS-EX-8', 'story': False},
                {'code': 'DS-S-1', 'story': False}]}
        segs7, _ = skills._sweep_segments('DS', lambda *_: None,
                                          reprint_done=True)
        assert [s['variant'] for s in segs7] == ['normal', 'both', 'both'], segs7
    finally:
        resources.resolve = old_res


def check_event_nav(tmp):
    """B44：当期活动导航 + 翻车重挂前点结算页 + 关卡名单核对

    ① 当期活动表带有效期（OS 到 2026-12-02，TL 只剩商店到 11-28），过期只提示不失效
    ② 用户说「最新活动 / 活动名」能落到真实代号（OS-1；已结束的 TL 排后面）
    ③ 导航模板都在包里（缺了就只能靠兜底坐标）
    ④ goto_stage_list 对当期活动先走 eventnav，不再点老的活动大图
    ⑤ 翻车重挂前点一下结算页（MAA 自己的 ClickCorner 位置）回关卡列表
    ⑥ 名单核对：用户点名的关之外的编号一律剔掉
    """
    _reset_config(tmp)
    import datetime

    from core import eventnav, maaplan, pages, skills, stagenav

    # ① 有效期（2026-12-02 起：DS 接档，OS 关卡结束但商店留到 12-23）
    assert eventnav.has('OS-EX-1') and not eventnav.has('SV-EX-1')
    assert not eventnav.is_expired('OS', datetime.date(2026, 12, 3))
    assert eventnav.is_expired('OS', datetime.date(2026, 12, 24))
    assert not eventnav.is_expired('DS', datetime.date(2026, 12, 10))
    # 2026-12-16 DS 关卡结束，商店/奖励领到 12/23（until 跟着改 12/23）
    assert not eventnav.is_expired('DS', datetime.date(2026, 12, 17))
    assert eventnav.is_expired('DS', datetime.date(2026, 12, 24))
    # 当期换 UR 复刻：活动主页「作战结束时间 2026/12/26 03:59」
    assert not eventnav.is_expired('UR', datetime.date(2026, 12, 26))
    assert eventnav.is_expired('UR', datetime.date(2026, 12, 27))
    assert not eventnav.is_expired('TL', datetime.date(2026, 11, 27))
    assert eventnav.is_expired('TL', datetime.date(2026, 11, 29))
    act = eventnav.active(datetime.date(2026, 12, 16))
    assert act[0]['prefix'] == 'UR', '正在开的 UR 复刻要排在已结束的 DS / OS 前面'
    assert any(r['prefix'] == 'DS' and r['closed'] for r in act), act
    assert any(r['prefix'] == 'OS' and r['until'] == '2026-12-23' for r in act), act
    assert not any(r['prefix'] == 'TL'
                   for r in eventnav.active(datetime.date(2026, 12, 1)))

    # ② 指代 → 真实代号
    assert eventnav.match_name('最新活动') == 'UR-1'
    assert eventnav.match_name('当期活动') == 'UR-1'
    assert eventnav.match_name('未许之地') == 'UR-1'
    assert eventnav.match_name('未许之地复刻') == 'UR-1'
    assert eventnav.match_name('星星不愿入睡') == 'DS-1'
    assert eventnav.match_name('雪山降临') == 'OS-1'
    assert eventnav.match_name('时间啊，向前！') == 'TL-1'
    assert eventnav.match_name('时间啊向前') == 'TL-1'
    assert eventnav.match_name('覆潮之下') == ''
    assert skills.norm_stage('最新活动')[0] == 'UR-1'
    assert skills.norm_stage('未许之地')[0] == 'UR-1'
    assert skills.norm_stage('SV-EX-1')[0] == 'SV-EX-1'

    # ③ 模板齐全 + 分区结构
    # 2026-12-16 当期换成 UR（未许之地·复刻）：横幅入口 + 普通图 / EX 图两个
    # 分区 + 商店（平流层售楼处）/ 任务奖励（浮空舱检修单）两个工具入口
    ent = eventnav.ENTRIES['UR']
    for s in ([ent['entry']] + list(ent['zones'].values())
              + list(ent['tools'].values())):
        p = eventnav._tpl_path(s['tpl'])
        assert p and os.path.isfile(p), s
    assert set(ent['zones']) == {'base', 'ex'}, ent['zones']
    assert set(ent['tools']) == {'shop', 'reward'}, ent['tools']
    for k, v in ent['zones'].items():
        assert len(v['tap']) == 2 and len(v['roi']) == 4, (k, v)
    assert ent['zones']['base']['label'] == '天空生活展会', ent['zones']['base']
    assert ent['zones']['ex']['label'] == '逃离哥伦比亚', ent['zones']['ex']
    assert ent['tools']['shop']['label'] == '平流层售楼处', ent['tools']['shop']
    assert ent['tools']['reward']['label'] == '浮空舱检修单', ent['tools']['reward']
    # 复刻标记；奖励页没有「一键领取」（实拍只有一列进度条）→ 不写 claim；
    # 两张图右下都有同名切换按钮，没有能当锚的独立横幅 → 不写 map
    assert ent.get('reprint') is True and not ent.get('claim') \
        and not ent.get('map'), ent

    # ③b 标定自检：roi（1280 口径左上角 + 宽高）的中心必须和兜底 tap 对得上，
    #    且 roi 尺寸 ≈ 模板尺寸 / 1.5。换模板忘改 roi 就会「点得到但认不到」，
    #    2026-12-09 终端页横幅换版（小字条 → 白卡片 + 进度条）就是这么踩的：
    #    模板与坐标同时失效，导航卡在「找不到活动提示条」。
    from PIL import Image as _Image
    for _name, _spec in ([('entry', ent['entry'])] + list(ent['zones'].items())
                         + list(ent['tools'].items())):
        _cx = _spec['roi'][0] + _spec['roi'][2] / 2.0
        _cy = _spec['roi'][1] + _spec['roi'][3] / 2.0
        assert abs(_cx - _spec['tap'][0]) <= 6 and abs(_cy - _spec['tap'][1]) <= 6, \
            ('roi 与 tap 对不上', _name, _spec)
        _iw, _ih = _Image.open(eventnav._tpl_path(_spec['tpl'])).size
        assert abs(_spec['roi'][2] * 1.5 - _iw) <= 4, ('roi 宽与模板不符', _name, _spec, _iw)
        assert abs(_spec['roi'][3] * 1.5 - _ih) <= 4, ('roi 高与模板不符', _name, _spec, _ih)
    # 2026-12-16 DS 关卡也结束了（商店/奖励到 12/23）：入口换成终端页
    # ATTENTION 第一格那张「作战已结束」卡片，用主页左下角活动 logo 当锚
    ds_ev = eventnav.ENTRIES['DS']
    assert ds_ev.get('closed') and not ds_ev['zones'], ds_ev
    assert ds_ev['until'] == '2026-12-23', ds_ev['until']
    assert ds_ev['entry']['tpl'] == 'DS_card.png', ds_ev['entry']
    assert ds_ev['map']['tpl'] == 'DS_logo.png', ds_ev['map']
    assert set(ds_ev['tools']) == {'shop', 'reward'}, ds_ev['tools']
    for s in ([ds_ev['entry'], ds_ev['map']] + list(ds_ev['tools'].values())):
        p = eventnav._tpl_path(s['tpl'])
        assert p and os.path.isfile(p), s
    ok, why = eventnav.run(None, 'DS-5')
    assert not ok and '结束' in why, why
    # 活动结束后 OS 只留商店/奖励：分区关掉，入口改成点终端页那张卡片，
    # 并且用商店节点当「已经在地图上」的锚（省掉回主界面那一路）
    os_ev = eventnav.ENTRIES['OS']
    assert os_ev.get('closed') and not os_ev['zones'], os_ev
    assert set(os_ev['tools']) == {'shop', 'reward'}, os_ev['tools']
    assert os_ev['entry']['tpl'] == 'OS_card.png', os_ev['entry']
    assert os_ev['map']['tpl'] == os_ev['tools']['shop']['tpl'], os_ev['map']
    for s in ([os_ev['entry'], os_ev['claim'], os_ev['map']]
              + list(os_ev['tools'].values())):
        p = eventnav._tpl_path(s['tpl'])
        assert p and os.path.isfile(p), s
    # 活动结束后 TL 只留商店：分区关掉，别让导航到地图上才发现没按钮
    tl = eventnav.ENTRIES['TL']
    assert tl.get('closed') and not tl['zones'], tl
    assert set(tl['tools']) == {'shop'}, tl['tools']

    # ④ 当期活动先走 eventnav
    called = []
    old_run = eventnav.run
    eventnav.run = lambda touch, code, log=None: (
        called.append(code) or (True, 'ok'))
    try:
        ok, why = stagenav.goto_stage_list(object(), 'TL-EX-1', lambda *_: None)
    finally:
        eventnav.run = old_run
    assert ok and called == ['TL-EX-1'], (ok, called)

    # ⑤ 重挂前点结算页 → 回到关卡列表
    # 2026-11-22 用户补的口径：「在失败界面重新挂作业是不会成功的，需要在关卡
    # 菜单界面重挂」。所以这里桩「结算页判据」：第一帧认得出 → 必须点一下；
    # 点完不再是结算页且 probe 说是关卡列表 → 放行。真实的标题模板在 B56 ⑧
    # 用合成帧验，这里只验流程。
    taps = []

    class Touch:
        def __init__(self, *a, **kw):
            self.n = 0

        def ready(self):
            return True, 'ok'

        def shot(self):
            self.n += 1
            return b'frame%d' % self.n

        def tap(self, x, y):
            taps.append((x, y))
            return True

        def tap_px(self, x, y):
            taps.append((x, y))
            return True

        def back(self):
            return True

        def esc(self):
            return True

    class FakeTime:
        @staticmethod
        def sleep(_s):
            return None

        @staticmethod
        def time():
            return 0.0

    old = (stagenav.Touch, stagenav.probe, stagenav.probe_bytes,
           stagenav._moved, maaplan.time, pages.to_home)
    stagenav.Touch = Touch
    stagenav._moved = lambda a, b, thr=3.0: False      # 画面不动 = 点完了
    maaplan.time = FakeTime
    talk, naved = [], []
    old_nav = maaplan._navigate
    maaplan._navigate = lambda conn, st, log, client=None, **kw: (
        naved.append(st) or (True, 'ok'))
    try:
        stagenav.probe_bytes = lambda d: 'map'
        ok = maaplan._leave_result({'adb_path': 'adb', 'address': 'x'},
                                   {'clientType': 'Official'}, 'TL-EX-1',
                                   talk.append)
        assert ok, talk
        # 第一帧不判（结算页底部也暗，probe 会误判成地图），必须先点一下
        assert len(taps) == 1, taps
        assert taps[0] == maaplan._RESULT_TAP, (taps, maaplan._RESULT_TAP)
        assert any('已回到活动关卡界面' in x for x in talk), talk
        assert not naved, '已经在关卡列表就不该再导航'
        # 点完还不在关卡界面（例如停在主题页）：点满 3 次后回主页重新导航
        taps.clear()
        stagenav.probe_bytes = lambda d: 'theme'
        pages.to_home = lambda *a, **k: True
        ok2 = maaplan._leave_result({'adb_path': 'adb', 'address': 'x'},
                                    {'clientType': 'Official'}, 'TL-EX-1',
                                    talk.append)
        assert ok2 and naved == ['TL-EX-1'], (ok2, naved)
        assert len(taps) == 3, taps
        assert any('还不在活动关卡界面' in x for x in talk), talk
    finally:
        (stagenav.Touch, stagenav.probe, stagenav.probe_bytes,
         stagenav._moved, maaplan.time, pages.to_home) = old
        maaplan._navigate = old_nav

    # ⑥ 名单核对：用户点名之外的关剔掉，缺的要点名
    logs = []
    got = skills._tidy_stage_list(['SV-EX-1', 'SV-EX-2', 'SV-EX-7'],
                                 ['SV-EX-1', 'SV-EX-2'], logs.append)
    assert got == ['SV-EX-1', 'SV-EX-2'], got
    assert any('SV-EX-7' in x and '剔除' in x for x in logs), logs
    logs2 = []
    got2 = skills._tidy_stage_list(['SV-EX-1'], ['SV-EX-1', 'SV-EX-2'],
                                   logs2.append)
    assert got2 == ['SV-EX-1'], got2
    assert any('SV-EX-2' in x and '没在计划里' in x for x in logs2), logs2

def check_stage_infer(tmp):
    """B45：资源包缺分区（当期活动 EX/S）时的四件事

    2026-11-19 用户实测：「还是不会选突袭，说的和实际给我选择的关不一样」。
    查下来是三处连环：
      1) 资源包只有 TL-1~TL-10，没有 TL-S-4，于是搜索走「全文搜第一条的
         stage_name」兜底，把 TL-S-4 认成 act55side_s02 —— 挂 S-4 抄 S-2 的
         作业，突袭行也拿不到；
      2) 预检默认补前置，用户只点名 S-3/S-4，S-1、S-2 也被从头打一遍；
      3) 突袭作业判「缺干员」时程序默默降级成普通，用户看到的就是「不打突袭」。
    """
    sys.path.insert(0, os.path.join(REPO, 'backend'))
    from core import resources, stageplan, skills
    from core import copilot as cp

    # ① 代号推断：资源包里没有的分区按同活动基础关推 stageId
    assert resources.resolve('TL-1')['stages'], 'TL 基础关应该在资源包里'
    inf = resources.infer_stage('TL-S-4')
    assert inf and inf['stageId'] == 'act55side_s04', inf
    assert inf['raid'] is True and inf['difficulty'] == 'normal', inf
    assert resources.infer_stage('TL-EX-3')['stageId'] == 'act55side_ex03'
    assert resources.infer_stage('TL-MO-1')['stageId'] == 'act55side_mo01'
    assert resources.infer_stage('TL-1') is None, '基础关不瞎推'
    assert resources.infer_stage('胡言乱语') is None
    rep = resources.resolve('TL-S-4')
    assert rep['mode'] == 'stage' and rep['stages'][0]['code'] == 'TL-S-4', rep
    assert rep['stages'][0]['stageId'] == 'act55side_s04', rep

    # ② 预检认识推断出来的关：能算前置、能排序、默认不展开
    assert (stageplan.row_of('TL-S-4') or {}).get('stageId') == 'act55side_s04'
    assert stageplan.prereq_codes('TL-S-4') == [
        'TL-S-1', 'TL-S-2', 'TL-S-3', 'TL-S-4'], stageplan.prereq_codes('TL-S-4')
    assert [i['code'] for i in stageplan.expand(['TL-S-4'], with_prereq=False)] \
        == ['TL-S-4']
    assert [i['code'] for i in stageplan.expand(['TL-S-4'], with_prereq=True)] \
        == ['TL-S-1', 'TL-S-2', 'TL-S-3', 'TL-S-4']

    # ③ 名单核对：多出来的 S-5 剔掉，S-1~S-4（同分区前面的关）留着
    got = skills._tidy_stage_list(
        ['TL-S-1', 'TL-S-2', 'TL-S-3', 'TL-S-4', 'TL-S-5'],
        ['TL-S-3', 'TL-S-4'], lambda *_: None)
    assert got == ['TL-S-1', 'TL-S-2', 'TL-S-3', 'TL-S-4'], got

    # ④ 突袭作业判「缺干员」也照排突袭；补进来的前置关只打普通；@both 两条
    orig = cp.search

    def fake_search(code, snap=None, **kw):
        return {'mode': 'stage', 'stages': [
            {'stage': {'code': code, 'variant': 'normal'},
             'ops': [{'copilotId': 11, 'mode': 'ready', 'rating': 9, 'title': 'n'}]},
            {'stage': {'code': code, 'variant': 'raid'},
             'ops': [{'copilotId': 12, 'mode': 'blocked', 'missing': ['甲'],
                      'rating': 9, 'title': 'r'}]}]}
    cp.search = fake_search
    try:
        logs = []
        picks, pool = skills._select_ops(['TL-S-3'], '', logs.append, raid='raid')
        assert picks == [{'copilotId': 12, 'stageCode': 'TL-S-3',
                          'variant': 'raid'}], picks
        assert any('缺干员' in x for x in logs), logs

        picks, _ = skills._select_ops(['TL-S-1'], '', logs.append, raid='auto',
                                      prereq={'TL-S-1'})
        assert picks and picks[0]['variant'] == 'normal', picks
        assert any('补的前置关' in x for x in logs), logs

        picks, _ = skills._select_ops(['TL-S-3'], '', logs.append, raid='auto',
                                      wants={'TL-S-3': 'both'})
        assert [p['variant'] for p in picks] == ['normal', 'raid'], picks
        # 2026-12-10 用户口径：没明说难度时活动 EX / S 关默认排普通+突袭
        # （这两档突袭必打），用户明说「普通」才只排普通
        picks, _ = skills._select_ops(['TL-S-3'], '', logs.append, raid='auto')
        assert [p['variant'] for p in picks] == ['normal', 'raid'], picks
        picks, _ = skills._select_ops(['TL-S-3'], '', logs.append, raid='normal')
        assert [p['variant'] for p in picks] == ['normal'], picks

        # 这关压根没有突袭作业时才退回普通
        cp.search = lambda code, snap=None, **kw: {
            'mode': 'stage', 'stages': [
                {'stage': {'code': code, 'variant': 'normal'},
                 'ops': [{'copilotId': 21, 'mode': 'ready', 'rating': 9,
                          'title': 'n'}]}]}
        picks, _ = skills._select_ops(['TL-S-2'], '', logs.append, raid='auto')
        assert picks and picks[0]['variant'] == 'normal', picks
    finally:
        cp.search = orig

    # ⑤ 预检全判「缺干员」时不拒绝（缺人能借助战），判「练度不足」才拒绝
    orig_rev, orig_prep, orig_run, orig_acc = (
        stageplan.review, skills._prepare_ops,
        skills.maaplan.run_core, skills._account_file)
    orig_dir = skills._default_maa_dir
    try:
        skills._account_file = lambda n: 'x.json'
        skills._default_maa_dir = lambda: 'MAA'
        skills._prepare_ops = lambda *a, **k: ([], {}, [])
        skills.maaplan.run_core = lambda *a, **k: {
            'ok': True, 'stages_ok': [], 'stages_failed': [], 'swaps': []}

        def fake_review(stages, *a, **k):
            return {'plan': [{'code': 'TL-S-3', 'prereq': False,
                              'state': 'blocked', 'reason': '缺干员',
                              'notes': [], 'story': False, 'kind': 's'}],
                    'playable': [], 'ops': {}, 'notes': [],
                    'blocked': [{'code': 'TL-S-3', 'reason': '缺干员且借不到',
                                 'notes': []}],
                    'summary': 'x', 'requested': list(stages)}
        stageplan.review = fake_review
        res = skills.skill_fight({'stages': ['TL-S-3'], 'account': 'x'},
                                 lambda *_: None)
        assert res['ok'] and res['stages'] == ['TL-S-3'], res

        stageplan.review = lambda *a, **k: dict(
            fake_review(['TL-S-3']),
            blocked=[{'code': 'TL-S-3', 'reason': '练度不足', 'notes': []}])
        try:
            skills.skill_fight({'stages': ['TL-S-3'], 'account': 'x'},
                               lambda *_: None)
        except ValueError as e:
            assert '一关都打不了' in str(e), e
        else:
            raise AssertionError('练度不足也不该硬排')
    finally:
        (stageplan.review, skills._prepare_ops, skills.maaplan.run_core,
         skills._account_file) = (orig_rev, orig_prep, orig_run, orig_acc)
        skills._default_maa_dir = orig_dir


def check_maa_tool(tmp):
    """B46：MAA 小工具（牛杂）—— 战时新闻委员会 / 活动商店

    ① 两个入口模板都在包里，`tools` 结构合法（roi/tap/wait）
    ② `run_tool` 先到活动地图、再点入口节点，点位用的是 tools 里的配置
    ③ `maatools.resolve` 认中文名 / 别名 / 键
    ④ 活动商店黑名单**只能**挂在 `params.event_shop.blacklist`，且非空全字符串
       （挂错地方 / 空数组 = 静默买光无限池，这条是实测踩出来的）
    ⑤ 空黑名单直接报错，不给「悄悄买无限池」的机会
    ⑥ `skill_tool` 串起来：导航 → run_custom，卡住时把教程那句话带给用户
    """
    _reset_config(tmp)

    from core import eventnav, maaplan, maatools, skills

    # ① 模板 + 结构（2026-12-02 起 OS 只剩商店 / 活动奖励；小游戏随关卡关了）
    ent = eventnav.ENTRIES['OS']
    assert set(ent['tools']) == {'shop', 'reward'}, ent['tools']
    for k, v in ent['tools'].items():
        p = eventnav._tpl_path(v['tpl'])
        assert p and os.path.isfile(p), (k, v['tpl'])
        assert len(v['tap']) == 2 and len(v['roi']) == 4, (k, v)
    # 商店在左侧、奖励在左下，识别区域不能互相盖住（任一方向分开即可）
    a, b = ent['tools']['shop']['roi'], ent['tools']['reward']['roi']
    assert (a[0] + a[2] <= b[0] or b[0] + b[2] <= a[0]
            or a[1] + a[3] <= b[1] or b[1] + b[3] <= a[1]), (a, b)

    # ② run_tool：先到活动地图，再点入口
    calls = []

    class Shot:
        def __init__(self):
            self.n = 0

        def shot(self):
            self.n += 1
            return b'\x89PNG' + bytes([self.n]) * 8

    orig_map, orig_tap, orig_sleep = (eventnav._to_map, eventnav._tap,
                                      eventnav.time.sleep)
    eventnav._to_map = lambda touch, pre, e, log: (
        calls.append(('map', pre)) or (True, b'\x89PNG-0', '活动地图'))
    eventnav._tap = lambda touch, data, spec, log, what: (
        calls.append(('tap', what)) or True)
    eventnav.time.sleep = lambda *_: None
    try:
        ok, why = eventnav.run_tool(Shot(), 'shop', prefix='OS',
                                    log=lambda *_: None)
        assert ok and why, (ok, why)
        assert calls[0] == ('map', 'OS'), calls
        assert calls[1][0] == 'tap' and '观测站后勤处' in calls[1][1], calls
        # 小游戏入口随关卡一起关了：要明确说「没写这个入口」，而不是点到别处
        ok2, why2 = eventnav.run_tool(Shot(), 'minigame', prefix='OS',
                                      log=lambda *_: None)
        assert not ok2 and 'minigame' in why2, why2
        # 没配入口要说清楚，而不是默默点到别的地方
        ok3, why3 = eventnav.run_tool(Shot(), 'nope', log=lambda *_: None)
        assert not ok3 and 'nope' in why3, why3
    finally:
        eventnav._to_map, eventnav._tap = orig_map, orig_tap
        eventnav.time.sleep = orig_sleep

    # ③ 名字 → 键（2026-11-22：两个活动的小游戏是两条不同任务，泛称要配 prefix）
    assert maatools.resolve('战时新闻委员会')[0] == 'wartime_press'
    assert maatools.resolve('喀兰贸易技术研发部')[0] == 'os_rd'
    assert maatools.resolve('小游戏', prefix='OS')[0] == 'os_rd'
    assert maatools.resolve('小游戏', prefix='TL')[0] == 'wartime_press'
    assert maatools.resolve('活动商店')[0] == 'event_shop'
    assert maatools.resolve('shop')[0] == 'event_shop'
    # 「小游戏」不带活动 → 说不清是哪一个，必须让用户/助手补 prefix
    try:
        maatools.resolve('小游戏')
    except ValueError as e:
        assert '小游戏' in str(e) or '哪一个' in str(e), e
    else:
        raise AssertionError('泛称不带 prefix 该报错')
    # 两条 Custom 任务名不能写混（写错了 MAA 会当成不存在）
    assert maatools.TOOLS['os_rd']['task']['task_names'] == ['MiniGame@OS@Begin']
    assert maatools.TOOLS['wartime_press']['task']['task_names'] == \
        ['MiniGame@WartimePressCommittee@Begin']
    assert maatools.TOOLS['os_rd']['prefix'] == 'OS'
    try:
        maatools.resolve('抽卡')
    except ValueError:
        pass
    else:
        raise AssertionError('不认识的名字该报错')

    # ④ Custom 参数：黑名单的位置和类型
    p = maatools.build_params('wartime_press')
    assert p == {'task_names': ['MiniGame@WartimePressCommittee@Begin']}, p
    p = maatools.build_params('event_shop')
    assert p['task_names'] == ['SS@Store@Begin'], p
    bl = p['params']['event_shop']['blacklist']
    assert bl and all(isinstance(x, str) for x in bl), bl
    assert '龙门币' in bl and '数据增补条' in bl, bl
    # 顶层不许出现 blacklist（挂错位置会被 MaaCore 静默忽略）
    assert 'blacklist' not in p and 'params' in p, p
    # 自定义名单
    p2 = maatools.build_params('event_shop', ['固源岩'])
    assert p2['params']['event_shop']['blacklist'] == ['固源岩'], p2

    # ⑤ 空黑名单必须炸
    try:
        maatools.build_params('event_shop', [])
    except ValueError as e:
        assert '无限池' in str(e), e
    else:
        raise AssertionError('空黑名单会把无限池买掉，必须报错')

    # ⑥ skill_tool：导航 → run_custom（打桩，不连模拟器）
    seen = {}

    class Touch:
        def ready(self):
            return True, 'ok'

        def game_alive(self):
            return True

    orig_conn = maaplan._connection
    orig_run_custom = maaplan.run_custom
    orig_acc = skills._account_file
    orig_dir = skills._default_maa_dir
    orig_touch = skills.stagenav.Touch
    orig_run_tool = eventnav.run_tool
    try:
        skills._account_file = lambda n: 'x.json'
        skills._default_maa_dir = lambda: 'D:/fake-maa'
        skills.stagenav.Touch = lambda *a, **k: Touch()

        def fake_run_tool(t, tool, prefix=None, log=None):
            seen['nav'] = tool
            return True, '已进入'

        eventnav.run_tool = fake_run_tool
        maaplan._connection = lambda d, profile=None: {
            'adb_path': 'adb', 'address': '127.0.0.1:5555',
            'config': 'General', 'touch': 'MiniTouch', 'maa_dir': d}

        def fake_run_custom(spec, tid=None, timeout=None):
            seen['spec'] = spec
            seen['timeout'] = timeout
            return {'ok': False, 'stuck': 'idle', 'timed_out': False,
                    'tutorial': spec.get('tutorial') or '',
                    'error': ''}

        maaplan.run_custom = fake_run_custom
        logs = []
        r = skills.skill_tool({'name': 'wartime_press', 'account': 'x'},
                              logs.append)
        assert seen['nav'] == 'minigame', seen
        assert seen['spec']['task'] == {
            'task_names': ['MiniGame@WartimePressCommittee@Begin']}, seen['spec']
        assert seen['spec']['tutorial'], seen['spec']
        assert seen['timeout'] >= 600, seen['timeout']
        # 卡住时必须把「手动过教程」这句话带给用户
        assert not r['ok'] and r['stuck'] == 'idle', r
        assert '教程' in (r.get('hint') or ''), r
        assert any('教程' in m for m in logs), logs

        r2 = skills.skill_tool({'name': 'shop', 'account': 'x',
                                'blacklist': '龙门币,固源岩'}, logs.append)
        bl2 = seen['spec']['task']['params']['event_shop']['blacklist']
        assert bl2 == ['龙门币', '固源岩'], bl2
        assert r2['tool'] == 'event_shop', r2
    finally:
        maaplan._connection = orig_conn
        maaplan.run_custom = orig_run_custom
        skills._account_file = orig_acc
        skills._default_maa_dir = orig_dir
        skills.stagenav.Touch = orig_touch
        eventnav.run_tool = orig_run_tool


# ---------------------------------------------------------------- B47 卫戍协议
def check_garrison(tmp):
    """B47：卫戍协议速刷（核心检测 / MAA 连接默认值 / 选项清洗 / 空环境口径）

    不起 Node、不碰真核心：宿主懒启动只在 node+核心齐备时发生，隔离根里
    没有核心，status() 必须优雅返回「缺核心」而不是 500。CI 里没有 Node
    也一样过（nodeOk=False 直接短路）。
    """
    sys.path.insert(0, os.path.join(REPO, 'backend'))
    from core import api, garrison, settings

    _reset_config(tmp)

    # 1) 宿主脚本随包分发（resources/ 会被 build.py 择优打包）
    assert os.path.isfile(garrison.HOST_JS), garrison.HOST_JS

    # 2) 核心检测：settings 优先，其次 <运行根>/garrison 约定位置；都没有 = ''
    assert garrison.core_dir() == ''
    conv = os.path.join(settings.project_root(), 'garrison', 'core')
    os.makedirs(conv, exist_ok=True)
    open(os.path.join(conv, 'service.mjs'), 'w', encoding='utf-8').close()
    assert os.path.normcase(garrison.core_dir()) == os.path.normcase(conv)
    manual = os.path.join(tmp, 'my-core')
    os.makedirs(manual, exist_ok=True)
    open(os.path.join(manual, 'service.mjs'), 'w', encoding='utf-8').close()
    settings.save({'garrisonCoreDir': manual})
    assert os.path.normcase(garrison.core_dir()) == os.path.normcase(manual)
    settings.save({'garrisonCoreDir': ''})
    # 检测断言完就把假核心删掉：不然下面 status() 会拿假 service.mjs
    # 真去拉一个宿主进程（有 Node 的机器上白等 45 秒握手超时）
    shutil.rmtree(os.path.join(settings.project_root(), 'garrison'), ignore_errors=True)
    shutil.rmtree(manual, ignore_errors=True)
    assert garrison.core_dir() == ''

    # 3) 默认值从账号绑定的 MAA 配置抄：MuMu → mumu+快速截图（Extras）
    maa_dir = os.path.join(tmp, 'maa')
    os.makedirs(os.path.join(maa_dir, 'config'), exist_ok=True)
    def _write_maa(kind, addr, adb=''):
        with open(os.path.join(maa_dir, 'config', 'gui.new.json'), 'w',
                  encoding='utf-8') as f:
            json.dump({'Current': 'P1', 'Configurations': {'P1': {'Gui': {
                'ConnectSettings': {'Config': kind, 'Address': addr,
                                    'AdbPath': adb}}}}}, f)
    acc = os.path.join(tmp, 'config', 'g-acc.json')
    with open(acc, 'w', encoding='utf-8') as f:
        json.dump({'account': {'uid': '7', 'game': 'arknights'},
                   'maa': {'dir': maa_dir}}, f, ensure_ascii=False)

    _write_maa('MuMuEmulator12', '127.0.0.1:16416', r'C:\MuMu\adb.exe')
    o, src = garrison.defaults('g-acc.json')
    assert o == {'device': 'mumu', 'mode': 'quick', 'goal': 'medal', 'level': 1,
                 'medalWins': 3,
                 'adbAddress': '127.0.0.1:16416', 'adbPath': r'C:\MuMu\adb.exe',
                 'screenshotMethod': 'fast', 'pcUiScale': 90}, o
    assert src['kind'] == 'MuMuEmulator12' and src['profile'] == 'P1', src

    _write_maa('LDPlayer', 'emulator-5554')
    o, _src = garrison.defaults('g-acc.json')
    assert o['device'] == 'ldplayer' and o['screenshotMethod'] == 'auto', o
    _write_maa('PC', '')
    o, _src = garrison.defaults('g-acc.json')
    assert o['device'] == 'pc' and o['adbAddress'] == '127.0.0.1:16384', o
    # 没绑 MAA / 配置读不到：兜底值不炸
    o, src = garrison.defaults('ghost.json')
    assert o['device'] == 'mumu' and o['mode'] == 'quick', o
    assert src['kind'] == '' and src['maaDir'] == '', src

    # 4) sanitize：越界值全部收进合法枚举/范围
    bad = garrison.sanitize({'device': 'hack', 'mode': 'zzz', 'medalWins': '6',
                             'screenshotMethod': 'x',
                             'adbAddress': '  ', 'pcUiScale': '120'})
    assert bad == {'device': 'mumu', 'mode': 'quick', 'goal': 'medal', 'level': 1,
                   'medalWins': 6,
                   'adbAddress': '127.0.0.1:16384',
                   'adbPath': '', 'screenshotMethod': 'auto',
                   'pcUiScale': 90}, bad
    # 模拟模式/规程等级（v1.1.10 起：策略徽章固定等级 1，叠层任务 1/5/12，
    # 阿戈尔组 task-2 没有极速与等级 1，统一落到标准·等级 5）
    s = garrison.sanitize({'goal': 'medal', 'mode': 'standard', 'level': 12})
    assert s['mode'] == 'standard' and s['level'] == 1, s
    s = garrison.sanitize({'goal': 'task-3', 'mode': 'standard', 'level': 12})
    assert s['mode'] == 'standard' and s['level'] == 12, s
    s = garrison.sanitize({'goal': 'task-3', 'mode': 'quick', 'level': 5})
    assert s['mode'] == 'quick' and s['level'] == 5, s     # 叠层也能跑极速
    s = garrison.sanitize({'goal': 'task-2', 'mode': 'quick', 'level': 1})
    assert s['mode'] == 'standard' and s['level'] == 5, s
    s = garrison.sanitize({'goal': 'task-2', 'level': 12})
    assert s['mode'] == 'standard' and s['level'] == 12, s
    s = garrison.sanitize({'goal': 'task-1', 'level': '7'})
    assert s['level'] == 1, s
    # goal 白名单：非法值回 medal，合法叠层目标透传
    ok_goal = garrison.sanitize({'goal': 'task-3', 'device': 'mumu'})
    assert ok_goal['goal'] == 'task-3', ok_goal
    bad_goal = garrison.sanitize({'goal': 'hack'})
    assert bad_goal['goal'] == 'medal', bad_goal

    # 5) 空环境 status：缺核心 → ready=False + needsDownload + 下载状态机初值；
    #    路由也挂上了
    st = api.api_garrison_status({'file': 'g-acc.json'}, {})
    assert st['coreOk'] is False and st['ready'] is False and not st['running'], st
    assert st['needsDownload'] is True, st
    assert st['download']['stage'] == 'idle', st
    assert st['defaults']['adbAddress'] == '127.0.0.1:16384', st   # core 被清掉不影响默认值
    for path in ('/api/garrison/status', '/api/garrison/download/start',
                 '/api/garrison/test', '/api/garrison/start',
                 '/api/garrison/resume', '/api/garrison/stop'):
        assert path in api.ROUTES, path

    # 6) 没宿主时的 stop：人话报错；stop_all：空列表不炸
    try:
        garrison.stop('g-acc.json')
        raise AssertionError('没任务却停成功了')
    except (ValueError, RuntimeError) as e:
        assert '没有' in str(e), e
    assert garrison.stop_all() == []

    # 7) 下载引擎（不起网络）：回退候选常在、坏 URL 报错、坏包拒收、
    #    前置校验不过拒装（不伤旧版）、已装短路
    import zipfile
    from core import garrisondl
    cands = garrisondl.candidates()
    assert cands and cands[-1]['version'] == garrisondl.FALLBACK['version'], cands
    assert garrisondl.FALLBACK['sha256'] and garrisondl.FALLBACK['bytes'] > 0
    try:
        garrisondl._download('http://127.0.0.1:1/nonexistent.hbext',
                             os.path.join(tmp, 'x.hbext'), attempts=1, timeout=10)
        raise AssertionError('坏 URL 居然下载成功了')
    except RuntimeError as e:
        assert '下载失败' in str(e), e

    dl_tmp = os.path.join(tmp, 'dl-unit')
    os.makedirs(dl_tmp, exist_ok=True)
    bad_zip = os.path.join(dl_tmp, 'bad.hbext')
    with zipfile.ZipFile(bad_zip, 'w') as z:
        z.writestr('core/service.mjs', 'TINY')       # 无清单 → 体量下限拒收
        z.writestr('README.md', 'x')
    try:
        garrisondl._install(bad_zip, '1.2.0')
        raise AssertionError('坏包居然装上了')
    except RuntimeError as e:
        assert '体量异常' in str(e), e

    import hashlib as _hl
    gate_zip = os.path.join(dl_tmp, 'gate.hbext')
    entries = {}
    with zipfile.ZipFile(gate_zip, 'w') as z:
        for i in range(120):
            z.writestr('core/data/f%d.json' % i, 'x' * 100000)
        z.writestr('core/service.mjs', 'S' * 100000)
        z.writestr('README.md', 'no license statement here')
    with zipfile.ZipFile(gate_zip) as z:
        for n in z.namelist():
            if not n.endswith('/'):
                entries[n] = {'relativePath': n, 'bytes': z.getinfo(n).file_size,
                              'sha256': _hl.sha256(z.read(n)).hexdigest()}
    try:
        garrisondl._install(gate_zip, '1.2.0', manifest=list(entries.values()))
        raise AssertionError('前置校验没拦住')
    except garrisondl.NeedConfirmError:
        pass
    assert not os.path.exists(os.path.join(garrisondl.garrison_dir(),
                                           'medal-farm-v1.2.0')), '拒装后不能留目录'

    # 已装短路：start() 直接 done，不起线程不下载（用 core_dir 断言即可，
    # 别走 api_garrison_status——coreOk+nodeOk 会真去拉宿主进程）
    pkg = garrisondl.garrison_dir()
    for v in ('1.1.4', '1.1.5'):
        d = os.path.join(pkg, 'medal-farm-v%s' % v, 'core')
        os.makedirs(d, exist_ok=True)
        open(os.path.join(d, 'service.mjs'), 'w').close()
    _real_cands8 = garrisondl.candidates
    garrisondl.candidates = lambda: [
        {'version': '1.1.4', 'url': 'x', 'sha256': None, 'bytes': None,
         'files': None, 'source': 'test'}]
    try:
        snap = garrisondl.start()
        assert snap['stage'] == 'done', snap
    finally:
        garrisondl.candidates = _real_cands8
    # 版本号不能写死：下载器按小黑盒记录装的是上游最新版（v1.1.5），探测必须
    # 扫 medal-farm-v* 取最高版本——旧版只认 v1.1.4，装好新版却报「没核心」，
    # 前端于「已下载 + 仍要下载」之间无限重试，一直停在「核心就绪，正在启动…」
    assert os.path.normcase(garrison.core_dir()) == os.path.normcase(
        os.path.join(pkg, 'medal-farm-v1.1.5', 'core')), garrison.core_dir()
    shutil.rmtree(pkg, ignore_errors=True)

    # 装好了却仍找不到核心：状态机要把矛盾摆到明面（error），不能把前端
    # 留在「核心就绪，正在启动…」的死循环里
    saved_dl = garrisondl.state()
    garrisondl._DL.update({'stage': 'done', 'version': '1.1.9', 'error': ''})
    try:
        st = garrison.status('g-acc.json')
        assert st['needsDownload'] is True, st
        assert st['download']['stage'] == 'error', st
        assert '1.1.9' in (st['download'].get('error') or ''), st
    finally:
        garrisondl._DL.update(saved_dl)

    # 8) 核心文本补丁：规则随包分发、能打上、幂等、脱靶不动文件
    #    （核心 service.mjs 是第三方混淆包：认不出「确认准备就绪吗」弹窗、
    #     免费领取对短名/拉丁名的核对零容错——补丁只做纯文本替换，不改其它逻辑）
    assert os.path.isfile(garrison.PATCH_FILE), garrison.PATCH_FILE
    rules = garrison._patch_rules()
    assert rules and all(r.get('find') and r.get('replace') for r in rules), rules
    fake_core = os.path.join(tmp, 'patch-core')
    os.makedirs(fake_core, exist_ok=True)
    svc = os.path.join(fake_core, 'service.mjs')
    with open(svc, 'w', encoding='utf-8') as f:
        f.write('x=1;' + ''.join(r['find'] for r in rules) + ';y=2;')
    got = garrison.apply_core_patches(fake_core)
    assert got['applied'] == len(rules) and not got['miss'], got
    with open(svc, encoding='utf-8') as f:
        body = f.read()
    for r in rules:
        assert r['replace'] in body and r['find'] not in body, r['id']
    assert os.path.isfile(svc + '.orig'), '打补丁前必须先留 .orig 备份'
    again = garrison.apply_core_patches(fake_core)   # 幂等：第二次不重复替换
    assert again['applied'] == 0 and again['skipped'] == len(rules), again
    with open(svc, 'w', encoding='utf-8') as f:
        f.write('untouched core')                    # 核心换写法：find 找不到
    miss = garrison.apply_core_patches(fake_core)
    assert miss['applied'] == 0 and miss['miss'] == len(rules), miss
    with open(svc, encoding='utf-8') as f:
        assert f.read() == 'untouched core', '脱靶时一个字节都不能动'

    # 9) 速刷选项按账号持久化：save_opts 只存差异键、defaults 生效 overlay、
    #    改回默认自动剔除——用户「调的档位重启全回默认」的病根
    assert '/api/garrison/opts' in api.ROUTES
    _write_maa('MuMuEmulator12', '127.0.0.1:16416')
    r = garrison.save_opts('g-acc.json', {'goal': 'task-3', 'mode': 'standard',
                                          'level': 5, 'medalWins': 6})
    assert set(r['saved']) == {'goal', 'mode', 'level', 'medalWins'}, r['saved']
    with open(acc, encoding='utf-8') as f:
        snap = json.load(f)
    assert snap['garrisonOpts'] == r['saved'], snap.get('garrisonOpts')
    # 重启语义：重新读账号（defaults）就能拿回用户改动，未改的键跟随 MAA
    d2, _src = garrison.defaults('g-acc.json')
    assert (d2['goal'] == 'task-3' and d2['mode'] == 'standard'
            and d2['level'] == 5 and d2['medalWins'] == 6), d2
    assert d2['device'] == 'mumu' and d2['screenshotMethod'] == 'fast'
    assert d2['adbAddress'] == '127.0.0.1:16416', d2
    # 改回默认值的键自动剔除
    r = garrison.save_opts('g-acc.json', {'goal': 'medal', 'mode': 'quick',
                                          'level': 1, 'medalWins': 6})
    assert set(r['saved']) == {'medalWins'}, r['saved']
    assert '/api/garrison/opts' in api.ROUTES

    # 10) 保持最新：_pick_candidate 选「适配表内且比已装新」的目标——
    #     记录只有表外新版（1.1.6）时回退表内最新（1.1.5）；start 短路/升级
    #     路径；表外版本零字节下载（monkeypatch candidates 做全链隔离）
    real_cands = garrisondl.candidates
    real_records = garrisondl.record_candidates
    try:
        # 隔离重置：前面各节可能留下了 _DL 状态/_RUNNING 标志
        with garrisondl._LOCK:
            garrisondl._RUNNING[0] = False
            garrisondl._DL.update(stage='idle', done=0, total=0, files=0,
                                  filesTotal=0, source='', version='', error='',
                                  startedAt=None, endedAt=None)
        adapted = garrisondl._adapted_versions()
        assert adapted and '1.1.4' in adapted and '1.1.5' in adapted
        assert '1.1.7' in adapted and '1.1.11' in adapted, adapted
        assert garrisondl._is_adapted('1.1.11') and not garrisondl._is_adapted('1.1.6')

        # 已最新（候选=已装）→ start() 短路 done，不起线程
        old_svc = os.path.join(garrisondl.garrison_dir(), 'medal-farm-v1.1.4', 'core')
        os.makedirs(old_svc)
        open(os.path.join(old_svc, 'service.mjs'), 'w').close()
        garrisondl.candidates = lambda: [
            {'version': '1.1.4', 'url': 'x', 'sha256': None, 'bytes': None,
             'files': None, 'source': '小黑盒扩展记录'}]
        snap = garrisondl.start()
        assert snap['stage'] == 'done', snap

        # 有可升目标（1.1.5，URL 不可达）→ 升级链走完报错；不落盘、旧版保留
        garrisondl.candidates = lambda: [
            {'version': '1.1.5',
             'url': 'http://127.0.0.1:1/nonexistent-1.1.5.hbext',
             'sha256': None, 'bytes': None, 'files': None, 'source': '小黑盒扩展记录'}]
        snap = garrisondl.start()
        assert snap['stage'] != 'done', snap
        for _ in range(150):   # 3 次重试 ×(1.5+3)s 退避，留足余量
            if garrisondl.state()['stage'] == 'error':
                break
            time.sleep(0.3)
        st = garrisondl.state()
        assert st['stage'] == 'error' and '1.1.5' in (st['error'] or ''), st
        assert not os.path.exists(os.path.join(garrisondl.garrison_dir(),
                                               'medal-farm-v1.1.5')), '失败版本不能落盘'
        assert os.path.isfile(os.path.join(old_svc, 'service.mjs')), '旧版必须原样保留'

        # _pick_candidate（真实直链链）：记录只有表外 1.1.6 → 选表内最新 1.1.11
        garrisondl.candidates = real_cands
        garrisondl.record_candidates = lambda: [
            {'version': '1.1.6', 'url': 'x', 'sha256': None, 'bytes': None,
             'files': None, 'source': '小黑盒扩展记录'}]
        assert garrisondl._pick_candidate('1.1.4')['version'] == '1.1.11', '表外新版应回退表内最新'
        assert garrisondl._pick_candidate('')['version'] == '1.1.11'
        assert garrisondl._pick_candidate('1.1.7')['version'] == '1.1.11'
        assert garrisondl._pick_candidate('1.1.11') is None
        # check_update：候选只剩表外新版（连直链一起屏蔽）→ 不起线程零流量；
        # （真实链路里记录 1.1.6 + 已装 1.1.4 会经直链升 1.1.11——上面
        #   _pick_candidate 断言已覆盖该选版，这里不再真下载）
        garrisondl.candidates = lambda: [
            {'version': '1.1.6', 'url': 'x', 'sha256': None, 'bytes': None,
             'files': None, 'source': '小黑盒扩展记录'}]
        with garrisondl._LOCK:
            garrisondl._DL['stage'] = 'done'
        garrisondl.check_update()
        time.sleep(1.5)
        assert not garrisondl._RUNNING[0], '表外版本不应起下载线程'

        # 全新安装且候选只剩表外版本（连直链一起屏蔽）：零字节下载直接报无源
        shutil.rmtree(garrisondl.garrison_dir(), ignore_errors=True)
        with garrisondl._LOCK:
            garrisondl._DL.update(stage='idle', done=0, total=0)
        garrisondl.candidates = lambda: [
            {'version': '1.1.6', 'url': 'x', 'sha256': None, 'bytes': None,
             'files': None, 'source': '小黑盒扩展记录'}]
        garrisondl.start()
        for _ in range(20):
            if garrisondl.state()['stage'] == 'error':
                break
            time.sleep(0.3)
        st = garrisondl.state()
        assert st['stage'] == 'error' and '1.1.6' not in (st['error'] or ''), st
        assert st['error'].startswith('所有下载源都失败了'), st['error'][:30]
        assert st['done'] == 0, '表外版本一个字节都不该下载'
    finally:
        garrisondl.candidates = real_cands
        garrisondl.record_candidates = real_records
        shutil.rmtree(garrisondl.garrison_dir(), ignore_errors=True)


def check_scheduler(tmp):
    """定时任务（设置 → 定时任务）：清洗 / 下次运行 / 链式串接 / 参数解析

    只测纯逻辑，不起线程、不真跑程序：冒烟进程里挂一个常驻调度线程会在
    后面的用例中间随机拉起进程，难查。真正执行由用户在界面上验。
    """
    import datetime
    from core import scheduler

    _reset_config(tmp)
    scheduler._cache = None
    scheduler._fired.clear()

    # 1) 保存清洗：时间补零、星期去重排序、坏值回落、未知字段丢掉
    cfg = scheduler.save({'conflict': 'skip', 'onChainFail': 'stop', 'tasks': [
        {'name': ' 早上 ', 'mode': 'time', 'time': '8:5',
         'weekdays': [7, 3, 3, 9, 'x', True, 1], 'program': 'C:/x/a.exe',
         'args': '  --a 1  ', 'timeout': -5, 'notify': 1, 'evil': 'x'},
        {'name': '', 'mode': 'weird'},
        {'name': '链', 'mode': 'chain', 'program': 'b.exe'},
    ]})
    assert cfg['conflict'] == 'skip' and cfg['onChainFail'] == 'stop'
    t0, t1, t2 = cfg['tasks']
    assert t0['time'] == '08:05', t0['time']
    assert t0['weekdays'] == [1, 3, 7], t0['weekdays']
    assert t0['args'] == '--a 1' and t0['timeout'] == 0 and t0['notify'] is True
    assert 'evil' not in t0
    assert t1['name'] == '未命名任务' and t1['mode'] == 'time'
    assert t2['mode'] == 'chain' and t2['enabled'] is True
    assert len({t['id'] for t in cfg['tasks']}) == 3

    # 2) 落盘读回（清缓存＝模拟重启）
    scheduler._cache = None
    again = scheduler.load()
    assert [t['name'] for t in again['tasks']] == ['早上', '未命名任务', '链']
    assert os.path.isfile(scheduler._path())

    # 3) 时间点只认当前分钟，不回看上一分钟（关着的时候错过的点不补跑）
    mon = datetime.datetime(2026, 11, 23, 8, 5, 20)      # 周一
    assert scheduler._due_slot(t0, mon.timestamp()) == '2026-11-23 08:05'
    assert scheduler._due_slot(t0, mon.replace(minute=6).timestamp()) == ''
    tue = mon.replace(day=24)                            # 周二不在 [1,3,7]
    assert scheduler._due_slot(t0, tue.timestamp()) == ''
    assert scheduler.next_run_ts(t0, mon.replace(minute=4).timestamp()) == \
        int(mon.replace(second=0, microsecond=0).timestamp())
    nxt = scheduler.next_run_ts(t0, mon.replace(minute=6).timestamp())
    assert datetime.datetime.fromtimestamp(nxt).strftime('%Y-%m-%d %H:%M') == \
        '2026-11-25 08:05', datetime.datetime.fromtimestamp(nxt)

    # 4) 链式串接：中间夹一条 time 任务就断链
    assert scheduler._chain_after(t0, cfg['tasks']) == []

    cfg2 = scheduler.save({'tasks': [
        {'name': 'A', 'mode': 'time', 'time': '07:00', 'program': 'a.exe'},
        {'name': 'B', 'mode': 'chain', 'program': 'b.exe'},
        {'name': 'C', 'mode': 'chain', 'program': 'c.exe', 'enabled': False},
        {'name': 'D', 'mode': 'chain', 'program': 'd.exe'},
        {'name': 'E', 'mode': 'time', 'time': '09:00', 'program': 'e.exe'},
    ]})
    names = [t['name'] for t in scheduler._chain_after(cfg2['tasks'][0], cfg2['tasks'])]
    assert names == ['B', 'D'], names       # 停用的 C 跳过，D 还在链上

    # 5) 参数解析：引号里的空格不能拆开
    assert scheduler._split_args('--a "b c"') == ['--a', 'b c']
    assert scheduler._split_args('') == []

    # 6) 程序存在性 / 批处理走 cmd
    try:
        scheduler._argv({'program': '', 'args': ''})
        assert False, '没填程序不该通过'
    except ValueError:
        pass
    bat = os.path.join(tmp, 'demo.bat')
    with open(bat, 'w', encoding='utf-8') as f:
        f.write('@echo off\n')
    argv = scheduler._argv({'program': bat, 'args': '--x 1'})
    assert argv[1:3] == ['/d', '/c'], argv
    assert argv[3].endswith('demo.bat --x 1'), argv

    # 7) status 形状：界面依赖 nextRun / running / log
    st = scheduler.status()
    assert st['ok'] and st['running'] is None
    assert st['conflict'] in scheduler.CONFLICTS
    assert all('nextRun' in t and 'index' in t for t in st['tasks'])
    assert isinstance(st['log'], list) and isinstance(st['seq'], int)


def check_schedule_presets(tmp):
    """B59 定时任务预设：预设表 / 找程序 / 缺路径按预设兜底 / 脱敏守卫

    定时任务只干「到点启动一个程序」，程序从预设里挑：本程序自己、MAA 官方
    客户端，以及常见其它游戏的自动化工具。预设只说「先试哪几个 exe 名」和
    默认参数，路径一律现场探测 + 允许手改——所以这里钉四件事：

    ① 探测优先看设置里的 MAA 目录，不靠扫盘运气；
    ② 任务没填 program 时，运行时按预设再找一次（换机器/挪目录不用改任务）；
    ③ 用户手填的值绝不被预设覆盖；
    ④ 代码 / 文档 / 用例里不留三方项目名、真实昵称、本人机器路径。
    """
    sys.path.insert(0, os.path.join(REPO, 'backend'))
    from core import scheduler, settings

    _reset_config(tmp)
    scheduler._cache = None
    scheduler._preset_cache[:] = [None, None]
    scheduler._scan_cache.clear()

    # 1) 预设表：自定义打头，本体 / MAA / 其它游戏都在
    ids = [p['id'] for p in scheduler.presets()]
    assert ids[0] == 'custom' and ids[1] == 'self', ids
    for want in ('maa', 'bettergi', 'onedragon', 'okww', 'maaend', 'm9a', 'mfaa'):
        assert want in ids, ids
    assert all(p['name'] for p in scheduler.presets())
    assert scheduler.preset_id('MAA') == 'maa', '预设 id 大小写不敏感'
    assert scheduler.preset_id('不存在') == 'custom', '乱填的预设回落自定义'

    # 2) 自定义预设不许「猜」：没填程序就是要报错
    try:
        scheduler._argv({'program': '', 'args': '', 'preset': 'custom'})
        assert False, '自定义预设没填程序不该通过'
    except ValueError:
        pass

    # 3) MAA 预设按设置里的 MAA 目录找
    maa_dir = os.path.join(tmp, 'MAA-test')
    os.makedirs(maa_dir)
    open(os.path.join(maa_dir, 'MAA.exe'), 'w').close()
    settings.save({'maaDir': maa_dir, 'maaDirs': [maa_dir]})
    scheduler._scan_cache.clear()
    hit = scheduler.detect('maa')
    want = os.path.normcase(os.path.join(maa_dir, 'MAA.exe'))
    assert os.path.normcase(hit) == want, hit
    # 任务里没填 program：运行时按预设再找一次
    argv = scheduler._argv({'program': '', 'args': '', 'preset': 'maa'})
    assert os.path.normcase(argv[0]) == want, argv

    # 4) 其它游戏按 exe 名找：只扫给定目录（不真的扫全盘）
    games = os.path.join(tmp, 'games')
    os.makedirs(os.path.join(games, 'BetterGI', 'bin'))
    exe = os.path.join(games, 'BetterGI', 'bin', 'BetterGI.exe')
    open(exe, 'w').close()
    assert os.path.normcase(scheduler._scan_exe(('BetterGI.exe',), roots=[games])) == \
        os.path.normcase(exe)
    assert scheduler._scan_exe(('Nope.exe',), roots=[games]) == ''
    assert scheduler._scan_exe((), roots=[games]) == '', '没有 exe 名就什么都别扫'

    # 5) 本体：本进程的 python（源码）或 exe（打包）
    d = scheduler.fill('self')
    assert d['id'] == 'self' and d['program'] == sys.executable, d
    if not settings.FROZEN:
        assert 'main.py' in d['args'], d
    keep = scheduler.resolve({'preset': 'self', 'program': 'C:/mine/x.exe', 'args': '--a'})
    assert keep['program'] == 'C:/mine/x.exe' and keep['args'] == '--a', keep

    # 6) 自己的预设：config/schedule-presets.json，同 id 覆盖内置那条
    with open(os.path.join(tmp, 'config', 'schedule-presets.json'), 'w',
              encoding='utf-8') as f:
        json.dump([{'id': 'mygame', 'name': '我的游戏', 'exes': ['my.exe'], 'args': '--x'},
                   {'id': 'maa', 'name': 'MAA（我改的）'}], f, ensure_ascii=False)
    scheduler._preset_cache[:] = [None, None]
    ps = {p['id']: p for p in scheduler.presets()}
    assert ps['mygame']['name'] == '我的游戏' and ps['mygame']['builtin'] is False, ps.keys()
    assert ps['maa']['name'] == 'MAA（我改的）', ps['maa']
    assert ps['maa']['exes'] == (), '覆盖时不写 exes 就别把内置的 exe 名带回来'

    # 7) 保存清洗：认识的预设留着，乱填的回落自定义，老配置没这字段也不报错
    cfg = scheduler.save({'tasks': [
        {'name': 'A', 'program': 'a.exe', 'preset': 'maa'},
        {'name': 'B', 'program': 'b.exe', 'preset': '乱写'},
        {'name': 'C', 'program': 'c.exe'},
    ]})
    assert [t['preset'] for t in cfg['tasks']] == ['maa', 'custom', 'custom']

    # 8) 脱敏守卫：三方项目名 / 真实昵称 / 本人机器路径都不许往回长
    #    关键词拆开写——本文件也在扫描范围里，整词写进来就成了「自己漏自己」
    bad = ('三月' + '七', '小卡拉' + '帕鲁灰', '灰' + 'bao', '2.' + 'game',
           '小卡' + '.json')
    leaks = []
    for part in ('backend', 'frontend', 'docs', 'tools'):
        for dirpath, dirs, files in os.walk(os.path.join(REPO, part)):
            dirs[:] = [x for x in dirs if x != '__pycache__']
            for fn in files:
                if not fn.lower().endswith(('.py', '.js', '.md', '.css', '.html', '.json')):
                    continue
                path = os.path.join(dirpath, fn)
                try:
                    txt = open(path, encoding='utf-8').read()
                except Exception:
                    continue
                for word in bad:
                    if word in txt:
                        leaks.append('%s: %s' % (os.path.relpath(path, REPO), word))
    assert not leaks, leaks


# ---------------------------------------------------------------- 入口


def check_emu_binding(tmp):
    """B60 实例绑定与渠道：地址钉在账号上 / 钉死的不许换台 / b 服按 Bilibili 连

    2026-11-23 用户报两件事：①「明明指定 5554 挂活动，却会影响 5556 那台」；
    ②「启动账号不看 b 服还是官服」。根因各一个：

    - 「地址对不上就挑一台在线的顶上」——档案里写着过期的 5554、实际开着
      5556 时，程序悄悄改连 5556。现在钉死的地址不在线就停手。
    - ``ConnectSettings.Config`` 是**模拟器类型**（LDPlayer），被当成
      ``AsstConnect`` 的客户端类型传下去，MaaCore 按官服兜底，b 服账号就按
      官服包启动。现在客户端类型只认账号渠道。
    """
    _reset_config(tmp)
    import json
    from core import acctbind, api, envcheck, maaplan, settings, skills

    # ---- ① 客户端类型：档案里的 Config(LDPlayer) 只当**连接配置名** ----
    # 2026-11-23 修：AsstConnect 第 4 个参数是连接配置名（General/LDPlayer…），
    # 客户端类型只能进任务参数（StartUp.client_type）。以前把客户端类型塞进
    # AsstConnect，asst.log 每次都留一行 `config Official not found`。
    old_conn = maaplan._connection
    maaplan._connection = lambda d, p=None: {
        'adb_path': 'adb', 'address': 'emulator-5554', 'emu_kind': 'LDPlayer',
        'config': 'LDPlayer', 'touch': 'MiniTouch', 'maa_dir': d}
    try:
        c = maaplan._conn_for({'maaDir': r'D://M', 'profile': 'moren',
                               'clientType': 'Bilibili'})
        assert c['config'] == 'LDPlayer', c
        assert c['client'] == 'Bilibili' and c['emu_kind'] == 'LDPlayer', c
        c2 = maaplan._conn_for({'maaDir': r'D://M', 'clientType': 'Official',
                                'adbAddress': 'emulator-5556'})
        assert c2['address'] == 'emulator-5556' and c2['config'] == 'LDPlayer', c2
        c3 = maaplan._conn_for({'maaDir': r'D://M'})   # 档案没写连接配置 → General
        assert c3['config'] == 'LDPlayer' and c3['client'] == 'Official', c3
        assert maaplan._client_cn(c) == 'b服', maaplan._client_cn(c)
    finally:
        maaplan._connection = old_conn

    # ---- ② 地址格式：写歪了当场拦，别等到连不上 ----
    assert acctbind.check_addr('emulator-5556') == ('emulator-5556', '')
    assert acctbind.check_addr('127.0.0.1:16384')[0] == '127.0.0.1:16384'
    assert acctbind.check_addr('')[0] == ''
    bad_addr = acctbind.check_addr('5556')
    assert bad_addr[0] == '' and 'emulator-5554' in bad_addr[1], bad_addr

    # ---- ③ 绑定落盘 → 所有入口都读同一份 ----
    file = '测试号 bilibili服.json'
    with io.open(os.path.join(settings.CONFIG_DIR, file), 'w',
                 encoding='utf-8', newline='') as f:
        json.dump({'account': {'uid': '1', 'nickName': '测试号',
                               'channelName': 'bilibili服'}, 'maa': {}},
                  f, ensure_ascii=False)
    r = api.api_account_maa({}, {'file': file,
                                 'patch': {'adbAddress': 'emulator-5556'}})
    assert r['maa']['adbAddress'] == 'emulator-5556', r
    assert acctbind.addr_of(file) == 'emulator-5556'
    skills._ADDR.map = {}
    try:
        assert skills._addr_of(file) == 'emulator-5556'
        # 本次点名优先于绑定（临时换一次不用改设置）
        skills._ADDR.map = {file: 'emulator-5554'}
        assert skills._addr_of(file) == 'emulator-5554'
        assert skills._strict_addr(file) is True
    finally:
        skills._ADDR.map = {}
    try:
        api.api_account_maa({}, {'file': file, 'patch': {'adbAddress': '5556'}})
    except ValueError as e:
        assert '模拟器地址' in str(e), e
    else:
        raise AssertionError('写歪的地址应该被拦下')
    row = next((x for x in api.api_accounts({}, {})['accounts']
                if x['file'] == file), {})
    assert row.get('maaAdbAddress') == 'emulator-5556', row

    # ---- ④ device_of：钉死的不换台；档案过期只在单台在线时顶上 ----
    old_rc, old_dev = envcheck.read_config, envcheck._devices
    envcheck.read_config = lambda d=None, p=None: {'adb': 'adb',
                                                   'address': 'emulator-5554'}
    envcheck._devices = lambda adb: {'emulator-5554': 'device',
                                     'emulator-5556': 'device'}
    try:
        skills._ADDR.map = {}
        assert skills.device_of(file)[:2] == ('emulator-5556', '指定')
        # 钉的那台没在线 → **不换台**，原样交出去（由 envcheck 按实例号去启动；
        # 见 B62。「第二个实例没开」和「地址写错」长得一样，前者该自动开）
        api.api_account_maa({}, {'file': file,
                                 'patch': {'adbAddress': 'emulator-9999'}})
        addr, src, why = skills.device_of(file)
        assert addr == 'emulator-9999' and not why and src == '指定', (addr, src, why)
        # 解绑 → 按档案；档案那台在线就用它
        api.api_account_maa({}, {'file': file, 'patch': {'adbAddress': ''}})
        assert skills.device_of(file)[:2] == ('emulator-5554', '档案')
        # 档案地址不在线 + 两台在线 → 分不清，拦下要用户指定
        envcheck.read_config = lambda d=None, p=None: {'adb': 'adb',
                                                       'address': 'emulator-9999'}
        addr, _src, why = skills.device_of(file)
        assert not addr and '分不清' in why and 'emulator-5556' in why, why
        # 只剩一台在线 → 无歧义，顶上
        envcheck._devices = lambda adb: {'emulator-5556': 'device'}
        assert skills.device_of(file)[0] == 'emulator-5556'
        # 一台都没开 → 返回空，交给 envcheck 按档案去启动
        envcheck._devices = lambda adb: {}
        assert skills.device_of(file)[0] == ''
        # 设备下拉：在线列表 + 现在钉的那台
        envcheck._devices = lambda adb: {'emulator-5556': 'device'}
        dev = api.api_account_devices({'file': file}, {})
        assert dev['devices'] == [{'address': 'emulator-5556',
                                   'state': 'device'}], dev
    finally:
        envcheck.read_config, envcheck._devices = old_rc, old_dev
        skills._ADDR.map = {}


def check_emu_auto_start(tmp):
    """B62 「只能启动 5554，启动不了 5556」：按地址反查实例号，启动那一台

    2026-11-23 用户报：只能帮我启动 5554 adb 的模拟器，启动不了 5556 的。
    两个洞叠在一起：

    ① 启动用的实例号取自 MAA 档案的 ``InstanceIndex``——多开用户那儿八份
       档案几乎全写 0，于是不管要哪台，``launch --index 0`` 永远拉起第一个；
    ② ``ensure(address=...)`` 只查不启：目标不在线就回一句「先把它开起来再
       重跑」，等于把「第二个实例没开」当成用户填错了地址。

    现在用 ``ldconsole adb --index N --command get-serialno`` 把序号换成
    序列号（实例没开时那行 ``error: device 'emulator-5558' not found`` 里
    也写着序列号），反过来就能问出「5556 是第几个实例」；序号由调用方点名
    的地址说了算、压过档案；目标没开就启动那一台，并且只等那台上线。
    """
    _reset_config(tmp)
    from core import api, envcheck, maa

    fake_dir = os.path.join(tmp, 'fakeemu')
    if not os.path.isdir(fake_dir):
        os.makedirs(fake_dir)
    # ld_instances / ld_serial 只检查这个文件在不在，命令输出由 _run 兜
    io.open(os.path.join(fake_dir, 'ldconsole.exe'), 'w',
            encoding='utf-8', newline='').close()

    def fake_run(cmd, timeout=15):
        s = ' '.join(str(x) for x in cmd)
        if 'list2' in s:
            return 0, ('0,雷电模拟器,1,1,1,100,101,1920,1080,280\n'
                       '1,雷电模拟器-1,2,2,0,0,0,1920,1080,280\n')
        if 'get-serialno' in s:
            i = int(cmd[cmd.index('--index') + 1])
            return 0, 'emulator-%d' % (5554 + 2 * i)
        if 'devices' in s:
            return 0, 'List of devices attached\nemulator-5554\tdevice\n'
        return -1, ''

    old_run = envcheck._run
    envcheck._run = fake_run
    try:
        cfg = {'kind': 'LDPlayer', 'emu_dir': fake_dir + os.sep}
        # ---- ① 地址 → 实例序号：靠 get-serialno 反查，不按端口公式猜 ----
        assert envcheck.ld_instances(cfg['emu_dir']) == [(0, True), (1, False)]
        assert envcheck.ld_serial(cfg['emu_dir'], 1) == 'emulator-5556'
        # 实例没开也能反查：错误行里带着序列号
        assert envcheck.ld_serial(cfg['emu_dir'], 2) == 'emulator-5558'
        assert envcheck.index_of_address(cfg, 'emulator-5556') \
            == (1, 'emulator-5556')
        # adb 口写法（控制台口 +1）指向同一台
        assert envcheck.index_of_address(cfg, '127.0.0.1:5557')[0] == 1
        # 本机没有的序号不许瞎猜，别去启动一台不存在的实例
        assert envcheck.index_of_address(cfg, 'emulator-9999') == (None, '')
        assert envcheck.index_of_address(
            {'kind': 'MuMuEmulator12', 'emu_dir': fake_dir},
            'emulator-5556') == (None, '')

        # ---- ② 档案写 InstanceIndex=0，点名 5556 → 序号按地址算成 1 ----
        old_load = maa._load_cfg
        maa._load_cfg = lambda d=None: {
            'Current': 'moren',
            'Configurations': {'moren': {'Gui': {'ConnectSettings': {
                'Config': 'LDPlayer', 'Address': 'emulator-5554',
                'AdbPath': os.path.join(fake_dir, 'adb.exe'),
                'Extras': {'LDPlayer': {'EmulatorPath': fake_dir,
                                        'InstanceIndex': 0}}}}}}}
        try:
            c0 = envcheck.read_config('M', 'moren')
            assert (c0['index'], c0['indexFrom']) == (0, '档案'), c0
            c1 = envcheck.read_config('M', 'moren', address='emulator-5556')
            assert (c1['index'], c1['indexFrom']) == (1, '地址'), c1
            assert c1['serial'] == 'emulator-5556', c1

            # 设置页的「模拟器」下拉：没开的实例也要列出来，否则用户根本
            # 选不到第二台（只列 adb 在线设备时，5556 关着就无从绑定）
            dev = api.api_account_devices({'file': ''}, {})
            assert [x['address'] for x in dev['instances']] \
                == ['emulator-5554', 'emulator-5556'], dev
            assert dev['instances'][1]['running'] is False, dev

            # ---- ③ 目标没开：启动**那一台**，且只等那台上线 ----
            calls = {}
            logs = []

            def fake_launch(c):
                calls['launched'] = c.get('index')
                return True, 'ldconsole launch --index %s' % c.get('index')

            def fake_wait(c, timeout=0, log=None, quiet_until=8.0, wants=None):
                calls['wants'] = list(wants or [])
                return True, 'emulator-5556', 'adb 正常（emulator-5556）'

            old_launch, old_wait = envcheck.launch, envcheck.wait_ready
            old_auto, old_dev = envcheck._auto_start, envcheck._devices
            envcheck.launch, envcheck.wait_ready = fake_launch, fake_wait
            envcheck._auto_start = lambda: True
            envcheck._devices = lambda adb: {'emulator-5554': 'device'}
            try:
                ok, why = envcheck.ensure(logs.append, maa_dir='M',
                                          profile='moren',
                                          address='emulator-5556')
                assert ok, why
                assert calls['launched'] == 1, calls     # 不是档案里的 0
                assert calls['wants'][0] == 'emulator-5556', calls
                assert '实例 1' in ''.join(logs), logs

                # 目标已经在线 → 立刻放行，不启动、一行日志都不写
                envcheck._devices = lambda adb: {'emulator-5556': 'device'}
                logs2 = []
                calls.clear()
                ok2, why2 = envcheck.ensure(logs2.append, maa_dir='M',
                                            profile='moren',
                                            address='emulator-5556')
                assert ok2 and not logs2 and 'launched' not in calls, \
                    (ok2, logs2, calls)

                # 关了自动启动 → 只提示，不动手
                envcheck._devices = lambda adb: {'emulator-5554': 'device'}
                envcheck._auto_start = lambda: False
                ok3, why3 = envcheck.ensure(None, maa_dir='M', profile='moren',
                                            address='emulator-5556')
                assert not ok3 and '自动启动' in why3, (ok3, why3)
                assert 'launched' not in calls, calls

                # 反查不到是哪台实例（别的模拟器）→ 不猜、也不乱启动
                envcheck._auto_start = lambda: True
                old_idx = envcheck.index_of_address
                envcheck.index_of_address = lambda c, a: (None, '')
                try:
                    calls.pop('launched', None)
                    ok4, why4 = envcheck.ensure(None, maa_dir='M',
                                                profile='moren',
                                                address='emulator-5556')
                    assert not ok4 and '没在线' in why4, (ok4, why4)
                    assert 'launched' not in calls, calls
                finally:
                    envcheck.index_of_address = old_idx
            finally:
                envcheck.launch, envcheck.wait_ready = old_launch, old_wait
                envcheck._auto_start, envcheck._devices = old_auto, old_dev
        finally:
            maa._load_cfg = old_load
    finally:
        envcheck._run = old_run


def check_one_engine_per_proc(tmp):
    """B63 一路一个进程：多开第二个号不许把前面那路跑挂

    2026-11-23 用户报「我多开另一个号，他把我前面的停了」。asst.log 实证：
    5556 那组 12:59:50 开跑，13:01:37 另一个账号在**同一个进程**里开了第二个
    MaaCore，13 秒后 5556 的 StartUp 链就自己「结束」了（只发 TaskChainStopped，
    不是 Error，上层看上去就像「有人按了停止」），接着两边一起报登录失败。

    根因：MaaCore 的 ``AsstSetUserDir`` / ``AsstLoadResource`` /
    ``AsstCreateEx`` 动的是**进程级**全局资源，同进程第二个实例会把第一个
    正在跑的链打断。所以跑机前先抢一个「本进程名额」，抢不到就换独立进程。
    """
    _reset_config(tmp)
    from unittest import mock

    from core import maaplan, maacore, multiproc, settings, skills, tasks

    cfg = settings.CONFIG_DIR
    with io.open(os.path.join(cfg, '示例号.json'), 'w', encoding='utf-8',
                 newline='') as fh:
        json.dump({'account': {'uid': '1', 'nickName': '示例号',
                               'channelName': '官服'}, 'maa': {}}, fh,
                  ensure_ascii=False)

    def wait_task(tid, timeout=10.0):
        end = time.time() + timeout
        t = None
        while time.time() < end:
            t = tasks.get(tid)
            if t and t['status'] != 'running':
                return t
            time.sleep(0.02)
        return t

    # ---- 1) 名额只有一个，抢到的必须还 ----
    assert maacore.claim_inproc() is True
    assert maacore.claim_inproc() is False
    maacore.release_inproc()
    assert maacore.claim_inproc() is True
    maacore.release_inproc()

    # ---- 2) live_others：Engine.open 的闸门按它判断「本进程已经有核心了」----
    class _E(object):
        def __init__(self):
            self._handle = 1

    a, b = _E(), _E()
    old_live = maacore._LIVE
    maacore._LIVE = {a, b}
    try:
        assert maacore.live_others() == 2
        assert maacore.live_others(exclude=a) == 1
    finally:
        maacore._LIVE = old_live

    # 账号文件写进**当前生效的** config（测试夹具会把 settings.CONFIG_DIR
    # 指到 tmp，别按 tmp/config 硬拼路径）
    cfg = settings.CONFIG_DIR
    os.makedirs(cfg, exist_ok=True)
    with io.open(os.path.join(cfg, '示例号.json'), 'w', encoding='utf-8',
                 newline='') as fh:
        json.dump({'account': {'uid': '1', 'nickName': '示例号',
                               'channelName': '官服'}, 'maa': {}}, fh,
                  ensure_ascii=False)

    # ---- 3) 本进程已有一路 → run_skill 换独立进程（kind='one'）----
    calls, ran = [], []

    def fake_group(kind, tid, idx, payload, log, who=''):
        calls.append((kind, dict(payload)))
        return {'示例号.json': {'ok': True, 'via': 'worker'}}, [], False

    entry = skills.SKILLS['wakeup']
    skills.SKILLS['wakeup'] = (entry[0], lambda *x, **k: ran.append(1))
    assert maacore.claim_inproc()              # 假装另一路正在跑
    try:
        with mock.patch.object(multiproc, 'run_group', fake_group), \
                mock.patch.object(skills, '_skill_body',
                                  lambda *x, **k: ran.append(1)):
            t = wait_task(skills.run_skill('wakeup', {}))
    finally:
        skills.SKILLS['wakeup'] = entry
        maacore.release_inproc()
    assert not ran, '本进程已经有一路在跑了，还在本进程开了第二个 MaaCore'
    assert calls and calls[0][0] == 'one', calls
    assert calls[0][1].get('skill') == 'wakeup', calls[0][1]
    assert t and t['status'] == 'done', (t or {}).get('status')
    assert (t.get('result') or {}).get('via') == 'worker', t.get('result')

    # ---- 4) 单组批量：本进程忙 → 整组丢给子进程 ----
    used = []
    old_rg, old_proc = skills._run_group, skills._run_group_proc
    skills._run_group = lambda *x, **k: used.append('inproc')
    skills._run_group_proc = lambda *x, **k: used.append('proc')
    # 分组要读「这号在哪台模拟器」，这里不真读 MAA 配置（临时 config 里没有）
    fake_key = lambda f, a='': (('k', tmp), tmp, {'address': 'emulator-5556'})
    try:
        with mock.patch.object(skills, '_emulator_key', fake_key):
            assert maacore.claim_inproc()
            try:
                wait_task(skills.run_batch(['示例号.json'],
                                           [{'skill': 'wakeup'}]))
            finally:
                maacore.release_inproc()
            assert used == ['proc'], used
            # 没人占名额时照旧在本进程跑（别为单开白起一个进程）
            used[:] = []
            wait_task(skills.run_batch(['示例号.json'],
                                       [{'skill': 'wakeup'}]))
            assert used == ['inproc'], used
    finally:
        skills._run_group, skills._run_group_proc = old_rg, old_proc

    # ---- 5) maaplan.run_plan 单台也一样 ----
    plan_calls = []

    def fake_plan(kind, tid, idx, payload, log, who=''):
        plan_calls.append(kind)
        return [{'file': '示例号.json', 'ok': True}], [{'file': '示例号.json',
                                                       'ok': True}], False

    assert maacore.claim_inproc()
    try:
        with mock.patch.object(multiproc, 'run_group', fake_plan):
            maaplan.run_plan([{'file': '示例号.json', 'name': '示例号',
                               'address': 'emulator-5556'}], {'maaDir': tmp})
    finally:
        maacore.release_inproc()
    assert plan_calls == ['plan'], plan_calls


def _bars_frame(bright, width=1920, height=1080):
    """合成一帧带「左 ✕ 右 ✓」按钮条的图（bright=False = 基建那种暗底）

    按钮条用的是真模板原位贴上去，所以定点比对必然是 0 分；亮度那一层由
    底色决定。抓不到真机截图时靠它验判据。
    """
    from PIL import Image
    from core import pages
    base = 225 if bright else 40
    im = Image.new('RGB', (width, height), (base, base, base))
    for name, (fx, fy) in pages._CONFIRM_ICONS:
        tpl = pages._tpl(name)
        assert tpl is not None, name
        t = tpl.convert('RGB')
        im.paste(t, (int(width * fx) - t.width // 2,
                     int(height * fy) - t.height // 2))
    buf = io.BytesIO()
    im.save(buf, 'PNG')
    return buf.getvalue()


def _plain_frame(level=230, width=1920, height=1080):
    from PIL import Image
    im = Image.new('RGB', (width, height), (level, level, level))
    buf = io.BytesIO()
    im.save(buf, 'PNG')
    return buf.getvalue()


class _FakeTouch(object):
    """只实现 pages.to_home 用到的几个方法"""

    def __init__(self, frames):
        self.frames = list(frames)
        self.taps = []
        self.keys = []
        self.n = 0

    def shot(self):
        i = min(self.n, len(self.frames) - 1)
        self.n += 1
        return self.frames[i]

    def tap_px(self, x, y):
        self.taps.append((x, y))
        return True

    def tap(self, x, y):
        self.taps.append((x, y))
        return True

    def back(self):
        self.keys.append('back')
        return True

    def esc(self):
        self.keys.append('esc')
        return True

    def size(self):
        return (1920, 1080)


def check_exit_confirm(tmp):
    """B64 「是否确认退出游戏？」要认出来点 ✕，不许再按 ESC 把游戏关掉

    2026-11-23 用户实测：S 关入口没认出来 → 一路 ESC → 主页也没认出来 → 停在
    「是否确认退出游戏？」→ 程序接着按 ESC，游戏直接退出，整轮挂机白跑。

    两种确认弹窗（基建离开 / 退出游戏）按钮条完全一样（左 ✕ 右 ✓），以前的
    代码把它们当同一种，点右边 ✓ = 替用户退出游戏。现在靠「背后亮不亮」分开：
    退出确认背后是模糊的主界面（亮），基建背后是基地（暗）。
    """
    from core import pages

    plain = _plain_frame()
    bright = _bars_frame(True)
    dark = _bars_frame(False)

    # ① 亮底 + 按钮条 = 退出确认；暗底 = 基建，别认成退出
    assert pages.confirm_leave_bytes(bright) is not None
    assert pages.exit_confirm_bytes(bright) is not None
    assert pages.exit_confirm_bytes(dark) is None, '暗底被认成退出确认了'
    assert pages.confirm_leave_bytes(dark) is not None
    # 没按钮条的亮帧两个都不认（别在普通页面上乱点）
    assert pages.exit_confirm_bytes(plain) is None
    assert pages.confirm_leave_bytes(plain) is None

    # ② to_home 认到退出确认：只点左边的 ✕，一次返回/ESC 都不许按
    t = _FakeTouch([bright, plain, plain, plain])
    assert pages.to_home(t, lambda *_: None) is True
    assert t.keys == [], t.keys
    assert len(t.taps) == 1, t.taps
    x, y = t.taps[0]
    assert abs(x / 1920.0 - 0.3464) < 0.02, t.taps
    assert abs(y / 1080.0 - 0.6870) < 0.02, t.taps

    # ③ 基建那个（暗底）照旧点右边的 ✓，别把「离开基建」也取消了
    t2 = _FakeTouch([dark, plain])
    pages.to_home(t2, lambda *_: None, rounds=1)
    assert t2.taps, '暗底确认框没点'
    assert t2.taps[0][0] / 1920.0 > 0.6, t2.taps


def check_raid_variant(tmp):
    """B65 难度口径：说要突袭就真排突袭；排不出来必须如实报 raidMissing

    2026-11-23 用户报「我让他打 OS-EX-8 突袭，结果两个账号导入的都是普通」。
    根因是提示词里写着「EX 关默认只打突袭」，代码默认却是普通（auto→normal），
    助手照描述办、不传 raid，排下去的就是普通，嘴上还在说突袭。所以：
      · 工具描述统一写成「省略 = 普通」，要突袭必须显式传；
      · ``_prepare_ops`` 把「要突袭但只有普通作业」的关回成 raidMissing；
      · add_stages / build_run 真的收 raid 参数，不再永远取每关第一行（普通）。
    """
    from core import agent, maaplan, skills

    assert agent._variant_arg('突袭') == 'raid'
    assert agent._variant_arg('raid') == 'raid'
    assert agent._variant_arg('only') == 'raid'
    assert agent._variant_arg('普通') == 'normal'
    assert agent._variant_arg('both') == 'both'
    assert agent._variant_arg('') == ''

    old_sel, old_prep = skills._select_ops, maaplan.prepare_copilot
    old_dir = skills._maa_dir_of
    skills._maa_dir_of = lambda f: tmp
    try:
        skills._select_ops = lambda *a, **k: (
            [{'copilotId': 1, 'stageCode': 'OS-EX-8', 'variant': 'normal'}], {})
        normal = [{'filename': 'a.json', 'stage_name': 'OS-EX-8',
                   'is_raid': False}]
        raid = [{'filename': 'b.json', 'stage_name': 'OS-EX-8',
                 'is_raid': True}]
        maaplan.prepare_copilot = lambda *a, **k: normal
        _r, _t, miss = skills._prepare_ops(
            ['OS-EX-8'], '示例号.json', lambda *_: None, raid='raid')
        assert miss == ['OS-EX-8'], miss
        _r, _t, miss = skills._prepare_ops(
            ['OS-EX-8'], '示例号.json', lambda *_: None, raid='normal')
        assert miss == [], miss           # 本来就要普通，不算缺
        maaplan.prepare_copilot = lambda *a, **k: raid
        _r, _t, miss = skills._prepare_ops(
            ['OS-EX-8'], '示例号.json', lambda *_: None, raid='raid')
        assert miss == [], miss           # 真排到突袭了
    finally:
        skills._select_ops, maaplan.prepare_copilot = old_sel, old_prep
        skills._maa_dir_of = old_dir

    # add_stages：raid 真的筛行，缺突袭行时不许拿普通顶上
    def rows(raid_ops):
        return {'stages': [
            {'stage': {'code': 'OS-EX-8', 'variant': 'normal'},
             'ops': [{'copilotId': 11, 'mode': 'ready'}]},
            {'stage': {'code': 'OS-EX-8', 'variant': 'raid'},
             'ops': raid_ops},
        ]}

    old_rows = agent._stage_rows
    old_load = agent.settings.load
    old_apply = agent.maa.start_apply
    old_acct = agent.accounts.get_account
    cap = {}
    agent.settings.load = lambda: {'agent': {'autoApply': True}}
    agent.accounts.get_account = lambda f: {'maa': {}}
    agent.maa.start_apply = lambda items, **kw: (
        cap.setdefault('items', items), 'tid')[1]
    try:
        # 突袭行没有可用作业 → 报错 + raidMissing，绝不写普通
        agent._stage_rows = lambda kw, acc=None: rows([])
        out = agent._tool_add_stages({'keyword': 'OS-EX-8', 'raid': 'raid',
                                      'account': '示例号.json'})
        assert out.get('error') and out.get('raidMissing') == ['OS-EX-8'], out
        assert 'items' not in cap, cap

        # 两行都有作业：突袭只要突袭那行
        agent._stage_rows = lambda kw, acc=None: rows(
            [{'copilotId': 22, 'mode': 'ready'}])
        out = agent._tool_add_stages({'keyword': 'OS-EX-8', 'raid': 'raid',
                                      'account': '示例号.json'})
        assert out.get('count') == 1, out
        assert [i['variant'] for i in cap['items']] == ['raid'], cap
        assert out.get('difficulties') == {'OS-EX-8': '突袭'}, out
    finally:
        agent._stage_rows, agent.settings.load = old_rows, old_load
        agent.maa.start_apply, agent.accounts.get_account = old_apply, old_acct


def check_client_and_stop(tmp):
    """B61 客户端类型落到任务参数 / 停止能按账号点名

    2026-11-23 用户报两件事，同一条跑机链上两个洞：

    ① 「还是把我 b 服账号认成官服的，毫不犹豫启动了官服，在一群数字里找我
       b 服账号」。asst.log 实证 ``append_task StartUp {"client_type":
       "Official"}`` + ``am start -n com.hypergryph.arknights/...``。根因不是
       判定写错，而是 ``skill_fight`` 建 spec 时只从 ``_profile_kw`` 里取了
       ``profile``，把 ``clientType`` 丢了，``core_tasks`` 只能按 Official
       兜底。现在 ``resolve_client`` 收口，并且 spec 固定带 ``accountFile``。

    ② 「停止的话不能指定停止，会一起停其他任务」。以前只有全停入口
       （``stop_all_live``），停 b 服会把官服那台正在打的关也砍掉。
    """
    _reset_config(tmp)
    import json
    from core import acctbind, api, maacore, maaplan, settings, skills

    # ---- ① 渠道判定只有一个入口 ----
    assert maaplan.resolve_client({'clientType': 'Bilibili'}) == 'Bilibili'
    assert maaplan.resolve_client({'clientType': 'bilibili服'}) == 'Bilibili'
    assert maaplan.resolve_client({'channel': '官服'}) == 'Official'
    assert maaplan.resolve_client({'clientType': '乱写'}) == 'Official'
    assert maaplan.resolve_client({}) == 'Official'

    # 账号文件兜底：以后谁再加一条跑机入口忘了带 clientType，也不会按官服跑
    file = '测试号 bilibili服.json'
    with io.open(os.path.join(settings.CONFIG_DIR, file), 'w',
                 encoding='utf-8', newline='') as f:
        json.dump({'account': {'uid': '1', 'nickName': '测试号',
                               'channelName': 'bilibili服'}, 'maa': {}},
                  f, ensure_ascii=False)
    with io.open(os.path.join(settings.CONFIG_DIR, '别的号 官服.json'), 'w',
                 encoding='utf-8', newline='') as f:
        json.dump({'account': {'uid': '2', 'nickName': '别的号',
                               'channelName': '官服'}, 'maa': {}},
                  f, ensure_ascii=False)
    assert maaplan.resolve_client({'accountFile': file}) == 'Bilibili'
    kw = skills._spec_kw(file)
    assert kw.get('clientType') == 'Bilibili' and kw.get('accountFile') == file, kw

    # ---- ② StartUp 的 client_type 才是决定启哪个包的参数 ----
    spec = dict({'tasks': ['startup']}, **skills._spec_kw(file))
    tasks = maaplan.core_tasks(spec, maa_dir=tmp)
    assert tasks and tasks[0][0] == 'StartUp', tasks
    assert tasks[0][1]['client_type'] == 'Bilibili', tasks[0]
    tasks2 = maaplan.core_tasks({'tasks': ['startup'],
                                 'accountFile': '别的号 官服.json'}, tmp)
    assert tasks2[0][1]['client_type'] == 'Official', tasks2[0]
    # 简报里说的是人话（b服 / 官服），不是 Bilibili
    assert 'b服' in maaplan._brief('StartUp', tasks[0][1]), \
        maaplan._brief('StartUp', tasks[0][1])

    # ---- ③ 停止按账号点名：只停那一路 ----
    class _Fake(object):
        def __init__(self, owner):
            self.owner = owner
            self._handle = 1
            self.stopped = False
            self.stopped_by_user = False

        def stop(self, external=False):
            # 点名停（stop_live）传 external=True；超时收尾自己调的 stop()
            # 不算「用户按了停止」，所以两个标记分开记
            self.stopped = True
            if external:
                self.stopped_by_user = True

    a = _Fake(file)
    b = _Fake('别的号 官服.json')
    c = _Fake('')                      # 没挂归属的实例：点名永远停不到它
    old_live = maacore._LIVE
    maacore._LIVE = {a, b, c}
    try:
        assert maacore.owner_match(file, [file[:-5]]) is True    # 不带 .json 也认
        assert maacore.owner_match(file, ['别的号 官服.json']) is False
        assert maacore.owner_match('', [file]) is False
        assert maacore.owner_match_any([file, '别的号 官服.json'], ['别的号'])
        assert maacore.stop_live(['测试号 bilibili服']) == 1
        assert a.stopped and not b.stopped and not c.stopped
        # 点名停要打成「用户按了停止」；别的路不能被带上去
        assert a.stopped_by_user and not b.stopped_by_user
        assert maacore.stop_live(['不存在的号']) == 0
        assert maacore.stop_live(None) == 2              # 全停：剩下两个
        assert b.stopped and c.stopped
    finally:
        maacore._LIVE = old_live

    # 名字 → 账号文件：完全相等优先，子串对上多个就报错（停错号代价太大）
    assert skills.match_accounts('测试号') == [file]
    assert skills.match_accounts(file) == [file]
    try:
        skills.match_accounts('号')
    except ValueError as e:
        assert '对上了' in str(e) and '个账号' in str(e), e
    else:
        raise AssertionError('对上多个账号时应该拦下')

    # 界面上那个「停止」（/api/run/stop）只传当前账号
    out = api.api_run_stop({}, {'file': file})
    assert out.get('accounts') == [file] and out.get('stopped') == 0, out
    allstop = api.api_run_stop({}, {'all': True})
    assert allstop.get('accounts') == [], allstop
    # 既没点名也没说全停 → 拦下，绝不默认全停（右栏按钮没选中账号时会这样）
    blank = api.api_run_stop({}, {})
    assert blank.get('stopped') == 0 and blank.get('error'), blank

    # 多开时停的是**子进程**：注册表按账号筛，杀不中的不动
    from core import multiproc
    killed = []

    class _Proc(object):
        def __init__(self, name):
            self.name = name

        def kill(self):
            killed.append(self.name)

    old_running, old_stopped = multiproc._RUNNING, multiproc._STOPPED
    multiproc._RUNNING = {
        ('t1', 1): {'proc': _Proc('p1'), 'files': [file], 'tag': 'emu-5556'},
        ('t1', 2): {'proc': _Proc('p2'), 'files': ['别的号 官服.json'],
                    'tag': 'emu-5554'},
    }
    multiproc._STOPPED = set()
    try:
        assert multiproc.stop_groups(['测试号 bilibili服']) == 1
        assert killed == ['p1'] and ('t1', 1) in multiproc._STOPPED
        assert ('t1', 2) not in multiproc._STOPPED
        assert multiproc.stop_groups(None) == 1 and killed == ['p1', 'p2']
    finally:
        multiproc._RUNNING, multiproc._STOPPED = old_running, old_stopped


def check_account_bind(tmp):
    """B50：切号名绑定（配置文件优先 / 手填优先 / 助手存尾号）

    2026-11-22 用户要求三件事，这里各钉一条：

    ① 账号绑了 MAA 配置文件，切号名就从那份档案读（**只读**，不写回）；
    ② 用户手改过的值（`accountNameFrom=manual`）优先，档案里的旧号码不许盖；
    ③ 助手新增 `set_account_name`：用户报尾号（后 4 位或前 3 + 后 4）就存进
       对应账号的设置，多账号时先问是哪个号。
    """
    sys.path.insert(0, os.path.join(REPO, 'backend'))
    from core import accounts, acctbind, acctname, agent, multiacct

    _reset_config(tmp)
    cfg = os.path.join(tmp, 'config')

    def dump(name, obj):
        with open(os.path.join(cfg, name), 'w', encoding='utf-8') as f:
            json.dump(obj, f, ensure_ascii=False)

    dump('大号.json', {'account': {'uid': '1', 'nickName': '大号',
                                   'channelName': '官服', 'game': 'arknights'}})
    dump('小号.json', {'account': {'uid': '2', 'nickName': '小号',
                                   'channelName': '官服', 'game': 'arknights'}})

    # 1) 尾号归一：后 4 位 / 前 3 + 后 4 / 掩码都收
    for raw, want in (('5505', '5505'), ('1573635', '157****3635'),
                      ('157 3635', '157****3635'), ('157****3635', '157****3635')):
        assert acctname.check(raw, '官服')[0] == want, (raw, want)

    # 2) 助手存尾号：只填一个账号时不用再问是哪个号
    out = agent.run_tool('set_account_name', {'account': '大号',
                                              'accountName': '157 3635'})
    assert out.get('ok') and out['accountName'] == '157****3635', out
    maa = accounts.get_account('大号.json')['maa']
    assert maa['accountName'] == '157****3635', maa
    assert maa['accountNameFrom'] == 'manual', '手填必须打 manual 标记'
    # 官服填昵称要拦（拿昵称切号 = MAA 死找 4 分钟）
    bad = agent.run_tool('set_account_name', {'account': '大号',
                                             'accountName': '大号'})
    assert bad.get('error'), bad
    # 多个账号又没指定 → 让模型先问用户
    ask = agent.run_tool('set_account_name', {'accountName': '5505'})
    assert ask.get('need_info') == 'account' and len(ask['accounts']) == 2, ask

    # 3) 配置文件优先：造一份 MAA 配置，账号绑上它，切号名跟着档案走
    md = os.path.join(tmp, 'fakemaa')
    os.makedirs(os.path.join(md, 'config'), exist_ok=True)
    with open(os.path.join(md, 'config', 'gui.new.json'), 'w',
              encoding='utf-8') as f:
        json.dump({'Current': 'moren', 'Configurations': {
            'moren': {'TaskQueue': [
                {'$type': 'StartUpTask', 'TaskType': 'StartUp',
                 'AccountName': '181****5505', 'AccountSwitchEnabled': True}]},
            '136': {'TaskQueue': [
                {'$type': 'StartUpTask', 'TaskType': 'StartUp',
                 'AccountName': '136'}]},
        }}, f, ensure_ascii=False)
    accounts.save_maa_meta('大号.json', {'dir': md, 'profile': 'moren',
                                         'accountName': '',
                                         'accountNameFrom': 'profile'})
    nm, src = acctbind.resolve('大号.json')
    assert (nm, src) == ('181****5505', 'profile'), (nm, src)
    # 助手看到的账号列表也要是生效值，否则模型还会再问一遍
    lc = agent._tool_list_accounts({})
    row = next(a for a in lc['accounts'] if a['file'] == '大号.json')
    assert row['accountName'] == '181****5505' and row['maaProfile'] == 'moren', row
    cand = next(c for c in multiacct.candidates() if c['file'] == '大号.json')
    assert cand['accountName'] == '181****5505', cand

    # 4) 手填优先：档案里是 181****5505，用户写 5505 就按 5505 跑
    accounts.save_maa_meta('大号.json', {'accountName': '5505',
                                         'accountNameFrom': 'manual'})
    assert acctbind.resolve('大号.json')[0] == '5505'
    # 档案被删 / 换了目录读不到：回落手填值，不抛
    accounts.save_maa_meta('大号.json', {'dir': os.path.join(tmp, 'nope'),
                                         'accountName': '5505',
                                         'accountNameFrom': 'profile'})
    assert acctbind.resolve('大号.json')[0] == '5505', '读不到档案要回落手填值'

    # 5) 读档案绝不能写回用户的 gui.new.json
    from core import maa as maa_mod

    def _no_write(*a, **k):
        raise AssertionError('解析切号名时不许写 MAA 配置')

    orig_save = maa_mod._save_cfg
    maa_mod._save_cfg = _no_write
    try:
        accounts.save_maa_meta('大号.json', {'dir': md, 'profile': '136',
                                             'accountName': '',
                                             'accountNameFrom': 'profile'})
        assert acctbind.resolve('大号.json')[0] == '136'
    finally:
        maa_mod._save_cfg = orig_save
        accounts.save_maa_meta('大号.json', {'profile': '', 'accountName': '',
                                             'accountNameFrom': ''})


def check_event_os(tmp):
    """B51 复刻活动 OS + TL 收尾（2026-12-02：OS 关卡也结束了）

    用户 2026-11-22 的口径：TL 只剩商店（关卡和小游戏入口都关了）。2026-12-02
    起 OS 走到同一步：终端页横幅让给新活动，入口换成 ATTENTION 区那张「作战
    已结束」的卡片，分区全关，只留商店和奖励（奖励领到 12/06、商店到 12/23）。
    当期活动换成 DS（星星不愿入睡）。这里只查数据与模板是否齐、指代是否落对，
    真实点击要模拟器，冒烟不碰。
    """
    from core import eventnav, resources

    os_ent = eventnav.ENTRIES.get('OS') or {}
    assert os_ent.get('reprint') is True, 'OS 要标成复刻（前端挂「复刻」、助手问突袭都靠它）'
    assert os_ent.get('closed') is True, 'OS 关卡已结束，要标 closed'
    assert not (os_ent.get('zones') or {}), 'OS 的关卡分区要关掉（点了也进不去）'
    assert set(os_ent.get('tools') or {}) == {'shop', 'reward'}, os_ent.get('tools')
    assert (os_ent.get('entry') or {}).get('tpl') == 'OS_card.png', \
        '结束的活动要从终端页那张卡片进（横幅已经让给当期活动）'
    assert (os_ent.get('map') or {}).get('tpl'), '要用地图上的节点当「已经在地图上」的锚'
    assert (os_ent.get('claim') or {}).get('tpl'), '活动奖励页少了「一键领取」的按钮模板'

    # 模板文件得都在（打包漏文件时这里当场暴露）
    specs = [os_ent.get('entry'), os_ent.get('claim'), os_ent.get('map')]
    specs += list((os_ent.get('tools') or {}).values())
    for spec in specs:
        tpl = (spec or {}).get('tpl') or ''
        p = eventnav._tpl_path(tpl)
        assert p and os.path.isfile(p), '缺活动导航模板：%s' % tpl

    tl = eventnav.ENTRIES['TL']
    assert tl.get('closed') is True, 'TL 已结束，要标 closed'
    assert not (tl.get('zones') or {}), 'TL 的关卡分区要关掉（点了也进不去）'
    assert set(tl.get('tools') or {}) == {'shop'}, 'TL 只留商店入口'
    ok, why = eventnav.run(None, 'TL-5')
    assert not ok and '结束' in why, why
    ok, why = eventnav.run(None, 'OS-5')
    assert not ok and '结束' in why, why

    assert eventnav.match_name('雪山降临') == 'OS-1', '活动名要能对到 OS'
    assert eventnav.match_name('最新活动') == 'UR-1', \
        '「最新活动」要给正在开的 UR 复刻，不是已结束的 DS / OS'
    assert eventnav.active()[0]['prefix'] == 'UR', 'active() 里已结束的活动要排后面'

    acts = resources.activity_list(40)
    rows = {r['id']: r for r in acts}
    # 2026-12-02 上游补齐 act56side：DS 的关数和名字都从资源包来，EXTRA_ACTS
    # 那条手补自动让位（包里有同前缀关卡就不该再摆一条 count=0 的假活动）。
    # 注意 id 是 act56side，按 prefix 找才稳
    ds = next((r for r in acts if r.get('prefix') == 'DS'), {})
    assert ds.get('count') == 17, \
        'DS 的关数要从资源包读（8 普通 + TR-1 + 8 EX，2026-12-09 16:00 开 EX）：%s' % ds
    assert not ds.get('manual'), '包里有数据时手补要让位'
    # 手补机制本身还要能用：拿一个包里绝对没有的前缀验，别绑在真实活动上
    # （真实活动一旦进包，这条断言就会像 2026-12-02 这样突然失效）
    old_extra = resources.EXTRA_ACTS
    resources.EXTRA_ACTS = [{'prefix': 'ZZ', 'name': '测试活动',
                             'start': 0, 'end': 0}]
    try:
        zz = {r['id']: r for r in resources.activity_list(40)}.get('ZZ') or {}
    finally:
        resources.EXTRA_ACTS = old_extra
    assert zz.get('manual') is True, '上游资源包没跟上时，快捷栏要能手补当期活动'
    assert zz.get('count') == 0, '手补的活动没有关卡数，前端据此不显示「N 关」'
    assert rows.get('act46side', {}).get('reprint') is False, \
        'OS 关卡结束后要撤掉复刻标记，否则它会一直顶在快捷栏最前面'


def check_multi_emu_batch(tmp):
    """B52：多 MAA / 多模拟器编排 + 领奖 skill + 「默认用当前选中的号」

    用户 2026-11-22 的口径：
    ① 每个账号用自己绑的 MAA 目录（没绑才退回全局默认）；
    ② 同一台模拟器上的号排队切号，不同模拟器并行多开；
    ③ 用户没点名账号时，默认用他在左侧点开的那个（settings.lastAccount）；
    ④ 「领活动奖励」是个独立 skill（claim），不经过 MaaCore。
    """
    _reset_config(tmp)
    from unittest import mock  # noqa: F401
    from core import acctbind, accounts, maaplan, settings, skills, tasks

    def mk(name, nick, maa_dir='', profile=''):
        accounts.save_account(name + '.json', {
            'account': {'uid': name, 'nickName': nick,
                        'channelName': '官服', 'game': 'arknights'},
            'maa': {'dir': maa_dir, 'profile': profile}})
        return name + '.json'

    a = mk('emu1a', '号一', r'D://MAA-A')
    b = mk('emu1b', '号二', r'D://MAA-A')
    c = mk('emu2', '号三', r'D://MAA-B')
    plain = mk('plain', '号四')

    # ① 账号绑的 MAA 优先，没绑退回全局默认（落盘时路径会归一成 /，比 normpath）
    def same(x, y):
        return os.path.normpath(x or '').lower() == os.path.normpath(y or '').lower()

    settings.save({'maaDir': r'D://DEFAULT'})
    assert same(acctbind.dir_of(a), r'D://MAA-A'), acctbind.dir_of(a)
    assert same(acctbind.dir_of(plain), r'D://DEFAULT'), acctbind.dir_of(plain)
    # 切号名解析跟着这个账号自己的档案走（档案不存在 → 空串，不抛）
    assert acctbind.profile_of(c) == ''

    # ③ 默认账号 = 用户在左侧点开的那个
    settings.save({'lastAccount': b})
    assert skills._account_file('') == b, skills._account_file('')
    settings.save({'lastAccount': '不存在.json'})
    assert skills._account_file('') in {a, b, c, plain}
    settings.save({'maaDir': r'D://DEFAULT', 'lastAccount': ''})

    # ② 分组：同 (MAA 目录 + adb 地址) 合并，不同拆开
    addr = {os.path.normpath(r'D://MAA-A').lower(): '127.0.0.1:5555',
            os.path.normpath(r'D://MAA-B').lower(): '127.0.0.1:5557'}
    old_conn = maaplan._connection

    def fake_conn(d, p=None):
        return {'adb_path': 'adb',
                'address': addr.get(os.path.normpath(d or '').lower(),
                                    '127.0.0.1:5555'),
                'config': 'General', 'touch': 'MiniTouch', 'maa_dir': d}

    maaplan._connection = fake_conn
    try:
        rows = [{'file': a, 'name': '号一', 'maaDir': r'D://MAA-A'},
                {'file': b, 'name': '号二', 'maaDir': r'D://MAA-A'},
                {'file': c, 'name': '号三', 'maaDir': r'D://MAA-B'}]
        groups = maaplan.plan_groups(rows, {'maaDir': r'D://MAA-A'})
        assert len(groups) == 2, groups
        assert sorted(len(g['rows']) for _, g in groups) == [1, 2], groups

        # ② run_batch：同组串行（号一 → 号二），两组都跑到
        seq = []

        def fake(tag):
            def fn(params, log, tid=None):
                seq.append((params.get('account'), tag))
                return {'ok': True}
            return fn

        old_skills = dict(skills.SKILLS)
        old_ensure = skills.envcheck.ensure
        skills.SKILLS['wakeup'] = ('唤醒', fake('wakeup'))
        skills.SKILLS['claim'] = ('领奖', fake('claim'))
        skills.envcheck.ensure = lambda *x, **k: (True, 'ok')
        # 多开默认每组一个**独立子进程**（同进程两个 MaaCore 抢管道，见
        # multiproc 注释）。测试里换成「就地跑」——否则子进程拿不到上面
        # 这几个假 skill，会真的去连模拟器
        from core import multiproc
        old_proc = multiproc.run_group
        proc_calls = []

        def local_proc(kind, tid_, idx, payload, log, who=''):
            proc_calls.append((kind, idx, payload.get('group', {}).get('files')))
            res = {}
            lk = threading.Lock()
            steps = [(s[0], s[1] if len(s) > 1 else {})
                     for s in payload.get('steps') or []]
            skills._run_group(payload['group'], steps, payload.get('names') or {},
                              log, res, lk, tid=None)
            return res, [], False

        multiproc.run_group = local_proc
        t = None
        try:
            tid = skills.run_batch([a, b, c], [{'skill': 'wakeup'},
                                               {'skill': 'claim'}])
            for _ in range(500):
                t = tasks.get(tid)
                if t and t['status'] != 'running':
                    break
                time.sleep(0.02)
        finally:
            skills.SKILLS.clear()
            skills.SKILLS.update(old_skills)
            skills.envcheck.ensure = old_ensure
            multiproc.run_group = old_proc
        assert t and t['status'] == 'done', (t or {}).get('error')
        # 两台模拟器 = 两个子进程，每组只带自己那台的号
        assert len(proc_calls) == 2, proc_calls
        assert sorted(len(v) for _k, _i, v in proc_calls) == [1, 2], proc_calls
        for f in (a, b, c):
            got = [tag for (who, tag) in seq if who == f]
            assert got == ['wakeup', 'claim'], (f, got)
        # 同一台模拟器上必须串行：号二的唤醒在号一领完奖之后
        assert seq.index((a, 'claim')) < seq.index((b, 'wakeup')), seq
        res = t.get('result') or {}
        assert res.get('groups') == 2 and res.get('accounts') == 3, res
        # 日志里要带账号前缀，多开时能分清是谁
        assert any(x.startswith('[号一]') for x in t.get('logs') or []), \
            t.get('logs')[:5]

        # 步骤清洗：中文别名认，乱七八糟的当场报错
        assert [n for n, _ in skills._norm_steps([{'skill': '扫图'},
                                                  {'skill': 'claim'}])] == \
            ['sweep', 'claim']
        try:
            skills._norm_steps([{'skill': '飞'}])
        except ValueError as e:
            assert '飞' in str(e), e
        else:
            raise AssertionError('不认识的 skill 该报错')
    finally:
        maaplan._connection = old_conn

    # ④ 领奖 skill 注册了，并且归到「需要模拟器」那一组
    assert 'claim' in skills.SKILLS and callable(skills.SKILLS['claim'][1])
    assert 'claim' in skills._NEEDS_GAME
    # 助手侧：工具 + 处理器都挂上了
    from core import agent
    names = [x['function']['name'] for x in agent.TOOLS]
    assert 'skill_claim' in names and 'run_steps' in names, names
    assert 'skill_claim' in agent._HANDLERS and 'run_steps' in agent._WRITE_HANDLERS


def check_multi_emu_address(tmp):
    """B53：多开的三处硬伤——导航只点目标分区、地址必须真的传下去、
    点名设备时不许自动换成别台

    2026-11-22 用户实测两条：
    ① 雪山降临走了老导航；
    ② 说好两台并行，第二台（5556）一动不动。
    这里把背后的判定全钉住（不动真模拟器）。
    """
    _reset_config(tmp)
    from core import eventnav, maaplan, settings, skills, stagenav, tasks

    # ---- ① 导航：直接点目标分区，不再「先基础区再切 EX」----
    # 真活动会随版本换（2026-12-02 OS 关卡结束、分区全关了；DS 只开了 base），
    # 拿真数据验不了三分区，所以注册一条临时活动专验「只点目标那个节点」。
    taps = []
    ok_steps = []

    class FakeTouch:
        def __init__(self):
            self.n = 0
        def shot(self):
            self.n += 1
            return b'shot%d' % self.n

    eventnav.ENTRIES['ZZ'] = {
        'name': '测试活动', 'until': '2099-01-01',
        'entry': {'tpl': 'DS_entry.png'},
        'zones': {'base': {'tpl': 'DS_zone.png', 'label': '甲', 'tap': [1, 1]},
                  'ex': {'tpl': 'DS_zone.png', 'label': '乙', 'tap': [2, 2]},
                  's': {'tpl': 'DS_zone.png', 'label': '丙', 'tap': [3, 3]}},
    }
    old_map, old_tap = eventnav._to_map, eventnav._tap
    old_near = eventnav._near_map
    old_moved = stagenav._moved
    eventnav._to_map = lambda *a, **k: (True, b'map', '活动地图')
    eventnav._near_map = lambda *a, **k: b'map'
    eventnav._tap = lambda touch, data, spec, log, what: taps.append(
        spec.get('label')) or True
    stagenav._moved = lambda a, b: True
    try:
        for code, want in [('ZZ-1', ['甲']),
                           ('ZZ-EX-1', ['乙']),
                           ('ZZ-S-1', ['丙'])]:
            del taps[:]
            ok, why = eventnav.run(FakeTouch(), code, lambda *_: None)
            ok_steps.append((code, ok, list(taps), why))
            assert ok, (code, why)
            # 只点目标那一个节点：绕一遍基础区会让 EX/S 的模板落到关卡列表上
            assert taps == want, (code, taps)
    finally:
        eventnav._to_map, eventnav._tap = old_map, old_tap
        eventnav._near_map = old_near
        stagenav._moved = old_moved
        eventnav.ENTRIES.pop('ZZ', None)

    # 新活动导航失败时不再悄悄退回老路径（老 UI 早就点不到了）
    old_run, old_story = eventnav.run, stagenav.goto_story_activity
    eventnav.run = lambda *a, **k: (False, '测试：认不到活动横幅')
    stagenav.goto_story_activity = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError('不该退回老路径'))
    try:
        ok, why = stagenav.goto_stage_list(FakeTouch(), 'OS-EX-2', lambda *_: None)
        assert not ok and '老路径' in why, (ok, why)
    finally:
        eventnav.run, stagenav.goto_story_activity = old_run, old_story

    # ---- ② 地址真的传进 MaaCore：run_core / run_custom 都认 adbAddress ----
    old_conn = maaplan._connection
    seen = []
    maaplan._connection = lambda d, p=None: dict(
        seen.append((d, p)) or {'adb_path': 'adb', 'address': 'emulator-5554',
                                'config': 'General', 'touch': 'MiniTouch',
                                'maa_dir': d})
    try:
        # 只看「取连接」这一段：把 Engine 换成假的，一进去就抛，验证 spec 的
        # profile / adbAddress 有没有被用上
        import core.maacore as maacore
        old_eng = maacore.Engine

        class Boom(Exception):
            pass

        class FakeEng:
            def __init__(self, d, on_event=None):
                raise Boom(d)

        maacore.Engine = FakeEng
        try:
            try:
                maaplan.run_core({'maaDir': r'D://MAA-B', 'profile': 'b服',
                                  'adbAddress': 'emulator-5556',
                                  'tasks': ['startup']}, tid=None, timeout=5)
            except Boom:
                pass
            except Exception:
                pass
        finally:
            maacore.Engine = old_eng
        assert seen and seen[0][1] == 'b服', seen
    finally:
        maaplan._connection = old_conn

    # skills 侧：每个 spec 都带 profile / adbAddress
    assert skills._profile_kw('nope.json') == {}, skills._profile_kw('nope.json')
    assert skills._addr_kw('nope.json') == {}
    skills._ADDR.map = {'x.json': 'emulator-5556'}
    try:
        assert skills._addr_kw('x.json') == {'adbAddress': 'emulator-5556'}
        assert skills._strict_addr('x.json') is True
        assert skills._strict_addr('nope.json') is False
    finally:
        skills._ADDR.map = {}

    # ---- ③ 点名了设备就不许 adb 自检偷偷换一台 ----
    def fake_adb(touch):
        def run(args, timeout=20):
            if args[0] == 'get-state':
                # 只有 5554 那台真的通：5556 连不上时，严格模式必须停手
                return b'device' if touch.address == 'emulator-5554' else b''
            return b'List of devices\nemulator-5554\tdevice\n'
        return run

    t = stagenav.Touch('adb', 'emulator-5556', strict=True)
    t._run = fake_adb(t)
    ok, why = t.ready()
    assert not ok and t.address == 'emulator-5556', (ok, why, t.address)
    assert 'emulator-5554' in why, why          # 把在线设备列出来，便于排查
    t2 = stagenav.Touch('adb', 'emulator-5556')
    t2._run = fake_adb(t2)
    ok2, why2 = t2.ready()
    assert ok2 and t2.address == 'emulator-5554', (ok2, why2, t2.address)

    # ---- ④ 点名地址参与分组：plan_groups 认 r['address'] ----
    rows = [{'file': 'a.json', 'name': 'A', 'maaDir': r'D://MAA-A',
             'address': 'emulator-5556'},
            {'file': 'b.json', 'name': 'B', 'maaDir': r'D://MAA-A'}]
    old_conn2 = maaplan._connection
    maaplan._connection = lambda d, p=None: {'adb_path': 'adb',
                                            'address': 'emulator-5554',
                                            'config': 'General', 'touch': 'MiniTouch',
                                            'maa_dir': d}
    try:
        groups = maaplan.plan_groups(rows, {'maaDir': r'D://MAA-A'})
        assert len(groups) == 2, groups
        assert sorted(g['address'] for _k, g in groups) == ['emulator-5554',
                                                            'emulator-5556'], groups
    finally:
        maaplan._connection = old_conn2

    # ---- ⑤ 任务日志落盘：窗口关了也能查「第二组到底跑没跑」----
    tid = tasks.create('B53 落盘测试', lambda: tasks.log(
        threading.current_thread().name.replace('task-', '', 1), 'hello-5556'))
    for _ in range(200):
        s = tasks.get(tid)
        if s and s['status'] != 'running':
            break
        time.sleep(0.02)
    path = os.path.join(settings.DEBUG_DIR, 'tasks', '%s.log' % tid)
    assert os.path.isfile(path), path
    text = io.open(path, encoding='utf-8').read()
    assert 'hello-5556' in text and 'B53 落盘测试' in text, text

    # ---- ⑥ 组线程崩了要留痕（daemon 线程静默死掉＝用户看到的「没动静」）----
    from core import accounts
    accounts.save_account('b53.json', {
        'account': {'uid': 'b53', 'nickName': '落盘号',
                    'channelName': '官服', 'game': 'arknights'},
        'maa': {'dir': r'D://MAA-B', 'profile': ''}})
    old_skills = dict(skills.SKILLS)
    old_ensure = skills.envcheck.ensure
    skills.SKILLS['wakeup'] = ('唤醒', lambda p, log, tid=None: {'ok': True})
    skills.envcheck.ensure = lambda *a, **k: (_ for _ in ()).throw(
        RuntimeError('B53 故意让这一组炸'))
    try:
        tid2 = skills.run_batch(['b53.json'], [{'skill': 'wakeup'}],
                                emulators={'b53.json': 'emulator-5556'})
        for _ in range(300):
            s = tasks.get(tid2)
            if s and s['status'] != 'running':
                break
            time.sleep(0.02)
        logs = (s or {}).get('logs') or []
        assert any('出错' in x for x in logs), logs
    finally:
        skills.SKILLS.clear()
        skills.SKILLS.update(old_skills)
        skills.envcheck.ensure = old_ensure


def _fake_screen(tmp, items):
    """拼一张 1920×1080 的灰底假截图，把模板按 (x, y, 模板名) 贴上去

    ``items`` 里的坐标是 **1920 口径左上角**。返回 PNG bytes。
    """
    from PIL import Image
    im = Image.new('RGB', (1920, 1080), (58, 62, 74))
    for x, y, name in items:
        tpl = Image.open(eventnav_tpl(name)).convert('RGB')
        im.paste(tpl, (int(x), int(y)))
    buf = io.BytesIO()
    im.save(buf, 'PNG')
    return buf.getvalue()


def eventnav_tpl(name):
    from core import eventnav
    p = eventnav._tpl_path(name)
    assert p and os.path.isfile(p), '模板丢了：%s' % name
    return p


def check_nav_from_stage_list(tmp):
    """B54：导航的起点可能是任意一页——不盲点终端大卡、提示条走定点比对

    2026-11-22 实测链：连跑多关 → 起点是上一关的关卡列表 → 盲点终端大卡戳到
    关卡卡片上；同时活动提示条用整屏搜索会锁错位置，日志报「点了六次终端大卡
    都看不到提示条」。这里全用合成图钉住，不碰真机。
    """
    _reset_config(tmp)
    from core import eventnav, stagenav

    # ---- ① 活动提示条：定点比对准，整块挪走就不认 ----
    # 2026-12-16 起 DS 结束：入口换成终端页 ATTENTION 区第一格的「作战已结束」
    # 卡片（DS_card.png 412×164；roi 左上角 1280 口径 (620,86) → 1920 (930,129)，
    # 中心 (1137, 211)）。整块插画 + 灰条一起认，左栏数字倒计时不抠进来
    ok, sc, ex, ey = eventnav._entry_here(
        _fake_screen(tmp, [(931, 129, 'DS_card.png')]),
        eventnav.ENTRIES['DS']['entry'])
    assert ok and sc < 3, (ok, sc)
    assert abs(ex - 1137) <= 3 and abs(ey - 211) <= 3, (ex, ey)

    ok, sc, _, _ = eventnav._entry_here(
        _fake_screen(tmp, [(700, 300, 'DS_card.png')]),
        eventnav.ENTRIES['DS']['entry'])
    assert not ok, '卡片挪到别处就不该认'

    # 别的图贴到同一片区域去比，分数要高得多
    ok2, sc2, _, _ = eventnav._entry_here(
        _fake_screen(tmp, [(931, 129, 'DS_logo.png')]),
        eventnav.ENTRIES['DS']['entry'])
    assert not ok2 and sc2 > eventnav._ENTRY_MAX, (ok2, sc2, sc)

    # ---- ② 不在主界面系时不许点「终端」大卡，先退 ----
    taps, backs = [], []

    class FakeTouch:
        def __init__(self, data):
            self.data = data
        def shot(self):
            return self.data
        def tap(self, x, y):
            taps.append((x, y))
            return True
        def tap_px(self, px, py):
            taps.append((px, py))
            return True
        def back(self):
            backs.append(1)
            return True
        def esc(self):
            backs.append('esc')
            return True
        def heal(self):
            return True

    on_map = _fake_screen(tmp, [(1510, 825, 'DS_zone.png')])  # 有「美梦时间」= 活动主页
    old_at_home, old_to_home = stagenav.at_home, eventnav._to_home
    stagenav.at_home = lambda t: False
    logs = []
    eventnav._to_home = lambda touch, log, rounds=5: (
        backs.append('home') or log('B54：退主界面') or False)
    try:
        data, x, y, sc = eventnav._to_terminal(
            FakeTouch(on_map), eventnav.ENTRIES['DS']['entry'], logs.append)
        assert not data, '一直退不回主界面就该老实返回空'
        assert not taps, ('不在主界面还点了坐标（会戳到关卡卡片）：%s' % taps)
        assert backs.count('home') >= 1, backs
        assert any('退回主界面' in x for x in logs), logs
    finally:
        stagenav.at_home, eventnav._to_home = old_at_home, old_to_home

    # 在主界面系上：点一次终端大卡就到位（入口一开始就可见时一次都不点）
    # 2026-12-16 起 DS 的入口是终端页 ATTENTION 卡片（DS_card.png），不是横幅了
    home = _fake_screen(tmp, [(931, 129, 'DS_card.png')])
    del taps[:]
    stagenav.at_home = lambda t: True
    try:
        data, x, y, sc = eventnav._to_terminal(
            FakeTouch(home), eventnav.ENTRIES['DS']['entry'], lambda *_: None)
        assert data and not taps, (len(data or b''), taps)
    finally:
        stagenav.at_home = old_at_home

    # ---- ③ 已经在活动地图上 → 不要再回主界面 ----
    # 2026-12-16 DS 结束后 map 锚换成活动主页左下角的活动 logo（DS_logo.png），
    # 不再是散点关卡图上的「小仙女们的赠礼」（那个只在地图页有）。
    on_ds_map = _fake_screen(tmp, [(210, 845, 'DS_logo.png')])
    del taps[:], backs[:]
    stagenav.at_home = lambda t: False
    try:
        got = eventnav._near_map(FakeTouch(on_ds_map),
                                 eventnav.ENTRIES['DS'], lambda *_: None)
        assert got, '活动 logo 在，就该判定「已经在活动地图上」'
        assert not backs, ('在地图上还按了返回键：%s' % backs)
        # 只有「美梦时间」节点、没有活动 logo = 不是结束后的那个页面，不能当在图上
        got2 = eventnav._near_map(FakeTouch(on_map),
                                  eventnav.ENTRIES['DS'], lambda *_: None)
        assert not got2, '没有 map 锚的页面不能判成「已经在活动地图上」'
    finally:
        stagenav.at_home = old_at_home

    # 关卡列表（probe 也判 map，但认不到分区节点）→ 只允许按一下返回，不许点坐标
    plain = _fake_screen(tmp, [])
    del taps[:], backs[:]
    got = eventnav._near_map(FakeTouch(plain), eventnav.ENTRIES['OS'],
                             lambda *_: None)
    assert not got, '认不到分区节点就不该当自己在活动地图上'
    assert backs == [1], backs
    assert not taps, taps

    # ---- ④ probe_bytes 和 probe 同一套判定（调用方手上有帧时省一次截图）----
    def fake_probe(data):
        return stagenav.probe(FakeTouch(data))

    for data in (on_map, home, plain):
        assert stagenav.probe_bytes(data) == fake_probe(data)

    # ---- ⑤ 整屏匹配仍认得出（粗扫留前 3 名以后别把单峰场景搞歪）----
    x, y, sc = stagenav.find_card_bytes(
        _fake_screen(tmp, [(1303, 769, 'OS_z1.png')]),
        eventnav_tpl('OS_z1.png'))
    assert sc < 3, sc
    # 合成图的底色是纯灰、模板外沿也偏灰，允许几个像素的位置松弛
    assert abs(x - 1388) <= 8 and abs(y - 894) <= 8, (x, y)


def check_task_log_isolation(tmp):
    """右栏日志按账号分栏 + 多开子进程日志前缀（2026-11-22）

    两件用户报的问题都钉在这里，全用合成数据、不碰真机：

      - 「右边日志都消失了」：``tasks.get()`` 把文件句柄带出去，``/api/task``
        序列化直接 500，前端每 700ms 收到一次失败，右栏只剩一行任务名；
      - 「日志只在自己的 tab 里」：多开两组的日志 tail 到同一个任务，没有
        ``[昵称]`` 前缀的行前端只能当公共行，官服 tab 混进 B 服那台进度。
    """
    _reset_config(tmp)
    from core import accounts, multiproc, tasks

    p = '[abc示例#0384]'
    dec = tasks._decorate
    assert dec('MaaCore v6.23.0 已加载', p) == p + ' MaaCore v6.23.0 已加载'
    assert dec('[组 emulator-5556] 开始：MAA -1', p) == p + ' 开始：MAA -1'
    assert dec('[示例昵称#6408] 排队（官服）', p) == '[示例昵称#6408] 排队（官服）'
    assert dec('[MAA] 事件', p) == '[MAA] 事件'
    assert dec('裸行', '') == '裸行'

    tid = tasks.create('前缀任务', owners=['a.json'], prefix=p)
    tasks.log(tid, '模拟器已连接')
    tasks.log(tid, '[组 emulator-5556] 开始')
    t = tasks.get(tid)
    assert t['logs'] == [p + ' 模拟器已连接', p + ' 开始'], t['logs']
    # /api/task 直接 json.dumps(get()) 的结果：内部字段一律不能出去
    assert all(not k.startswith('_') for k in t), sorted(t)
    json.dumps({'ok': True, 'data': t}, ensure_ascii=False)
    assert t['owners'] == ['a.json']
    tasks.finish(tid)

    tid2 = tasks.create('全局任务')       # owners 为空 = 所有 tab 可见
    tasks.finish(tid2)
    ids_a = [x['id'] for x in tasks.for_owner('a.json')]
    ids_z = [x['id'] for x in tasks.for_owner('zzz.json')]
    assert tid in ids_a and tid2 in ids_a, (ids_a, tid, tid2)
    assert tid2 in ids_z and tid not in ids_z, (ids_z, tid, tid2)

    # 一组一个号 → tag 用昵称；多号组不硬塞（每行本来就有各自前缀）
    old = accounts.get_account
    accounts.get_account = lambda f: {'account': {'nickName': 'abc示例#0384'}}
    try:
        assert multiproc.group_tag({'files': ['x.json']}) == 'abc示例#0384'
    finally:
        accounts.get_account = old
    assert multiproc.group_tag({'files': ['a.json', 'b.json']}) == ''

    # 子进程命令 + main.py 入口分支都得在，否则多开会静默退回单进程
    cmd = multiproc.worker_cmd('x.payload')
    assert '--skill-worker' in cmd and cmd[-1] == 'x.payload', cmd
    assert 'python' in cmd[0].lower(), cmd
    src = open(os.path.join(REPO, 'backend', 'main.py'), encoding='utf-8').read()
    assert '--skill-worker' in src and 'skillworker' in src


def check_pages_skills_logs(tmp):
    """B56：页面识别 + 基建确认框 + 多账号默认导航 + MAA 风格日志

    2026-11-22 用户报的四件事：
      ① 判断不出游戏停在哪（主页/设置页/基建确认框都分不清）
      ② 多账号时「已经在关卡列表」以外的场景都要走导航
      ③ 日志不像 MAA（缺「选择干员 / 当前步骤 / 每关完成」）
      ④ skill 架构太散，加一个要改好几处

    这里全用合成图 + 假 Touch，不碰真机、不连模拟器。
    """
    _reset_config(tmp)
    from core import copilot, pages, skills, maaplan, stagenav

    # ---- ① 主页识别：齿轮 + 邮件同时命中才算（设置页只有齿轮） ----
    gear = os.path.join(pages._TPL_DIR, 'home_gear.png')
    mail = os.path.join(pages._TPL_DIR, 'home_mail.png')
    assert os.path.isfile(gear) and os.path.isfile(mail)

    def compose(items, size=(1920, 1080), bg=(58, 62, 74)):
        from PIL import Image
        im = Image.new('RGB', size, bg)
        for p, xy in items:
            im.paste(Image.open(p).convert('RGB'), xy)
        buf = io.BytesIO()
        im.save(buf, 'PNG')
        return buf.getvalue()

    # 贴图坐标跟标定表走（2026-11-24 重标后是 (71,80)/(291,80)）。写死的话
    # 标定一改这里就假红，反而看不出真正的问题。
    gx, gy = pages._HOME_ICONS[0][1]
    mx, my = pages._HOME_ICONS[1][1]
    gear_at = (gx - 28, gy - 28)
    mail_at = (mx - 28, my - 28)
    home = compose([(gear, gear_at), (mail, mail_at)])
    only_gear = compose([(gear, gear_at)])
    only_mail = compose([(mail, mail_at)])
    assert pages.is_home_bytes(home), '两个图标都在还不认主页'
    assert not pages.is_home_bytes(only_gear), '只认到齿轮就当主页（设置页会误判）'
    assert not pages.is_home_bytes(only_mail), only_mail
    assert pages.has_templates()

    # ---- ② 基建退出确认框：左「✕」右「✓」两个白圆钮同时定点命中 ----
    ok_btn = os.path.join(pages._TPL_DIR, 'confirm_ok.png')
    cancel_btn = os.path.join(pages._TPL_DIR, 'confirm_cancel.png')
    assert os.path.isfile(ok_btn) and os.path.isfile(cancel_btn)

    def compose_confirm(icons):
        """按模板自带的相对坐标贴回去，造一张「就是这个弹窗」的帧"""
        from PIL import Image
        im = Image.new('RGB', (1920, 1080), (44, 20, 22))
        for name, (fx, fy) in icons:
            t = Image.open(os.path.join(pages._TPL_DIR, name)).convert('RGB')
            im.paste(t, (int(1920 * fx) - t.width // 2,
                         int(1080 * fy) - t.height // 2))
        buf = io.BytesIO()
        im.save(buf, 'PNG')
        return buf.getvalue()

    confirm = compose_confirm(pages._CONFIRM_ICONS)
    pt = pages.confirm_leave_bytes(confirm)
    assert pt, '两个圆钮都在还不认基建确认框'
    assert abs(pt[0] - round(1920 * pages._CONFIRM_TAP[0])) <= 3, pt
    assert abs(pt[1] - round(1080 * pages._CONFIRM_TAP[1])) <= 3, pt

    assert pages.confirm_leave_bytes(
        compose_confirm(pages._CONFIRM_ICONS[:1])) is None, '只有一个圆钮就认了'
    assert pages.confirm_leave_bytes(home) is None, '主页被当成基建确认框'

    # 老坑回归：一整块红色（关卡列表 / 主页红角标那种）绝不能当确认框。
    # 2026-11-22 真机就是从关卡列表误判过一次，日志里冒出假弹窗。
    from PIL import Image, ImageDraw
    red = Image.new('RGB', (1920, 1080), (40, 44, 52))
    ImageDraw.Draw(red).rectangle([960, 700, 1919, 770], fill=(150, 30, 35))
    buf = io.BytesIO()
    red.save(buf, 'PNG')
    assert pages.confirm_leave_bytes(buf.getvalue()) is None, '整块红色被当成确认框'

    # 兜底路径（打包漏模板时走色彩签名）也要能用
    bar = Image.new('RGB', (1920, 1080), (120, 120, 120))
    dr = ImageDraw.Draw(bar)
    dr.rectangle([0, 682, 959, 800], fill=(30, 30, 30))
    dr.rectangle([960, 682, 1919, 800], fill=(120, 30, 34))
    buf = io.BytesIO()
    bar.save(buf, 'PNG')
    fb = pages._bar_bytes(buf.getvalue())
    assert fb and 960 < fb[0] < 1919 and 700 < fb[1] < 790, fb
    assert pages._bar_bytes(home) is None, '主页触发了兜底签名'

    # ---- ③ to_home：认到主页就停手，先按返回；确认框要点红条不是按返回 ----
    class FakeTouch:
        def __init__(self, frames):
            self.frames = frames
            self.i = 0
            self.backs = 0
            self.taps = []

        def shot(self):
            return self.frames[min(self.i, len(self.frames) - 1)]

        def back(self):
            self.backs += 1
            self.i += 1

        def esc(self):
            self.i += 1

        def tap(self, *a):
            self.taps.append(a)

        def tap_px(self, *a):
            self.taps.append(a)
            self.i += 1

        def heal(self):
            pass

    t = FakeTouch([only_gear, home])
    assert pages.to_home(t, lambda *_: None)
    assert t.backs == 1, ('认到主页后还在按返回', t.backs)

    t2 = FakeTouch([confirm, home])
    assert pages.to_home(t2, lambda *_: None)
    assert t2.backs == 0 and len(t2.taps) == 1, (t2.backs, t2.taps)
    assert abs(t2.taps[0][0] - round(1920 * pages._CONFIRM_TAP[0])) <= 3, t2.taps

    # ---- ④ 默认走导航：单号也要唤醒切号（2026-12-02 用户口径） ----
    one = skills._nav_first([('fight', {'stages': ['1-7']})], False)[0][1]
    assert one.get('wakeup') and one.get('navigate'), one
    many = skills._nav_first([('fight', {'stages': ['1-7']})], True)[0][1]
    assert many.get('wakeup') and many.get('navigate'), many
    for flag in ('assumeStageList', 'noSwitch'):
        keep = skills._nav_first(
            [('fight', {'stages': ['1-7'], flag: True})], True)[0][1]
        assert not keep.get('wakeup'), (flag, keep)

    # ---- ⑤ 注册表：装饰器登记的都在 SKILLS；别名/环境闸自动派生 ----
    assert 'claim' in skills.SKILLS and 'claim' in skills._NEEDS_GAME
    assert 'signin' not in skills._NEEDS_GAME, '签到不该要求开模拟器'
    assert skills.ALIASES.get('扫图') == 'sweep'
    assert [n for n, _ in skills._norm_steps([{'skill': '扫图', 'stage': 'OS'}])] \
        == ['sweep']

    # ---- ⑥ MAA 风格日志：编队 / 选干员 / 当前步骤 / 换关即上一关完成 ----
    logs = []
    state = {'stage': '', 'trail': [], 'nodes': {}, 'deployed': {},
             'actions': {}, 'by_file': {}}

    def ev(what, data):
        maaplan._on_core_event({'kind': 'extra', 'what': what, 'data': data},
                               logs.append, None, state)

    ev('BattleFormation', {'formation': ['芬', '斑点', '黑角']})
    assert '[芬, 斑点, 黑角]' in logs, logs
    ev('BattleFormationSelected', {'selected': '芬'})
    assert '选择干员: 芬' in logs, logs
    ev('CopilotAction', {'action': 'SwitchSpeed'})
    assert '当前步骤: 切换倍速' in logs, logs
    ev('CopilotAction', {'action': 'Deploy', 'target': '黑角'})
    assert '当前步骤: 部署 黑角' in logs, logs
    ev('CopilotAction', {'action': 'SkillDaemon'})
    assert '当前步骤: 开始挂机' in logs, logs

    state['stage'] = 'OS-1'
    ev('CopilotListLoadTaskFileSuccess', {'file_name': 'OS-2_123.json'})
    assert '✓ OS-1 完成' in logs, logs
    assert state['stage'] == 'OS-2', state

    # ---- ⑤ 回调码：MaaCore 5.x/6.x 的子任务是 20000 段 ----
    # 这一段是 2026-11-22 用户报「战斗日志没有 MAA 那种提示」的真凶：代码里
    # 一直写着 4.x 的 70001/70003，于是任务链级照常显示、逐条步骤全被丢掉。
    from core import maacore
    assert maacore.MSG_SUBTASK_START == 20001, maacore.MSG_SUBTASK_START
    assert maacore.MSG_SUBTASK_COMPLETED == 20002
    assert maacore.MSG_SUBTASK_EXTRA == 20003
    assert maacore.MSG_SUBTASK_ERROR == 20000
    eng = maacore.Engine.__new__(maacore.Engine)    # 不加载核心，只验翻译层

    node = eng._translate(maacore.MSG_SUBTASK_START,
                          {'taskchain': 'Copilot', 'first': ['Copilot@BattleStartPre']})
    assert node and node['kind'] == 'node' and node['sub'] == 'Copilot@BattleStartPre', node
    assert maaplan._subtask_label(node['sub']) == '开始编队'
    old = eng._translate(70001, {'taskchain': 'Copilot', 'first': ['BattleStartAll']})
    assert old and old['sub'] == 'Copilot@BattleStartAll', old
    ext = eng._translate(maacore.MSG_SUBTASK_EXTRA,
                         {'taskchain': 'Copilot', 'what': 'CopilotAction',
                          'details': {'action': 'Deploy', 'target': '芬'}})
    assert ext and ext['kind'] == 'extra' and ext['what'] == 'CopilotAction', ext
    assert eng._translate(70003, {'taskchain': 'Copilot', 'what': 'BattleFormation',
                                  'details': {'formation': ['芬']}})

    serr = eng._translate(maacore.MSG_SUBTASK_ERROR,
                          {'taskchain': 'Copilot', 'first': ['Copilot@WaitUntilEndOfAction']})
    assert serr and serr['kind'] == 'sub_error', serr
    slogs = []
    maaplan._on_core_event(serr, slogs.append, None, {})
    assert any('不是三星' in x for x in slogs), slogs

    # ---- ⑤b 编队缺干员：MaaCore 发 SubTaskError(OperatorMissing)
    #      + **TaskChainStopped**（不是 Error）。2026-11-23 用户排 5 关普通，
    #      实际排成突袭，第二关缺「圣聆初雪」就这么停住；旧代码把 Stopped
    #      一律当 ok=True，run_scatter 于是报「超时 1200 秒」骗了 20 分钟。
    eng.chains, eng.errors, eng._sub_why = [], [], ''
    eng._chain_starts = 0
    serr2 = eng._translate(maacore.MSG_SUBTASK_ERROR,
                           {'taskchain': 'Copilot', 'subtask': 'BattleFormationTask',
                            'why': 'OperatorMissing',
                            'details': {'opers': {'圣聆初雪': [{'name': '圣聆初雪'}]}}})
    assert serr2['why'] == 'OperatorMissing', serr2
    assert serr2['opers'] == ['圣聆初雪'], serr2
    slogs2 = []
    st2 = {}
    maaplan._on_core_event(serr2, slogs2.append, None, st2)
    assert any('缺干员：圣聆初雪' in x for x in slogs2), slogs2
    assert st2['last_sub_opers'] == ['圣聆初雪'], st2
    stop = eng._translate(maacore.MSG_TASK_STOPPED, {'taskchain': 'Copilot'})
    assert stop and stop['kind'] == 'chain_failed', stop
    assert eng.chains[-1]['ok'] is False, eng.chains
    assert eng.chains[-1]['why'] == 'OperatorMissing', eng.chains
    assert maacore.why_cn('OperatorMissing') == '编队缺干员'
    # 正常的 Stop（次数打满 / 理智不足 / 用户按停止）仍然算成功
    stop2 = eng._translate(maacore.MSG_TASK_STOPPED, {'taskchain': 'Copilot'})
    assert stop2['kind'] == 'chain_stop', stop2
    assert eng.chains[-1]['ok'] is True, eng.chains
    # 新任务链开始要清掉上一链的残留 why，别让下一关背锅
    eng._translate(maacore.MSG_SUBTASK_ERROR,
                   {'taskchain': 'Copilot', 'why': 'OperatorMissing'})
    eng._translate(maacore.MSG_TASK_START, {'taskchain': 'Copilot'})
    stop3 = eng._translate(maacore.MSG_TASK_STOPPED, {'taskchain': 'Copilot'})
    assert stop3['kind'] == 'chain_stop', stop3
    # 装置占位那条 ERR 要翻成人话，别让用户以为程序坏了
    from core import maalog
    human = maalog._humanize('asst::BattleProcessTask::to_group Group not found'
                             ' in combat data:  雪崩触发装置')
    assert '雪崩触发装置' in human and '不影响打' in human, human

    # ---- ⑥ 练度修正是顺手补的，不再写进修正说明 ----
    from core import copilot as cpl
    notes = []
    op = {'name': '维什戴尔', 'skill': 1, 'requirements': {'skill_level': 8}}
    cpl._fix_oper(op, {'维什戴尔': (6, 'char_113_cqbw')}, notes)
    assert op['requirements']['elite'] == 2, op
    assert not any('精英' in n for n in notes), notes
    notes = []
    bare = {'name': '某某', 'skill': 2}
    cpl._fix_oper(bare, {'某某': (4, 'char_x')}, notes)
    assert bare['requirements'] == {'elite': 1}, bare
    assert not notes, notes
    # ---- ⑦ 翻车重挂：只换翻车那关，后面的关照原样（2026-11-22 用户口径）----
    # 「更换作业集（只改那关，其他不变，帮我重新挂），然后任务继续」

    class Eng2:
        def __init__(self):
            self.appended, self.chains = [], []

        def append(self, typ, params):
            self.appended.append((typ, params))
            self.chains.append({'chain': typ, 'ok': True, 'stopped': False})

        def start(self):
            return True

        def running(self):
            return False

        def wait(self, timeout=0, poll=0.5):
            return True

        def stop(self):
            pass

    def fake_fetch2(cid):
        cid = int(cid)
        code = {301: 'OS-6', 401: 'OS-6', 302: 'OS-7', 303: 'OS-8'}.get(cid, 'OS-9')
        return ({'stage_name': code}, copilot.DIFF_NORMAL, code, [], True)

    old = (copilot.fetch_prepared, skills._default_maa_dir)
    copilot.fetch_prepared = fake_fetch2
    skills._default_maa_dir = lambda: tmp
    old_leave = maaplan._leave_result
    maaplan._leave_result = lambda *a, **k: True   # 界面点击由 ⑧ 单独测
    try:
        eng = Eng2()
        st = {'stage': 'OS-6',
              'results': [{'stage': 'OS-6', 'ok': False, 'why': '三星',
                           'at': 0, 'cid': 301}],
              'tried': {'OS-6@normal': 301, 'OS-7@normal': 302},
              'by_file': {}, 'cid_of': {}, 'last_log': 0}
        spec = {'copilotList': [
                    {'filename': 'OS-6_301.json', 'stage_name': 'OS-6'},
                    {'filename': 'OS-7_302.json', 'stage_name': 'OS-7'},
                    {'filename': 'OS-8_303.json', 'stage_name': 'OS-8'}],
                'retry': {'maxRounds': 2,
                          'pool': {'OS-6@normal': [301, 401],
                                   'OS-7@normal': [302, 402]}}}
        logs = []
        maaplan._retry_failed(eng, spec, st, logs.append, tmp, time.time() + 600)
        first = eng.appended[0][1]['copilot_list']
        assert [r['stage_name'] for r in first] == ['OS-6', 'OS-7', 'OS-8'], first
        assert first[0]['filename'].endswith('_401.json'), '翻车那关要换作业'
        assert first[1]['filename'].endswith('_302.json'), '没打的关不许换作业'
        assert first[2]['filename'].endswith('_303.json'), first
        assert any('换作业重挂：OS-6' in x for x in logs), logs
        assert any('回关卡界面' in x for x in logs), logs

        # 没有候选也要重挂：同一份再试一次，不许翻车后什么都不做
        eng2 = Eng2()
        st2 = {'stage': 'OS-6',
               'results': [{'stage': 'OS-6', 'ok': False, 'why': '',
                            'at': 0, 'cid': 301}],
               'tried': {'OS-6@normal': 301}, 'by_file': {}, 'cid_of': {},
               'last_log': 0}
        logs2 = []
        maaplan._retry_failed(eng2, {'copilotList': spec['copilotList']},
                              st2, logs2.append, tmp, time.time() + 600)
        assert eng2.appended, '没有 retry 字段也必须重挂一次'
        rows2 = eng2.appended[0][1]['copilot_list']
        assert rows2[0]['filename'].endswith('_301.json'), rows2
        assert any('同一份' in x for x in logs2), logs2
        assert 'OS-6@normal' in (st2.get('same_retry') or []), st2.get('same_retry')

        # 理智不够这类翻车重挂也没用，别烧时间
        eng3 = Eng2()
        st3 = {'results': [{'stage': 'OS-6', 'ok': False, 'why': '理智不够',
                            'at': 0, 'cid': 301}]}
        sw3, mk3 = maaplan._retry_failed(eng3, {'copilotList': spec['copilotList']},
                                         st3, lambda *_: None, tmp,
                                         time.time() + 600)
        assert (sw3, mk3) == ([], None) and not eng3.appended

        # 重挂成功（换到下一关）要在 results 里记 ok，否则下一轮还会再挂
        st4 = {'stage': 'OS-6', 'cur_cid': 301, 'trail': [], 'nodes': {},
               'by_file': {}, 'cid_of': {}, 'results': []}
        maaplan._on_core_event(
            {'kind': 'extra', 'chain': 'Copilot',
             'what': 'CopilotListLoadTaskFileSuccess',
             'data': {'file_name': 'OS-7_302.json', 'stage_name': 'OS-7'}},
            lambda *_: None, None, st4)
        assert any(r.get('ok') and r.get('stage') == 'OS-6'
                   for r in st4['results']), st4['results']
        assert st4['stage'] == 'OS-7', st4['stage']
    finally:
        copilot.fetch_prepared, skills._default_maa_dir = old
        maaplan._leave_result = old_leave
    # ---- ⑧ 翻车后回活动关卡界面：失败只认 MAA 回调 ----
    # 用户 2026-11-22 两句原话：
    #   「失败识别应该以 maa 的失败通知为准，而不是自己识别有没有失败」
    #   「失败后点击屏幕任何位置都能立即返回关卡界面，重新运行作业集，
    #     甚至不需要写导航」
    # 所以结算页那套自识别（先两颗亮星、后来「行动结束」标题）整个删掉了：
    # 失败由 TaskChainError / 子任务失败决定，界面只做「点一下 → 看是不是
    # 活动关卡地图」。
    assert not hasattr(pages, 'is_result_bytes'), '结算页自识别应该删掉'
    assert not hasattr(pages, 'result_cover'), '结算页自识别应该删掉'
    assert not os.path.isfile(os.path.join(pages._TPL_DIR, 'result_title.png'))

    logs8 = []
    st8 = {'stage': 'OS-6', 'results': [],
           'last_sub_error': 'Copilot@WaitUntilEndOfAction'}
    maaplan._on_core_event({'kind': 'chain_failed', 'chain': 'Copilot',
                            'text': '任务失败：Copilot'}, logs8.append, None, st8)
    assert st8['results'] and st8['results'][0]['ok'] is False, st8
    assert '结算不是三星' in st8['results'][0]['why'], st8['results']

    dark = compose([], bg=(30, 32, 40))
    assert stagenav.probe_bytes(dark) == 'map', '深色帧应判成活动关卡地图'

    class FakeTouch2:
        def __init__(self, frames):
            self.frames, self.taps = list(frames), []

        def ready(self):
            return True, 'adb 正常（测试桩）'

        def shot(self):
            return self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]

        def tap(self, x, y):
            self.taps.append((x, y))

    fake = FakeTouch2([dark])
    old_touch = stagenav.Touch

    class _FastTime:                 # 别为了等 1.4 秒让冒烟慢几秒
        @staticmethod
        def sleep(_s):
            return None

        @staticmethod
        def time():
            return 0.0
    old_time = maaplan.time
    maaplan.time = _FastTime
    stagenav.Touch = lambda *a, **k: fake
    logs_lr = []
    try:
        assert maaplan._leave_result(
            {'adb_path': 'x', 'address': 'y'}, {'clientType': 'Official'},
            'OS-6', logs_lr.append), '点一下就该回到活动关卡界面'
        # 第一帧不判（结算页底部也暗，probe 会误判成地图），必须先点一下
        assert len(fake.taps) == 1, fake.taps
        assert fake.taps[0] == maaplan._RESULT_TAP, fake.taps
        assert any('已回到活动关卡界面' in x for x in logs_lr), logs_lr

        # 点满 3 次还不在关卡界面（比如掉到主页）→ 回主页 + 重新导航兜底
        fake3 = FakeTouch2([dark])
        stagenav.Touch = lambda *a, **k: fake3
        old_probe = stagenav.probe_bytes
        stagenav.probe_bytes = lambda d: 'home'
        old_home, old_nav = pages.to_home, maaplan._navigate
        pages.to_home = lambda *a, **k: True
        naved3 = []
        maaplan._navigate = (lambda conn, st, log, client=None, **kw:
                             (naved3.append(st) or (True, 'ok')))
        logs_lr3 = []
        try:
            assert maaplan._leave_result(
                {'adb_path': 'x', 'address': 'y'}, {'clientType': 'Official'},
                'OS-6', logs_lr3.append), logs_lr3
        finally:
            pages.to_home, maaplan._navigate = old_home, old_nav
            stagenav.probe_bytes = old_probe
        assert len(fake3.taps) == 3, fake3.taps
        assert naved3 == ['OS-6'], naved3
        assert any('还不在活动关卡界面' in x for x in logs_lr3), logs_lr3
    finally:
        stagenav.Touch = old_touch
        maaplan.time = old_time


def check_cross_zone_segments(tmp):
    """B57 跨分区分段导航（挂完 OS-10 要先去 EX 区再排 OS-EX-1）

    用户 2026-11-22：「挂完 OS-10 后，没有切换我们的导航到 EX 的关卡界面，
    就直接挂 OS-EX-1 了，导致 MAA 一直找不到 OS-EX-1」。根因是 MaaCore 的多关
    Copilot 只在**当前这一页**上 OCR 找关卡名，它不会点活动地图的分区节点。
    """
    _reset_config(tmp)
    from core import maaplan
    import time as _t

    def segs(codes):
        rows = [{'stage_name': c, 'filename': c + '_1.json', 'is_raid': False}
                for c in codes]
        return maaplan.segments_of(rows)

    # ---- ① 切段规则：同活动不同分区必须分开，同分区必须合并，不许重排 ----
    s = segs(['OS-1', 'OS-2', 'OS-10', 'OS-EX-1', 'OS-EX-2'])
    assert [x['key'] for x in s] == ['OS/base', 'OS/ex'], s
    assert [len(x['rows']) for x in s] == [3, 2], s
    assert (s[0]['from'], s[0]['to']) == ('OS-1', 'OS-10'), s[0]
    assert [x['key'] for x in segs(['OS-EX-1', 'OS-S-1'])] == ['OS/ex', 'OS/s']
    assert len(segs(['OS-1', 'OS-2', 'OS-3'])) == 1, '同分区的关要合成一段'
    inter = segs(['OS-1', 'OS-EX-1', 'OS-2'])
    assert [x['key'] for x in inter] == ['OS/base', 'OS/ex', 'OS/base'], inter
    assert [r['stage_name'] for x in inter for r in x['rows']] == \
        ['OS-1', 'OS-EX-1', 'OS-2'], '不许重排用户选的顺序'
    assert [x['key'] for x in segs(['1-7', '2-1'])] == ['/base'], '主线不切段'
    st = segs(['OS-ST-1', 'OS-1'])
    assert len(st) == 1 and st[0]['key'] == 'OS/base', \
        '剧情关归基础区，口径要和 eventnav.run 一致'
    assert segs([]) == []

    class FakeEng:
        def __init__(self):
            self.appended, self.chains, self.starts = [], [], 0

        def append(self, t, p):
            self.appended.append((t, p))

        def start(self):
            self.starts += 1
            return True

    rows = [{'stage_name': c, 'filename': c + '_1.json', 'is_raid': False}
            for c in ['OS-1', 'OS-2', 'OS-10', 'OS-EX-1', 'OS-EX-2']]
    spec = {'copilotList': rows}
    conn = {'adb_path': 'x', 'address': 'y'}
    old = (maaplan._navigate, maaplan._leave_result, maaplan._wait_run)
    naved, left = [], []
    maaplan._navigate = lambda c, st, log, client=None, strict=False, **kw: (
        naved.append(st) or (True, 'ok'))
    maaplan._leave_result = lambda c, sp, st, log: (left.append(st) or True)
    maaplan._wait_run = lambda eng, total, log, state: True
    try:
        # ---- ② 首段复用已做的导航，只有跨段时才点结算页 + 重新导航 ----
        eng = FakeEng()
        talk = []
        ok = maaplan._run_tail(
            eng, [('Copilot', maaplan._copilot_params(rows, spec))],
            spec, {}, talk.append, conn, 'dir', _t.time() + 3600,
            can_reuse_nav=True)
        assert ok, '分段跑完不该报没跑完'
        assert len(eng.appended) == 2, eng.appended
        assert [len(a[1]['copilot_list']) for a in eng.appended] == [3, 2], \
            eng.appended
        assert naved == ['OS-EX-1'], ('首段应复用已有导航', naved)
        assert left == ['OS-10'], ('段间要先点掉上一段末关的结算页', left)
        assert any('跨 2 个分区' in x for x in talk), talk
        assert any('切到新分区完成' in x for x in talk), talk

        # ---- ③ 段间导航失败不许 raise（前面几关已经打完了）----
        naved.clear()
        left.clear()
        maaplan._navigate = lambda c, st, log, client=None, strict=False, **kw: (
            naved.append(st) or (False, '模拟失败'))
        eng2 = FakeEng()
        talk2 = []
        ok2 = maaplan._run_tail(
            eng2, [('Copilot', maaplan._copilot_params(rows, spec))],
            spec, {}, talk2.append, conn, 'dir', _t.time() + 3600,
            can_reuse_nav=True)
        assert ok2 and len(eng2.appended) == 2, (ok2, eng2.appended)
        assert any('警告' in x and '找不到关卡' in x for x in talk2), talk2

        # ---- ④ 抄作业前面还排了别的任务：首段也必须重新导航 ----
        naved.clear()
        left.clear()
        maaplan._navigate = lambda c, st, log, client=None, strict=False, **kw: (
            naved.append(st) or (True, 'ok'))
        eng3 = FakeEng()
        talk3 = []
        maaplan._run_tail(
            eng3, [('Recruit', {'max_times': 1}),
                   ('Copilot', maaplan._copilot_params(rows, spec))],
            spec, {}, talk3.append, conn, 'dir', _t.time() + 3600,
            can_reuse_nav=True)
        assert naved == ['OS-1', 'OS-EX-1'], ('跑过别的任务后界面不在关卡列表', naved)
        assert [a[0] for a in eng3.appended] == ['Recruit', 'Copilot', 'Copilot'], \
            eng3.appended

        # ---- ⑤ 单分区（普通情况）一次都不多导航 ----
        naved.clear()
        left.clear()
        one = [{'stage_name': c, 'filename': c + '_1.json', 'is_raid': False}
               for c in ['OS-1', 'OS-2']]
        eng4 = FakeEng()
        maaplan._run_tail(
            eng4, [('Copilot', maaplan._copilot_params(one, {'copilotList': one}))],
            {'copilotList': one}, {}, lambda *_: None, conn, 'dir',
            _t.time() + 3600, can_reuse_nav=True)
        assert len(eng4.appended) == 1 and not naved and not left, \
            (eng4.appended, naved, left)
    finally:
        (maaplan._navigate, maaplan._leave_result, maaplan._wait_run) = old



def check_scatter_stages(tmp):
    """B58 散点关卡（S 关）：认格子 → 点进去 → 单作业模式一关一趟

    用户 2026-11-23：OS 的 S 关不在关卡列表里，浮在雪山地图上（左上竖条写着
    「积雪清理系统」）。MaaCore 的 ``ClickStageName`` 只在关卡列表里整屏 OCR，
    这种界面一个都认不出，所以这条路自己点到编队页，再一关排一个 Copilot 任务
    （单作业模式：只给 filename，不给 copilot_list，它就不做导航）。
    """
    _reset_config(tmp)
    import io as _io
    from core import scatter, maaplan, maacore, eventnav, stagenav

    # ---- ① 形状解析：EX / 主线不能被当成 S 关 ----
    assert scatter.has('OS-S-3') and not scatter.has('TL-1'), '活动入口判据不对'
    assert scatter.cell_index('OS-S-3') == 3
    assert scatter.cell_index('OS-EX-1') == 0, \
        'OS-EX-1 被解析成格子 1（会点到 S-1 上）'
    assert scatter.cell_index('1-7') == 0 and scatter.cell_index('OS-1') == 0

    # ---- ② 模板齐全 ----
    lay = scatter.layout_of('OS')
    for key in ('S-1', 'S-2', 'S-3', 'S-4', 'S-5'):
        assert scatter._tpl(lay['cells'][key]['tpl']), '缺格子模板 %s' % key
    for k in ('start', 'raid', 'start_raid', 'formation'):
        assert scatter._tpl(lay[k]), '缺按钮模板 %s' % k

    # ---- ③ 认格子：贴回原位命中；ROI 之外的误命中不算 ----
    from PIL import Image

    def compose(items, size=(1920, 1080), bg=(40, 44, 56)):
        im = Image.new('RGB', size, bg)
        for pth, xy in items:
            im.paste(Image.open(pth).convert('RGB'), xy)
        buf = _io.BytesIO()
        im.save(buf, 'PNG')
        return buf.getvalue()

    poses = {'S-1': (220, 295), 'S-2': (1325, 295), 'S-3': (220, 576),
             'S-4': (1325, 576), 'S-5': (765, 771)}
    tpls = {k: scatter._tpl(lay['cells'][k]['tpl']) for k in poses}
    full = compose([(tpls[k], poses[k]) for k in poses])
    got = scatter.cells_of(full, 'OS')
    assert sorted(got) == ['S-1', 'S-2', 'S-3', 'S-4', 'S-5'], got
    assert scatter.is_here(full, 'OS')
    assert not scatter.has_detail(full, 'OS'), '没打开详情却说有详情面板'
    assert scatter.cells_of(compose([]), 'OS') == {}, '空图也认出了格子'

    # S2 的模板贴到 S5 的位置：ROI 不匹配，必须不算
    wrong = compose([(tpls['S-2'], poses['S-5'])])
    assert 'S-2' not in scatter.cells_of(wrong, 'OS'), \
        'S2 的模板在 S5 的位置也被认成 S2（ROI 没起作用）'

    # ---- ④ 详情面板 / 编队页判据 ----
    detail = compose([(scatter._tpl(lay['start']), (1560, 940))])
    assert scatter.has_detail(detail, 'OS'), '「开始行动」在还说没详情面板'
    form = compose([(scatter._tpl(lay['formation']), (1288, 16))])
    assert scatter.in_formation(form, 'OS'), '「快捷编队」在还说不在编队页'
    assert not scatter.in_formation(compose([]), 'OS')

    # ---- ⑤ 单作业模式的参数：只给 filename，不给 copilot_list ----
    row = {'filename': 'X:/copilot/OS-S-1_1.json',
           'stage_name': 'OS-S-1', 'is_raid': True}
    prm = maaplan._single_params(row, {'copilot': {'formation': True}})
    assert 'copilot_list' not in prm, '单作业模式不能带 copilot_list（会走导航）'
    assert prm['filename'] == row['filename']
    assert prm['formation'] is True

    # ---- ⑥ run_scatter 的循环：每个格子一趟，未被解锁/点不开就跳过 ----
    class FakeTouch:
        def __init__(self, *a, **k):
            self.taps = []
            self._shot = b'frame'

        def ready(self):
            return True, 'adb 正常（测试桩）'

        def shot(self):
            return self._shot

        def tap_px(self, x, y):
            self.taps.append((x, y))

        def tap(self, x, y):
            self.taps.append((x, y))

    class FakeEng:
        # ④ 用：模拟「用户点了停止挂机」——wait 返回 False，且引擎被标记 stopped
        user_stop = False

        def __init__(self, *a, **k):
            self.appended, self.starts, self.chains = [], 0, []
            self.stopped = False

        def open(self):
            return self

        def connect(self, *a, **k):
            return True

        def append(self, typ, params):
            self.appended.append((typ, params))
            return len(self.appended)

        def start(self):
            self.starts += 1
            return True

        def wait(self, timeout=None, poll=1.0):
            if FakeEng.user_stop:
                self.stopped = True
                return False
            return True

        def stop(self):
            self.stopped = True

        def close(self):
            pass

    old = (stagenav.Touch, maacore.Engine, eventnav.run,
           scatter.is_here, scatter.cells_of, scatter.open_stage,
           scatter.back_to_cells, maaplan._connection)
    opened, bad = [], []

    def fake_open(touch, pre, key, raid, log=None, pos=None, timeout=12.0):
        opened.append((key, raid))
        if (key, raid) in bad:
            return False, '没点开（测试桩）'
        return True, ''

    stagenav.Touch = FakeTouch
    maacore.Engine = FakeEng
    # 冒烟环境没有真的 MAA 目录，连接参数直接给一份（不然 _connection 会去读
    # <maaDir>/config/gui.new.json 然后抛 FileNotFoundError）
    maaplan._connection = lambda d, profile=None: {
        'adb_path': 'adb', 'address': '127.0.0.1:5555',
        'config': 'General', 'touch': 'MiniTouch', 'maa_dir': d}
    eventnav.run = lambda *a, **k: (True, 'ok')
    scatter.open_stage = fake_open
    scatter.back_to_cells = lambda *a, **k: True
    try:
        # ① 三关连着跑：S1 普通 → S1 突袭 → S2 普通
        cells = {'S-1': (430, 385), 'S-2': (1535, 385)}
        scatter.is_here = lambda d, p: True
        scatter.cells_of = lambda d, p: dict(cells)
        spec = {'maaDir': tmp,
                'copilot': {'formation': True},
                'copilotList': [
                    {'filename': 'a.json', 'stage_name': 'OS-S-1',
                     'is_raid': False},
                    {'filename': 'b.json', 'stage_name': 'OS-S-1',
                     'is_raid': True},
                    {'filename': 'c.json', 'stage_name': 'OS-S-2',
                     'is_raid': False}]}
        r1 = maaplan.run_scatter(spec, tid=None, timeout=600)
        assert r1['ok'], r1
        assert opened == [('S-1', False), ('S-1', True), ('S-2', False)], opened
        assert r1['stage_trail'] == ['OS-S-1', 'OS-S-1(突袭)', 'OS-S-2'], \
            r1['stage_trail']

        # ② 界面上没有这个按钮（没解锁）→ 跳过，不排作业
        opened.clear()
        cells = {'S-1': (430, 385)}
        spec2 = dict(spec, copilotList=[
            {'filename': 'd.json', 'stage_name': 'OS-S-4', 'is_raid': False},
            {'filename': 'e.json', 'stage_name': 'OS-S-1', 'is_raid': False}])
        r2 = maaplan.run_scatter(spec2, tid=None, timeout=600)
        assert opened == [('S-1', False)], opened
        assert r2['stage_trail'] == ['OS-S-1'], r2['stage_trail']

        # ③ 点开了但没进编队（理智不够/未开放）→ 记进失败，接着跑下一关
        opened.clear()
        bad.clear()
        bad.append(('S-2', False))
        cells = {'S-1': (430, 385), 'S-2': (1535, 385)}
        spec3 = dict(spec, copilotList=[
            {'filename': 'f.json', 'stage_name': 'OS-S-2', 'is_raid': False},
            {'filename': 'g.json', 'stage_name': 'OS-S-1', 'is_raid': False}])
        r3 = maaplan.run_scatter(spec3, tid=None, timeout=600)
        assert not r3['ok'], r3
        assert r3['stages_failed'][0]['stage'] == 'OS-S-2', r3
        assert r3['stage_trail'] == ['OS-S-1'], r3['stage_trail']
        # 作业行先按推图顺序排（2026-12-02）：S-1 在 S-2 前面，哪怕接口给的
        # 是 S-2 先。S-2 点开了没进编队 → 记失败，S-1 照打
        assert opened == [('S-1', False), ('S-2', False)], opened

        # ④ 用户点「停止挂机」：绝不是超时、也不记失败。
        #    2026-11-23 用户手动暂停，日志写「这一关超时（1200 秒）」——
        #    他当场质疑「前后矛盾」。停就是停，剩下的关不打了。
        opened.clear()
        bad.clear()
        FakeEng.user_stop = True
        cells = {'S-1': (430, 385), 'S-2': (1535, 385)}
        logs4 = []
        spec4 = dict(spec, copilotList=[
            {'filename': 'h.json', 'stage_name': 'OS-S-1', 'is_raid': False},
            {'filename': 'i.json', 'stage_name': 'OS-S-2', 'is_raid': False}])
        r4 = maaplan.run_scatter(spec4, tid=None, timeout=600)
        FakeEng.user_stop = False
        assert r4['ok'], r4
        assert r4['paused'] == '手动停止', r4
        assert r4['stages_failed'] == [], r4
        assert not r4['timed_out'], r4
        assert opened == [('S-1', False)], opened
    finally:
        (stagenav.Touch, maacore.Engine, eventnav.run,
         scatter.is_here, scatter.cells_of, scatter.open_stage,
         scatter.back_to_cells, maaplan._connection) = old


def check_pause_stops(tmp):
    """B66 暂停要真的停住：按账号记账 + 段/步骤循环收手

    2026-11-24 用户报「账号我按了暂停，但是流程和 maacore 好像不会停」：
    日志里第 1 段已经写了「已停止（你按了停止），不再往下排」，接着第 2/3 段
    又把 EX 的作业一份份排了上去。原因是 AsstStop 只停**当前那一条链**，
    上层的段循环（扫图的 base→EX→S、周目、多账号排队）完全不知道用户按了停。

    修法：用户按停止时先按账号记一笔（``maacore.request_stop``），引擎照常
    叫停；段循环/步骤循环在每段开头查 ``stop_requested`` 就收手。
    **必须按账号判**——停甲号不许把乙号一起停掉（用户口径「别的账号没动」）。
    """
    _reset_config(tmp)
    from unittest import mock

    from core import maacore, settings, skills

    maacore.clear_stop(None)

    # ---- 1) 记账按账号隔离：停 A 不碰 B ----
    assert maacore.request_stop(['甲号.json']) == 1
    assert maacore.stop_requested('甲号.json') is True
    assert maacore.stop_requested('甲号') is True          # 不带扩展名也对得上
    assert maacore.stop_requested('乙号.json') is False    # 别的号绝不受影响
    maacore.clear_stop(['甲号.json'])
    assert maacore.stop_requested('甲号.json') is False

    # ---- 2) 全停（stop_all_live 那条路）----
    maacore.request_stop(None)
    assert maacore.stop_requested('随便哪个号.json') is True
    maacore.clear_stop(None)
    assert maacore.stop_requested('随便哪个号.json') is False

    # ---- 3) stop_live 先记账再叫停 ----
    # 用户按的时机常常正好是「段与段之间」，那会儿一个活引擎都没有，
    # 只靠 AsstStop 的话下一段照排（就是用户看到的现象）。
    assert maacore.stop_live(['丙号.json']) == 0
    assert maacore.stop_requested('丙号.json') is True
    assert maacore.stop_requested('丁号.json') is False
    maacore.clear_stop(None)

    # ---- 4) 多账号排队：停掉的号只停自己，后面排队的号照跑 ----
    cfg = settings.CONFIG_DIR
    os.makedirs(cfg, exist_ok=True)
    for nm in ('甲号', '乙号'):
        with io.open(os.path.join(cfg, nm + '.json'), 'w', encoding='utf-8',
                     newline='') as fh:
            json.dump({'account': {'uid': '1', 'nickName': nm,
                                   'channelName': '官服'}, 'maa': {}}, fh,
                      ensure_ascii=False)

    said, seen, results = [], [], {}

    def fake_call(name, p, log, tid=None):
        who = os.path.basename(str(p.get('account') or ''))
        seen.append(who)
        if who.startswith('甲号'):
            maacore.request_stop(['甲号.json'])     # 甲号第一步跑到一半按了停
        return {'ok': True}

    g = {'files': ['甲号.json', '乙号.json'], 'dir': '', 'address': '',
         'profile': '', 'override': False}
    steps = [('signin', {}), ('signin', {}), ('signin', {})]
    with mock.patch.object(skills, '_call_skill', fake_call):
        skills._run_group(g, steps, {}, said.append, results,
                          threading.Lock(), tid='t')
    maacore.clear_stop(None)

    jia = results.get('甲号.json') or {}
    assert jia.get('ok') is False, jia
    assert len(jia.get('steps') or []) == 2, jia        # 1 步 + 一条「用户停止」
    assert jia['steps'][-1].get('why') == '用户停止', jia
    yi = results.get('乙号.json') or {}
    assert yi.get('ok') is True, yi                     # 乙号一点没被打断
    assert len(yi.get('steps') or []) == 3, yi
    assert any('这个号剩下的' in str(x) for x in said), said


def _grid_frame(cards, width=1920, height=1080):
    """合成一帧「乐章收录」网格：暗底 + 顶部标题条 + 目标卡片原位贴上去

    用真模板贴，所以定点比对必然是 0 分；行间暗带的位置由 ``cards`` 的 y 决定。
    顶部那条亮色是模拟「Main Story / 主题曲」标题区——没有它，第 1 章卡上方
    就是一整片 261px 的暗区，超过行暗带的上限（250）反而检不出来，跟真机不符。
    """
    from PIL import Image
    from core import mainnav
    im = Image.new('RGB', (width, height), (20, 20, 20))
    im.paste(Image.new('RGB', (width, 70), (150, 150, 150)), (0, 0))
    for ep, (x, y) in cards:
        t = Image.open(mainnav.tpl_of(ep)).convert('RGB')
        im.paste(t, (x, y))
    buf = io.BytesIO()
    im.save(buf, 'PNG')
    return buf.getvalue()


def _home_frame(mail_at=None):
    """合成一帧主页左上角图标（默认按 ``pages._HOME_ICONS`` 的标定贴）"""
    from PIL import Image
    from core import pages
    im = Image.new('RGB', (1920, 1080), (30, 30, 30))
    for name, (cx, cy) in pages._HOME_ICONS:
        if mail_at and name == 'home_mail.png':
            cx, cy = mail_at
        t = pages._tpl(name)
        assert t is not None, name
        t = t.convert('RGB')
        im.paste(t, (cx - t.width // 2, cy - t.height // 2))
    buf = io.BytesIO()
    im.save(buf, 'PNG')
    return buf.getvalue()


def check_mainstory_nav(tmp):
    """B67 主线导航：章号 → 网格格子 → 点卡 → 「前往章节」

    2026-11-24 用户标注的四步（终端 → 曲谱 → 乐章收录 → 默认进度）和活动卡
    导航共用同一段，之后分岔：主线 18 张卡的位置在网格最顶上、固定 5 列，
    按章号能算出来，所以不用像活动卡那样整页翻；点开是章节详情页，还得再点
    一次右下「前往章节」。

    这里钉住四件事：
      1. 代号解析（``15-3`` / ``0-11`` / 突袭 ``H15-1`` 都算主线，活动代号不算）；
      2. 18 张整卡模板齐全（缺一张就是「第 N 章导航失败」）；
      3. 格子定位：行靠「行间暗带」找、卡靠整卡定点比对认，别的章不会被认成它；
      4. ``goto_stage_list`` 把主线分给 mainnav，活动代号照旧走老路径。
    """
    from PIL import Image
    from core import mainnav, stagenav

    # ① 代号 → 章号
    assert mainnav.episode_of('15-3') == 15
    assert mainnav.episode_of('0-11') == 0
    assert mainnav.episode_of('17-4') == 17
    assert mainnav.episode_of('H15-1') == 15, '突袭关也属于这一章'
    for bad in ('GT-1', 'MN-1-7', 'TR-1', 'EP-1', '18-1', '17', ''):
        assert mainnav.episode_of(bad) is None, bad

    # ② 18 张整卡模板都在、尺寸一致（1920 口径按白边框裁的 265×265）
    assert len(mainnav.EPISODES) == 18
    for ep in range(18):
        p = mainnav.tpl_of(ep)
        assert p, '第 %02d 章没有卡片模板' % ep
        assert Image.open(p).size == (265, 265), p

    # ③ 网格定位：第 0 章在第 1 行第 1 列、第 17 章在第 2 行第 3 列
    frame = _grid_frame([(0, (100, 261)), (5, (1360, 261)), (17, (730, 576))])
    im = Image.open(io.BytesIO(frame)).convert('L')
    rows = mainnav._rows_of(im)
    assert any(abs(r - 261) <= 3 for r in rows), rows
    assert any(abs(r - 576) <= 3 for r in rows), rows
    tpl17 = Image.open(mainnav.tpl_of(17)).convert('L')
    sc, x, y = mainnav._best_in(frame, tpl17)
    assert sc <= mainnav._MAX_SCORE, sc
    assert abs(x - 862) <= 2 and abs(y - 708) <= 2, (x, y)

    # ④ 最像的别的章也不许放行（EP00 / EP01 都是「黑暗时代」，实测 22.6 分）
    tpl01 = Image.open(mainnav.tpl_of(1)).convert('L')
    sc2, _, _ = mainnav._best_in(frame, tpl01)
    assert sc2 > mainnav._MAX_SCORE, sc2

    # ⑤ 分派：主线交给 mainnav，活动代号不碰它
    calls = []
    old_run = mainnav.run
    old_story = stagenav.goto_story_activity
    mainnav.run = lambda t, code, log=None: (calls.append(code), (True, 'stub-main'))[1]
    stagenav.goto_story_activity = lambda *a, **k: (True, 'stub-activity')
    try:
        ft = _FakeTouch([_plain_frame()])
        ok, why = stagenav.goto_stage_list(ft, '17-3', lambda *_: None)
        assert calls == ['17-3'], calls
        assert why == 'stub-main', why
        ok, why = stagenav.goto_stage_list(ft, 'GT-1', lambda *_: None)
        assert calls == ['17-3'], '活动代号被主线导航接管了'
        assert why == 'stub-activity', why
    finally:
        mainnav.run = old_run
        stagenav.goto_story_activity = old_story

    # ⑥ 主页图标标定（2026-11-24 重标）：按标定位置贴得出来就认主页；
    #    邮件图标挪回旧坐标（2026-11-22 那份错的）就认不出——这条防的是
    #    「坐标又跟真实 UI 脱节，所有回主页的导航退化成一味按 ESC」。
    from core import pages
    assert pages.is_home_bytes(_home_frame()) is True
    assert pages.is_home_bytes(_home_frame(mail_at=(188, 32))) is False


def _diff_frame(mode='', open_bar=False, popup=False,
                modes=('story', 'normal', 'hard')):
    """合成一帧「主线关卡列表」：收起态的难度文字 / 展开的 tab 栏 / 确认弹窗

    模板就是从真机 1920×1080 截图上原位裁的，所以贴回原位再认，分数必须是 0。
    """
    from PIL import Image
    from core import mainnav
    im = Image.new('RGB', (1920, 1080), (18, 22, 26))
    d = mainnav._tpl_dirs()[0]
    if popup:
        im.paste(Image.open(os.path.join(d, 'pop_title.png')).convert('RGB'),
                 (mainnav._POP_TITLE[0], mainnav._POP_TITLE[1]))
        for key in ('story', 'normal'):
            head = mainnav._POP_HEAD.get(key)
            if head and key in modes:
                im.paste(Image.open(os.path.join(d, 'pop_%s.png' % key)
                                    ).convert('RGB'), (head[0], head[1]))
    elif open_bar:
        im.paste(Image.open(os.path.join(d, 'tab_info.png')).convert('RGB'),
                 (mainnav._TAB_INFO[0], mainnav._TAB_INFO[1]))
    elif mode:
        im.paste(Image.open(os.path.join(d, 'mode_%s.png' % mode)).convert('RGB'),
                 (mainnav._MODE_LABEL[0], mainnav._MODE_LABEL[1]))
    buf = io.BytesIO()
    im.save(buf, 'PNG')
    return buf.getvalue()


class _ModeTouch(object):
    """假的「作战环境」界面：点按钮展开 → 点 tab 切档 → 该弹窗的档弹一下

    行为照真机来：收起态点按钮是**展开**，展开态点按钮会选中第一个 tab（所以
    程序不能再拿按钮当「收起/展开」用）；切换成功后 tab 栏自动收起。
    """

    def __init__(self, mode='normal', modes=('story', 'normal', 'hard'),
                 popup_on=(), open_bar=False):
        self.mode = mode
        self.modes = tuple(modes)
        self.popup_on = tuple(popup_on)
        self.open = bool(open_bar)
        self.pending = ''
        self.taps = []

    def shot(self):
        if self.pending:
            return _diff_frame(popup=True, modes=self.modes)
        return _diff_frame(mode='' if self.open else self.mode,
                           open_bar=self.open, modes=self.modes)

    def tap_px(self, x, y):
        from core import mainnav
        self.taps.append((x, y))
        if self.pending:
            key = 'story' if x < 960 else 'normal'     # 弹窗：左剧情 右标准
            if key == self.pending:
                self.mode = key
            self.pending = ''
            self.open = False
            return True
        if not self.open:
            self.open = True
            return True
        key = min(('story', 'normal', 'hard'),
                  key=lambda k: abs(mainnav._MODE_TAB[k] - x))
        if key not in self.modes:
            return True
        if key in self.popup_on:
            self.pending = key
            self.open = False
        else:
            self.mode = key
            self.open = False
        return True

    def size(self):
        return (1920, 1080)


def check_story_difficulty(tmp):
    """B68 主线作战环境（剧情 / 标准 / 磨难）：认得出、切得对、不误切

    用户 2026-11-24 讲的三档：第 9 章两档（剧情体验 / 标准实战，标准这档有
    突袭关），第 10~14 章三档（多一档磨难险地），0~8 / 15~17 章没有这条栏。

    钉住五件事：
      1. 难度写法（剧情 / 标准 / 磨难 / story / hard…）都能翻成内部 key；
      2. 只有 9（两档）和 10~14（三档）能切，别的章一档都没有；
      3. 左下角那行字认得出是哪一档，**认成别的档不行**（三张模板互相比）；
      4. 切档：收起点按钮展开 → 点 tab；已经展开就直接点 tab；
         第 9 章切剧情会弹「请选择作战环境」，要在弹窗里再点一下；
      5. 不在 9~14 章的关卡列表上时明确报错，不瞎点。
    """
    from PIL import Image
    from core import mainnav, stagenav

    # ① 写法 → key
    for raw, key in (('剧情', 'story'), ('剧情体验环境', 'story'),
                     ('story', 'story'), ('标准', 'normal'), ('普通', 'normal'),
                     ('normal', 'normal'), ('磨难', 'hard'),
                     ('磨难险地环境', 'hard'), ('hard', 'hard')):
        assert mainnav.norm_mode(raw) == key, (raw, mainnav.norm_mode(raw))
    for bad in ('', ' ', '困难模式', '噩梦', None):
        assert mainnav.norm_mode(bad) == '', bad

    # ② 哪些章能切
    assert mainnav.modes_of(9) == ('story', 'normal'), mainnav.modes_of(9)
    for ep in range(10, 15):
        assert mainnav.modes_of(ep) == ('story', 'normal', 'hard'), ep
    for ep in (0, 1, 8, 15, 16, 17):
        assert mainnav.modes_of(ep) == (), ep

    # ③ 三档模板齐全、尺寸就是那几个盒子的尺寸（换了模板就得同步改几何）
    d = mainnav._tpl_dirs()[0]
    for key in ('story', 'normal', 'hard'):
        p = os.path.join(d, 'mode_%s.png' % key)
        assert os.path.isfile(p), p
        w = mainnav._MODE_LABEL[2] - mainnav._MODE_LABEL[0]
        h = mainnav._MODE_LABEL[3] - mainnav._MODE_LABEL[1]
        assert Image.open(p).size == (w, h), (p, Image.open(p).size)
    for name in ('pop_title.png', 'pop_story.png', 'pop_normal.png',
                 'tab_info.png'):
        assert os.path.isfile(os.path.join(d, name)), name

    # ④ 认档：贴哪一档就认哪一档，别的档不许认成它
    for key in ('story', 'normal', 'hard'):
        frame = _diff_frame(mode=key)
        got, sc = mainnav.current_mode(frame)
        assert got == key and sc <= 1.0, (key, got, sc)
        for other in ('story', 'normal', 'hard'):
            if other == key:
                continue
            got2, _ = mainnav.current_mode(_diff_frame(mode=other))
            assert got2 == other, (key, other, got2)
    assert mainnav.current_mode(_diff_frame(mode=''))[0] == '', '空白页被认成某一档'
    assert mainnav.current_mode(_diff_frame(open_bar=True))[0] == '', \
        'tab 栏展开时左下角没有那行字，不该认成某一档'

    # ⑤ 展开态 / 弹窗 的判据
    assert mainnav.bar_open(_diff_frame(open_bar=True)) is True
    assert mainnav.bar_open(_diff_frame(mode='hard')) is False
    assert mainnav.is_popup(_diff_frame(popup=True)) is True
    assert mainnav.is_popup(_diff_frame(mode='normal')) is False

    # ⑥ 切档：把 sleep 停掉（真机上一次约 10 秒，这里只验状态机）
    class _NoSleep(object):
        @staticmethod
        def sleep(_s):
            return None

    old_mn, old_sn = mainnav.time, stagenav.time
    mainnav.time = _NoSleep
    stagenav.time = _NoSleep
    try:
        # 6.1 收起点按钮展开 → 点「磨难」tab
        t = _ModeTouch('normal')
        ok, why = mainnav.set_mode(t, '磨难')
        assert ok, why
        assert t.mode == 'hard', t.mode
        assert len(t.taps) >= 2, t.taps
        assert abs(t.taps[-1][0] - mainnav._MODE_TAB['hard']) <= 2, t.taps[-1]

        # 6.2 已经是这一档：一次都不点
        t = _ModeTouch('hard')
        ok, why = mainnav.set_mode(t, 'hard')
        assert ok and not t.taps, (ok, why, t.taps)

        # 6.3 tab 栏已经展开：直接点 tab，别去点按钮（点按钮会选中第一个 tab）
        t = _ModeTouch('normal', open_bar=True)
        ok, why = mainnav.set_mode(t, 'hard')
        assert ok, why
        assert t.mode == 'hard', t.mode
        assert abs(t.taps[0][0] - mainnav._MODE_TAB['hard']) <= 2, t.taps

        # 6.4 第 9 章切剧情：点完 tab 会弹「请选择作战环境」，弹窗里再点左边
        t = _ModeTouch('normal', modes=('story', 'normal'), popup_on=('story',))
        ok, why = mainnav.set_mode(t, '剧情')
        assert ok, why
        assert t.mode == 'story', t.mode
        assert any(abs(x - mainnav._POP_BTN['story'][0]) <= 2
                   and abs(y - mainnav._POP_BTN['story'][1]) <= 2
                   for x, y in t.taps), t.taps

        # 6.5 不在 9~14 章的关卡列表上（认不出那行字）：明确报错，不瞎点
        t = _ModeTouch('normal')
        t.shot = lambda: _diff_frame(mode='')
        ok, why = mainnav.set_mode(t, 'hard')
        assert not ok and '9~14' in why, (ok, why)
        assert not t.taps, t.taps

        # 6.6 认不出的难度写法：报错，不动界面
        t = _ModeTouch('normal')
        ok, why = mainnav.set_mode(t, '噩梦')
        assert not ok and '剧情 / 标准 / 磨难' in why, (ok, why)
        assert not t.taps, t.taps
    finally:
        mainnav.time, stagenav.time = old_mn, old_sn

    # ⑦ skill / 工具接线：新 skill 在册、fight 能带难度、提示词写明 9~14 章
    from core import agent, skills
    assert 'difficulty' in skills.SKILLS, sorted(skills.SKILLS)
    assert skills.ALIASES.get('难度') == 'difficulty'
    assert skills.DIFF_OF_MODE == {'story': 'easy', 'normal': 'normal',
                                   'hard': 'tough'}
    fight = [t for t in agent.TOOLS
             if t['function']['name'] == 'skill_fight'][0]
    props = fight['function']['parameters']['properties']
    assert 'difficulty' in props, list(props)
    assert props['difficulty']['enum'] == ['story', 'normal', 'hard']
    names = [t['function']['name'] for t in agent.TOOLS]
    assert 'skill_difficulty' in names, '没把切难度暴露成工具'
    assert '9~14' in agent.SYSTEM and '作战环境' in agent.SYSTEM


class _NavTouch(object):
    """导航用的假 Touch：adb 通、游戏在跑、什么都能点"""

    def __init__(self, alive=True, up_after=None):
        self._alive = alive
        self._up_after = up_after        # None = 永远不起来
        self.checks = 0
        self.quiet = []

    def ready(self):
        return True, '假 adb 正常'

    def game_alive(self, quiet=False):
        self.checks += 1
        self.quiet.append(quiet)
        if self._alive:
            return True
        if self._up_after is None:
            return False
        return self.checks > self._up_after


def check_parallel_guard(tmp):
    """B69 同一账号串行 + 导航带难度（用户 2026-11-25 报的两个现场）

    现场一：说「导航到 13 章 + 切磨难」，助手把唤醒和切难度拆成两个调用同时
    发出去。切难度那一路抢不到跑机名额 → 换独立进程 → 一进场查游戏进程，
    那时 MAA 刚开始登录，``pidof`` 空 → 抛「游戏没在跑」退出，导航一次都没做。
    同一时段 MAA 的 StartUp 三次「回到主界面」全认错（两路一起点，界面被点乱）。

    现场二：用户再喊一次，助手只调了 skill_navigate（那时它没有 difficulty
    参数）→ 导航到位了，档没切，用户看到「导航了但没切磨难」。

    钉住五件事：
      1. ``_wait_idle``：同账号有更早的任务在跑就等；别的账号不等；比自己晚
         开工的不等（互相等会死锁）；等到了会接着跑；**同一毫秒建的任务**
         靠创建序号分先后（Windows 时钟粒度 15.6ms，CI 上必现）；
      2. ``_ensure_game``：游戏没在跑要**自己叫唤醒**（不干等），轮询走安静
         模式别每三秒刷一行「adb 返回 1：」；唤醒报错但进程起来了照样放行；
      3. ``skill_navigate`` 带 difficulty：导航完顺带切档，一路到位；
         0~8 章没有这条栏时忽略而不是报错；写法认不出要报错；
      4. ``set_mode`` 两次都切不过去时返回说明，不是 NameError。
      5. 导航入口真的接了自动唤醒（游戏没起时唤醒被调到）。
    """
    from core import agent, maacore, mainnav, skills, stagenav, tasks

    # ① _wait_idle：只等「同账号 + 比自己早开工」的那一路
    f = '测试号#1111 官服.json'
    logs = []
    log = logs.append
    old = tasks.create('唤醒（假）', None, owners=[f])
    other = tasks.create('别的号（假）', None, owners=['测试号#2222 官服.json'])

    def _wait_log(needle, sec=8.0):
        """等某行日志出现（CI 的 Windows runner 比本机慢得多，别写死 0.3 秒）"""
        t0 = time.time()
        while time.time() - t0 < sec:
            if any(needle in s for s in logs):
                return True
            time.sleep(0.05)
        return False

    try:
        # 1.1 同账号更早的任务还在跑：等它跑完才往下走
        got = {}
        tid_wait = tasks.create('看戏（假）', None, owners=[f])

        def _wait():
            got['r'] = skills._wait_idle(tid_wait, [f], log, cap=20, step=0.05)

        th = threading.Thread(target=_wait)
        th.start()
        # 2026-11-25 CI 上这里是固定 sleep(0.3) 后断言日志 —— runner 慢的时候
        # 线程还没跑到第一次检查，日志是空的 → B69 假失败（AssertionError: []）
        assert _wait_log('等它跑完'), logs
        tasks.finish(old, result={})
        th.join(20)
        tasks.finish(tid_wait, result={})
        assert got.get('r') is True, got
        assert _wait_log('前面的任务跑完了'), logs

        # 1.1b 同一毫秒建的两个任务（Windows time.time() 粒度 ~15.6ms）：光比
        #      startedAt 会判成「不比我早」→ 该等的没等。靠创建序号仍要能分出先后。
        a = tasks.create('甲（假）', None, owners=[f])
        b = tasks.create('乙（假）', None, owners=[f])
        got2 = {}
        try:
            with tasks._lock:
                tasks._tasks[a]['startedAt'] = 1.0
                tasks._tasks[b]['startedAt'] = 1.0
            del logs[:]
            th2 = threading.Thread(target=lambda: got2.update(
                r=skills._wait_idle(b, [f], log, cap=20, step=0.05)))
            th2.start()
            assert _wait_log('等它跑完'), logs
            tasks.finish(a, result={})
            th2.join(20)
            assert got2.get('r') is True, got2
        finally:
            tasks.finish(a, result={})
            tasks.finish(b, result={})

        # 1.2 只有别的账号在跑：不等（多开就该并行）
        me = tasks.create('导航（假）', None, owners=[f])
        try:
            t0 = time.time()
            assert skills._wait_idle(me, [f], log, cap=20, step=0.05) is True
            assert time.time() - t0 < 2, '别的账号在跑也等了'
            # 1.3 只有比自己晚开工的：不等（互相等会死锁）
            assert skills._wait_idle(
                tasks.get(me)['id'], [f], log, cap=20, step=0.05) is True
        finally:
            tasks.finish(me, result={})
        # 1.4 没有 owner（全局任务）：直接放行
        assert skills._wait_idle('nope', [''], log) is True
    finally:
        tasks.finish(old, result={})
        tasks.finish(other, result={})

    # ② _ensure_game：游戏没在跑要**自己唤醒**，不是干等（用户 2026-11-25）
    class _NoSleep(object):
        @staticmethod
        def sleep(_s):
            return None

        @staticmethod
        def time():
            return time.time()

    old_t = skills.time
    old_wake = skills.skill_wakeup
    skills.time = _NoSleep
    woke = []
    try:
        # 2.1 游戏已经在跑：直接放行，不叫唤醒
        skills.skill_wakeup = lambda p, l, tid=None: woke.append('不该叫') or {}
        assert skills._ensure_game(_NavTouch(alive=True), log) is True
        assert woke == [], woke

        # 2.2 没在跑：先叫唤醒；唤醒后进程起来了就放行（不干等 90 秒）
        state = {'up': False}

        class _Late(object):
            def game_alive(self, quiet=False):
                assert quiet, '轮询没走安静模式，会一直刷「adb 返回 1：」'
                return state['up']

        def _wake_then_up(params, log_, tid=None):
            woke.append(params.get('account'))
            log_('唤醒（假）：走到 MAA 开始唤醒')
            state['up'] = True
            return {'ok': True, 'how': 'maa-startup'}

        skills.skill_wakeup = _wake_then_up
        del logs[:]
        assert skills._ensure_game(_Late(), log, None, f) is True
        assert woke == [f], woke
        assert any('开始唤醒' in s for s in logs), logs

        # 2.3 唤醒报错但客户端其实起来了：照样放行，别把导航一起拖死
        state['up'] = False

        def _wake_boom(params, log_, tid=None):
            state['up'] = True
            raise RuntimeError('MAA 关不掉')

        skills.skill_wakeup = _wake_boom
        del logs[:]
        assert skills._ensure_game(_Late(), log, None, f) is True
        assert any('自动唤醒没成功' in s for s in logs), logs

        # 2.4 唤醒报错且一直没起来：等满宽限才 False，日志留下原因
        flags = []

        class _Dead(object):
            def game_alive(self, quiet=False):
                flags.append(quiet)
                return False

        skills.skill_wakeup = _wake_boom
        del logs[:]
        assert skills._ensure_game(_Dead(), log, None, f, timeout=0.001) is False
        assert flags and all(flags), flags
        assert any('自动唤醒没成功' in s for s in logs), logs
    finally:
        skills.time = old_t
        skills.skill_wakeup = old_wake

    # ③ skill_navigate 带 difficulty：导航完直接切档，不用第二次调用
    calls = {'nav': [], 'mode': []}
    keep = (skills.norm_stage, skills._account_file, skills._maa_dir_of,
            skills._conn_of, skills._client_of, skills._strict_addr,
            stagenav.Touch, stagenav.goto_stage_list, mainnav.set_mode)
    skills.norm_stage = lambda raw, log=None: (str(raw), '')
    skills._account_file = lambda a='': f
    skills._maa_dir_of = lambda x: 'D:/MAA'
    skills._conn_of = lambda x, d=None: {'adb_path': 'adb',
                                         'address': 'emulator-5554'}
    skills._client_of = lambda x: 'Official'
    skills._strict_addr = lambda x: False
    stagenav.Touch = lambda *a, **k: _NavTouch()
    stagenav.goto_stage_list = lambda t, s, log=None: (calls['nav'].append(s)
                                                      or (True, '到了'))

    def _fake_set_mode(t, key, log=None):
        calls['mode'].append(key)
        return True, '当前作战环境：%s' % mainnav.MODES[key]

    mainnav.set_mode = _fake_set_mode
    try:
        # 3.1 第 13 章 + 磨难：一次调用，导航完就切
        r = skills.skill_navigate({'stage': '13-1', 'difficulty': '磨难'}, log)
        assert r['ok'] and r['difficulty'] == 'hard', r
        assert r['mode'] == '磨难险地环境', r
        assert calls['nav'] == ['13-1'] and calls['mode'] == ['hard'], calls

        # 3.2 只导航不切档：别多此一举
        calls['nav'][:], calls['mode'][:] = [], []
        r = skills.skill_navigate({'stage': '13-1'}, log)
        assert r['ok'] and 'difficulty' not in r, r
        assert calls['mode'] == [], calls

        # 3.3 第 5 章没有作战环境：忽略 difficulty，别报错也别点
        calls['nav'][:], calls['mode'][:] = [], []
        r = skills.skill_navigate({'stage': '5-1', 'difficulty': 'hard'}, log)
        assert r['ok'] and r.get('modeNote') and 'difficulty' not in r, r
        assert calls['mode'] == [], calls

        # 3.4 写法认不出：报错，不动界面
        calls['nav'][:], calls['mode'][:] = [], []
        try:
            skills.skill_navigate({'stage': '13-1', 'difficulty': '噩梦'}, log)
            raise AssertionError('「噩梦」不该被接受')
        except ValueError as e:
            assert '剧情 / 标准 / 磨难' in str(e), e
        assert calls['mode'] == [], calls

        # 3.5 非主线关传 difficulty：报错（活动关没有作战环境）
        try:
            skills.skill_navigate({'stage': 'MN-1', 'difficulty': 'hard'}, log)
            raise AssertionError('活动关不该接受 difficulty')
        except ValueError as e:
            assert '不是主线关卡' in str(e), e

        # 3.6 导航到位但切档失败：明确报错，别默默继续
        mainnav.set_mode = lambda t, k, log=None: (False, '认不出这一章的作战环境')
        try:
            skills.skill_navigate({'stage': '13-1', 'difficulty': 'hard'}, log)
            raise AssertionError('切档失败还返回成功')
        except RuntimeError as e:
            assert '作战环境没切成' in str(e), e

        # 3.7 游戏没起：导航入口自己叫唤醒（用户 2026-11-25「adb 正常后就应该
        #     启动 maa 的自动唤醒了，而不是干等」），不是干等也不是直接报错
        woke2 = []
        st = {'up': False}

        class _Dead2(object):
            def ready(self):
                return True, '假 adb 正常'

            def game_alive(self, quiet=False):
                return st['up']

        def _wake2(params, log_, tid=None):
            woke2.append(params.get('account'))
            st['up'] = True
            return {'ok': True, 'how': 'maa-startup'}

        stagenav.Touch = lambda *a, **k: _Dead2()
        skills.skill_wakeup = _wake2
        try:
            calls['nav'][:] = []
            r = skills.skill_navigate({'stage': '7-1'}, log)
            assert r['ok'] and calls['nav'] == ['7-1'], (r, calls)
            assert woke2 == [f], woke2
        finally:
            skills.skill_wakeup = old_wake
    finally:
        (skills.norm_stage, skills._account_file, skills._maa_dir_of,
         skills._conn_of, skills._client_of, skills._strict_addr,
         stagenav.Touch, stagenav.goto_stage_list, mainnav.set_mode) = keep

    # ④ set_mode 两轮都切不过去：返回说明（以前这里用了没定义的 last → NameError）
    class _NoSleep2(object):
        @staticmethod
        def sleep(_s):
            return None

        @staticmethod
        def time():
            return time.time()

    old_mn, old_sn = mainnav.time, stagenav.time
    mainnav.time = _NoSleep2
    stagenav.time = _NoSleep2
    try:
        t = _ModeTouch('normal', modes=('normal',))   # 只有一档，点「磨难」没反应
        ok, why = mainnav.set_mode(t, 'hard')
        assert not ok and '没成功' in why and '磨难' in why, (ok, why)
    finally:
        mainnav.time, stagenav.time = old_mn, old_sn

    # ⑤ 提示词 / 工具接线：导航能带难度，提示词写明「一次调用做完、别拆」
    nav = [x for x in agent.TOOLS
           if x['function']['name'] == 'skill_navigate'][0]
    props = nav['function']['parameters']['properties']
    assert 'difficulty' in props, list(props)
    assert props['difficulty']['enum'] == ['story', 'normal', 'hard']
    assert 'skill_navigate(stage="13-1", difficulty="hard")' in agent.SYSTEM
    assert '同一个账号的 skill 是**串行**' in agent.SYSTEM


def check_game_wake(tmp):
    """B70 查进程别刷屏 + 导航/切档入口接的是「自动唤醒」不是「干等」

    用户 2026-11-25 截图：adb 已就绪后日志只剩一排「adb 返回 1：」和
    「游戏还没起来，等一会儿（最多 90 秒）…」，MAA 的自动唤醒压根没动。
    """
    import inspect
    from core import skills, stagenav

    logs = []
    t = stagenav.Touch('definitely-no-such-adb.exe', 'emulator-5554',
                       logs.append, package='com.hypergryph.arknights')
    # 1) 轮询用安静模式：进程不在（pidof 返回码 1）属正常情况，不写日志
    assert t.game_alive(quiet=True) is False
    assert not logs, logs
    # 2) 正常模式：真出错要留证据（adb 找不到 / 返回非 0）
    assert t.game_alive() is False
    assert any('adb' in s for s in logs), logs

    # 3) 两个入口都走 _ensure_game（自查唤醒），不再各自「等」或直接报错
    for fn in (skills.skill_navigate, skills.skill_difficulty):
        src = inspect.getsource(fn)
        assert '_ensure_game' in src, fn.__name__
        assert '_wait_game' not in src, fn.__name__


def check_closed_shop_nav(tmp):
    """B71 结束活动的商店导航（TL：卡片带「作战已结束」+ 地图节点带剩余时间）

    用户 2026-11-25 报「TL 商店导航失效」：卡片被加上「作战已结束」灰条后，
    `_entry_here` 定点比 46.8 分（阈值 16）→ 判定终端页上没有这个活动 →
    `_to_map` 直接失败；地图上的商店节点也因为多了红色时钟 +「941」横幅，
    老模板 14.1 分（阈值 12）认不出，只剩兜底坐标盲点。

    钉住三件事（模板和 roi 必须绑死，这是这次坏掉的根）：
      1. 模板尺寸 ≈ roi × 1.5（换模板忘了改 roi 会立刻被抓到）；
      2. 按 roi 位置贴上去能认到，**挪 20 像素就认不到**；
      3. 商店节点模板只在自己的 roi 里生效，贴到别的活动的位置认不出。
    """
    import io
    from PIL import Image
    from core import eventnav

    ent = eventnav.ENTRIES['TL']
    assert ent.get('closed') is True and not (ent.get('zones') or {})

    def _canvas():
        return Image.new('RGB', (1920, 1080), (18, 18, 18))

    def _paste(canvas, tpl_name, roi):
        t = Image.open(eventnav._tpl_path(tpl_name)).convert('RGB')
        x, y = int(round(roi[0] * 1.5)), int(round(roi[1] * 1.5))
        canvas.paste(t, (x, y))
        return t.size

    # ① 模板尺寸和 roi 对齐（差的像素超过 3 就当标定漂了）
    entry = ent['entry']
    card = Image.open(eventnav._tpl_path(entry['tpl']))
    assert abs(card.width - entry['roi'][2] * 1.5) <= 3, (card.size, entry['roi'])
    assert abs(card.height - entry['roi'][3] * 1.5) <= 3, (card.size, entry['roi'])

    # ② 终端页：贴上去认到；挪 20 像素认不到（roi 是钉死的，不能靠整屏搜索兜）
    cv = _canvas()
    _paste(cv, entry['tpl'], entry['roi'])
    buf = io.BytesIO()
    cv.save(buf, 'PNG')
    data = buf.getvalue()
    hit, sc, ex, ey = eventnav._entry_here(data, entry)
    assert hit and sc <= 8, (hit, sc)
    assert abs(ex - int(round(entry['roi'][0] * 1.5 + card.width / 2))) <= 2, (ex, ey)

    cv2 = _canvas()
    _paste(cv2, entry['tpl'], [entry['roi'][0] + 20] + entry['roi'][1:])
    b2 = io.BytesIO()
    cv2.save(b2, 'PNG')
    assert eventnav._entry_here(b2.getvalue(), entry)[0] is False

    # ③ 活动地图：商店节点在自己的 roi 里认得出；贴到别处（差 400 像素）认不出
    shop = ent['tools']['shop']
    cv3 = _canvas()
    _paste(cv3, shop['tpl'], shop['roi'])
    b3 = io.BytesIO()
    cv3.save(b3, 'PNG')
    x, y, sc3 = eventnav._find(b3.getvalue(), shop)
    assert x and sc3 <= 8, (x, y, sc3)
    sx, sy = x / 1.5, y / 1.5
    assert (shop['roi'][0] <= sx <= shop['roi'][0] + shop['roi'][2]
            and shop['roi'][1] <= sy <= shop['roi'][1] + shop['roi'][3]), (sx, sy)

    cv4 = _canvas()
    _paste(cv4, shop['tpl'], [shop['roi'][0] - 400] + shop['roi'][1:])
    b4 = io.BytesIO()
    cv4.save(b4, 'PNG')
    assert eventnav._find(b4.getvalue(), shop)[0] == 0


def check_multi_account_wake(tmp):
    """B72 多账号每个号先「开始唤醒」切号（2026-11-25 用户口径）

    用户报「agent 又又又没有加切号自动唤醒」：一次任务里两个以上账号时，
    上一个号留在关卡列表 / 主页 / 基建 / 结算页都正常，界面上的号甚至可能
    是别人的。所以**一个账号的流程开始必须是自动唤醒切号**。

    钉住四件事：
      1. ``_wakes_itself``：wakeup / sweep / weekly / train / fight(wakeup=true)
         算自己会唤醒；fight 的 noSwitch / assumeStageList、sweep 显式
         ``wakeup=false`` 一票否决；
      2. ``_with_auto_wake``：多账号 + tool/claim 这种不唤醒的步骤要在最前面
         补一步 wakeup；单账号不补；``switch=False``（用户说不用切号）不补；
         第一步是 sweep 不重复补；补的时候不许改动传进来的原列表；
      3. 接线：run_steps 暴露 switchAccount、``_tool_run_steps`` 真的把它传给
         run_batch（写成 ``switch=sw``，别接一半又丢掉）、SYSTEM 里有这条硬规矩；
      4. 引导卡片：第一条还是「你可以帮我干什么？」，并且有 DS 作业集那条
         （DS-TR-1 + DS-1 到 8）和「清空 OS 商店」那条（黑名单正好三样，且不含
         龙门币——用户 2026-12-02 原话「四样去掉龙门币」）；OS 的关卡入口
         （OS-1~10 / OS-EX / OS-S）跟着活动一起下线，一条都不许留。
    """
    from core import skills, agent

    for s in ([('wakeup', {})],
              [('sweep', {'stage': 'OS'})],
              [('sweep', {'stage': 'OS', 'wakeup': True})],
              [('weekly', {'stage': 'MN'})],
              [('train', {'operators': []})],
              [('claim', {'prefix': 'OS', 'wakeup': True})],
              [('fight', {'wakeup': True})]):
        assert skills._wakes_itself(s) is True, s

    for s in ([('sweep', {'stage': 'OS', 'wakeup': False})],
              [('weekly', {'wakeup': False})],
              [('train', {'wakeup': False})],
              [('fight', {})],
              [('fight', {'wakeup': True, 'noSwitch': True})],
              [('fight', {'wakeup': True, 'assumeStageList': True})],
              [('tool', {'name': 'event_shop', 'prefix': 'TL'})],
              [('claim', {'prefix': 'OS'})],
              [('navigate', {'stage': '13-1'})],
              []):
        assert skills._wakes_itself(s) is False, s

    base = [('tool', {'name': 'event_shop', 'prefix': 'TL'})]
    out, added = skills._with_auto_wake(base, True)
    assert added is True and out[0][0] == 'wakeup' and out[1:] == base, out
    assert base == [('tool', {'name': 'event_shop', 'prefix': 'TL'})], '改动了原列表'
    # 再跑一次不能叠两个 wakeup
    out2, _ = skills._with_auto_wake(out, True)
    assert [n for n, _ in out2].count('wakeup') == 1, out2

    for many, sw in ((True, False), (False, None), (False, True)):
        got, added = skills._with_auto_wake(base, many, sw)
        assert added is False and got == base, (many, sw, got)
    got, added = skills._with_auto_wake([('sweep', {'stage': 'OS'})], True)
    assert added is False and [n for n, _ in got] == ['sweep'], got

    # 接线：工具参数 + 真的传下去 + 提示词硬规矩
    rs = next(t for t in agent.TOOLS if t['function']['name'] == 'run_steps')
    props = rs['function']['parameters'].get('properties') or {}
    assert 'switchAccount' in props, 'run_steps 没暴露 switchAccount'
    src = inspect.getsource(agent._tool_run_steps)
    assert 'switch=sw' in src, 'switchAccount 没传给 run_batch'
    # 2026-12-02 起「点名了账号就唤醒」写进了「第一件事」那一章（单号也算），
    # 不再只写多账号那句——它是用户那次报障的根因
    assert '点名了账号（**单号也算**）' in agent.SYSTEM, \
        'SYSTEM 里没有「点名了账号就唤醒」硬规矩'

    # 引导卡片
    js = open(os.path.join(REPO, 'frontend', 'app.js'), encoding='utf-8').read()
    block = js.split('const CHAT_STARTERS = [', 1)[1].split('];', 1)[0]
    first = block.split('[', 1)[1].split(']', 1)[0]
    assert '你可以帮我干什么' in first, first
    # 2026-12-16 起当期换成 UR（未许之地·复刻），DS 那套引导全部下线
    assert [x for x in block.split('\n')
            if '帮我挂未许之地（UR）UR-1 到 UR-8 的作业集' in x], \
        '引导卡片没有「UR 作业集」那条'
    hit = [x for x in block.split('\n')
           if '帮我清空未许之地（UR）的活动商店' in x]
    assert hit, '引导卡片没有「清空 UR 商店」那条'
    for w in ('数据增补条', '数据增补', '家具零件'):
        assert w in hit[0], (w, hit[0])
    assert '龙门币' not in hit[0], hit[0]
    for gone in ('DS-TR-1', 'DS-1 到 DS-8', '星星不愿入睡', 'DS-8'):
        assert gone not in block, ('DS 引导没删干净：%s' % gone)
    # 空态文案也别再写「现在的活动是 DS」
    assert '现在的活动是「未许之地」复刻（UR）' in js, '空态文案没换成 UR'
    assert '现在的活动是星星不愿入睡' not in js, '空态文案还写着 DS'


def check_theme_autostart(tmp):
    """B73 主题包与开机自启（2026-11-25 用户口径）

    两条需求一起钉：设置里「主题」要有黑色/白色/第三方，「开机自启」必须默认关；
    第三方主题包**从数据分支按需下载**，不让 exe 跟着涨。

    钉住六件事：
      1. 默认值：``launchAtLogin`` 是 False（真 False，不是字符串），
         ``theme`` 是 dark——用户原话「极度厌恶没同意就开机自启」；
      2. 归一化：``'false'`` / ``'0'`` / ``0`` 都不许变成真；主题 id 小写、
         空值退回 dark；
      3. 源码模式**一律不碰注册表**（``sync`` 返回 skipped，``enable`` 直接抛，
         前后 ``_read()`` 必须一模一样）——开发时一跑就把打包版那条删掉是最坑的；
      4. 安装链路：sha 校验、``extra`` 下不到要降级不报错、装坏了不删旧的、
         内置主题不许装/删；
      5. 防穿越：zip 里的 ``..``、``file_of`` 的 ``../`` / 绝对路径全部拒绝；
      6. 接线：``/api/themes`` 等路由、``/themes/<id>/`` 静态口、内置卡片
         ``installed: true``（少了会渲染成「下载」）、主题变量不用硬编码色。
    """
    import hashlib
    import zipfile

    from core import api, autostart, settings as st, themes

    cfg = os.path.join(tmp, 'cfg')
    os.makedirs(cfg, exist_ok=True)
    keep = (st.CONFIG_DIR, st.SETTINGS_PATH, st._cache, themes.THEMES_DIR)
    st.CONFIG_DIR = cfg
    st.SETTINGS_PATH = os.path.join(cfg, 'settings.json')
    st._cache = None
    themes.THEMES_DIR = os.path.join(cfg, 'themes')
    try:
        # ---------- 1/2. 默认值与归一化 ----------
        assert st.DEFAULTS['launchAtLogin'] is False, '默认就跑成了开机自启'
        assert st.DEFAULTS['theme'] == 'dark', st.DEFAULTS['theme']
        assert st.load()['launchAtLogin'] is False
        for falsy in ('false', '0', 'no', 0, None, ''):
            assert st.save({'launchAtLogin': falsy})['launchAtLogin'] is False, falsy
            assert st.load()['launchAtLogin'] is False, falsy
        assert st.save({'launchAtLogin': 'true'})['launchAtLogin'] is True
        assert st.save({'launchAtLogin': True})['launchAtLogin'] is True
        assert st.save({'launchAtLogin': 0})['launchAtLogin'] is False
        assert st.save({'theme': ' CLOSURE '})['theme'] == 'closure'
        assert st.save({'theme': ''})['theme'] == 'dark'
        assert st.save({'theme': None})['theme'] == 'dark'
        assert st.save({'theme': 'DARK'})['theme'] == 'dark'

        # ---------- 3. 自启：源码模式不碰注册表 ----------
        assert autostart.supported() is False, '源码模式不该说支持自启'
        assert autostart.exe_path() == ''
        before = autostart._read()
        r = autostart.sync(True)
        assert r.get('skipped') is True and '源码' in str(r.get('why')), r
        assert autostart.sync(False).get('skipped') is True
        assert autostart._read() == before, '源码模式动了注册表'
        try:
            autostart.enable()
            raise AssertionError('源码模式居然写了自启项')
        except RuntimeError:
            pass
        stt = autostart.status()
        assert stt['supported'] is False and stt['exe'] == '', stt
        assert stt['setting'] is False, stt        # 上面刚存过 0

        # ---------- 4. 安装链路（假网络，别真去 GitHub） ----------
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as zf:
            zf.writestr('theme.json', json.dumps({
                'id': 'demo', 'name': '演示主题', 'version': '0.1.0',
                'desc': '测试用', 'css': 'theme.css', 'preview': 'preview.jpg',
                'pet': {'video': 'pet/idle.webm', 'every': 20,
                        'actions': {'talk': 'pet/talk.webm'}},
                'extra': [{'file': 'pet/idle.webm', 'urls': ['https://x/y.webm']}],
            }, ensure_ascii=False))
            zf.writestr('theme.css', 'html[data-theme="demo"]{--bg:#000}')
            zf.writestr('preview.jpg', b'\xff\xd8\xff\xd9')
        blob = buf.getvalue()
        man = {'themes': [{
            'id': 'demo', 'name': '演示主题', 'file': 'themes/demo.zip',
            'bytes': len(blob), 'sha256': hashlib.sha256(blob).hexdigest(),
            'preview': 'demo-preview.jpg'}]}

        def fake_get(url, timeout=None):
            if url.endswith('demo.zip'):
                return blob
            raise RuntimeError('素材不可达')     # extra 全失败 → 降级成纯配色

        old = (themes.fetch_manifest, themes._get)
        themes.fetch_manifest = lambda timeout=8: man
        themes._get = fake_get
        try:
            r = themes.install('demo')
            assert r['ok'] and r['id'] == 'demo', r
            assert r['extra'] == [] and r['extraFailed'], r   # 降级，但不报错
            assert themes.usable('demo') is True
            meta = themes._read_meta('demo')
            assert meta['name'] == '演示主题' and meta['pet']['every'] == 20, meta
            assert themes.file_of('demo', 'theme.css')
            assert themes.file_of('demo', 'preview.jpg')
            for bad in ('../../settings.json', '..\\..\\settings.json',
                        '/settings.json', ''):
                assert themes.file_of('demo', bad) is None, bad

            d = themes.catalog(timeout=1)
            ids = [t['id'] for t in d['themes']]
            assert ids == ['dark', 'light', 'demo'], ids
            mine = d['themes'][-1]
            assert mine['css'] == '/themes/demo/theme.css', mine
            assert mine['preview'] == '/themes/demo/preview.jpg', mine
            rem = d['remote'][0]
            # 没下载的主题：缩略图走 gh-proxy（raw 国内连不上，jsDelivr 会 301）
            assert 'gh-proxy' in rem['preview'], rem['preview']

            # sha 对不上必须拒装，且不能把已经能用的那份删掉
            themes.fetch_manifest = lambda timeout=8: {
                'themes': [dict(man['themes'][0], sha256='0' * 64)]}
            try:
                themes.install('demo')
                raise AssertionError('sha 不对居然装上了')
            except RuntimeError:
                pass
            assert themes.usable('demo') is True, '装坏了旧的那份也没了'

            # 内置主题不许装；id 里不许出现路径
            for tid in ('dark', 'light', 'a/b', '../x', ''):
                try:
                    themes.install(tid)
                    raise AssertionError('应当拒绝：%r' % tid)
                except ValueError:
                    pass

            themes.remove('demo')
            assert themes.usable('demo') is False
            assert not os.path.isdir(os.path.join(themes.THEMES_DIR, 'demo'))

            # 远端读不到：页面不能裸奔，只给一句 remoteError
            def boom(timeout=8):
                raise RuntimeError('断网')

            themes.fetch_manifest = boom
            d = themes.catalog(timeout=1)
            assert '断网' in (d.get('remoteError') or ''), d
            assert [t['id'] for t in d['themes']] == ['dark', 'light'], d
            assert d['remote'] == [] and d['installed'] == [], d
        finally:
            themes.fetch_manifest, themes._get = old

        # zip 里的 .. 必须拦在解压前
        evil = io.BytesIO()
        with zipfile.ZipFile(evil, 'w') as zf:
            zf.writestr('../evil.txt', b'x')
        try:
            themes._safe_extract(zipfile.ZipFile(evil), os.path.join(tmp, 'evil'))
            raise AssertionError('解压没挡住 ..')
        except RuntimeError:
            pass

        # ---------- 5. 接线 ----------
        for path in ('/api/themes', '/api/theme/install',
                     '/api/theme/remove', '/api/autostart'):
            assert path in api.ROUTES, path

        main_src = open(os.path.join(REPO, 'backend', 'main.py'),
                        encoding='utf-8').read()
        assert "path.startswith('/themes/')" in main_src, '没挂 /themes/ 静态口'
        assert '_themes.file_of' in main_src, '主题文件没走 file_of 防穿越'
        assert '_auto.sync' in main_src, '启动时没对账开机自启'

        js = open(os.path.join(REPO, 'frontend', 'app.js'), encoding='utf-8').read()
        for need in ('theme-swatch', 'data-theme-dl', 'data-theme-use',
                     'data-theme-del', '/api/autostart', 'syncThemePet',
                     'set-launch-login', "['general', '常规设置']"):
            assert need in js, need
        fixed = js.split('const THEME_FIXED', 1)[1].split('};', 1)[0]
        assert fixed.count('installed: true') == 2, fixed   # 少一个就变成「下载」

        css = open(os.path.join(REPO, 'frontend', 'themes.css'),
                   encoding='utf-8').read()
        assert 'html[data-theme="light"]' in css
        assert '--tint' in css and '--shade' in css

        style = open(os.path.join(REPO, 'frontend', 'style.css'),
                     encoding='utf-8').read()
        assert 'rgba(255, 255, 255' not in style, '又写死了加亮色，浅色主题会变黑板'
        assert style.count('#0e121a') == 1, '弹窗底色写死了（应只在 --panel-3 出现）'
    finally:
        st.CONFIG_DIR, st.SETTINGS_PATH, st._cache, themes.THEMES_DIR = keep


def check_theme_switch(tmp):
    """B74 主题切换不报错 + 已装主题不会「消失」（2026-11-25 用户反馈）

    用户原话：「设置里面白色主题和卫戍协议主题混淆（按使用白色也报错）」。
    当时现场有两条独立故障，看起来却像一件事：

      1. ``saveSettings()`` 没把服务端响应 return，调用方写的是
         ``const d = await saveSettings(...); S.settings = d.settings`` →
         d 是 undefined，每次都抛 ``Cannot read properties of undefined
         (reading 'settings')``。主题已经乐观切过去了，catch 里又回滚，
         表现成「点了白色，界面闪一下还是原来的，还弹一句报错」。
      2. 设置页的卡片依赖 ``/api/themes`` 全量（要联网拉远端清单，超时 6~8 秒）。
         远端慢的时候第三张卡（卫戍协议）压根画不出来，只剩黑/白两张，
         状态看着就错乱——所以顺手加了 ``?local=1``：只读本机，毫秒级。

    钉住四件事：
      - ``saveSettings`` 必须 return 响应，调用方必须有 ``d && d.settings`` 防御；
      - ``catalog(local_only=True)`` 不联网就算成功，已装主题必须在列表里；
      - ``/api/themes?local=1`` 走本地快照（``partial == True``、``remote`` 为空），
        全量接口断网时仍给 ``remoteError`` 但不影响本地主题；
      - 卡片渲染有「当前主题不可用 → 高亮深色」的兜底，切主题前有可用性检查。
    """
    from core import api, settings as st, themes

    cfg = os.path.join(tmp, 'cfg2')
    os.makedirs(cfg, exist_ok=True)
    keep = (st.CONFIG_DIR, st.SETTINGS_PATH, st._cache, themes.THEMES_DIR)
    st.CONFIG_DIR = cfg
    st.SETTINGS_PATH = os.path.join(cfg, 'settings.json')
    st._cache = None
    themes.THEMES_DIR = os.path.join(cfg, 'themes')
    try:
        # 空目录：只有内置两套
        d0 = themes.catalog(local_only=True)
        assert d0['partial'] is True, d0
        assert [t['id'] for t in d0['themes']] == ['dark', 'light'], d0['themes']
        assert d0['remote'] == [] and d0['remoteError'] == '', d0

        # 造一个「已装」主题（只写盘，不联网）
        tid_dir = os.path.join(themes.THEMES_DIR, 'demo')
        os.makedirs(tid_dir, exist_ok=True)
        with io.open(os.path.join(tid_dir, 'theme.json'), 'w',
                     encoding='utf-8') as f:
            json.dump({'id': 'demo', 'name': '演示主题', 'css': 'theme.css',
                       'pet': {'video': 'pet/idle.webm', 'every': 9}},
                      f, ensure_ascii=False)
        with io.open(os.path.join(tid_dir, 'theme.css'), 'w',
                     encoding='utf-8') as f:
            f.write('html[data-theme="demo"]{--bg:#000}\n')

        def boom(timeout=8):
            raise RuntimeError('本地快照不该联网')

        old = themes.fetch_manifest
        themes.fetch_manifest = boom
        try:
            d1 = themes.catalog(local_only=True)     # 断网也必须有已装主题
            assert [t['id'] for t in d1['themes']] == ['dark', 'light', 'demo'], \
                d1['themes']
            assert d1['installed'] == ['demo'], d1
            assert d1['partial'] is True and d1['remote'] == [], d1
            assert d1['remoteError'] == '', d1

            d2 = themes.catalog(timeout=1)           # 全量：联网失败只记一句
            assert '不该联网' in (d2.get('remoteError') or ''), d2
            assert [t['id'] for t in d2['themes']] == ['dark', 'light', 'demo']
            assert d2['partial'] is False

            a1 = api.api_themes({'local': '1'}, None)
            assert a1['partial'] is True and a1['remote'] == [], a1
            assert 'demo' in [t['id'] for t in a1['themes']]
            a2 = api.api_themes({}, None)
            assert a2['partial'] is False
            assert '不该联网' in (a2.get('remoteError') or ''), a2
        finally:
            themes.fetch_manifest = old

        # ---------- 前端接线 ----------
        js = open(os.path.join(REPO, 'frontend', 'app.js'),
                  encoding='utf-8').read()
        # saveSettings 必须把响应交回去（否则 d.settings 必炸）
        assert 'function saveSettings(patch) {' in js
        body = js.split('function saveSettings(patch) {', 1)[1].split('\n  };', 1)[0]
        assert 'return d;' in body, 'saveSettings 不返回响应，d.settings 会抛 TypeError'
        assert js.count('(d && d.settings) || S.settings') >= 2, \
            'theme / maaDir 两处调用没有空值防御（数量只增不减，新增调用点也要带）'
        assert '/api/themes?local=1' in js, '没先拉本地主题清单（远端慢时第三方主题会消失）'
        assert 'function paintThemeGrid' in js
        assert 'if (S.themes && !themeInfoOf(cur)) cur' in js, \
            '主题包被删后卡片没有「高亮深色」的兜底'
        assert "先点卡片上的「下载」" in js, '切到未下载的主题时没有明确提示'
    finally:
        st.CONFIG_DIR, st.SETTINGS_PATH, st._cache, themes.THEMES_DIR = keep


def check_mirror_source(tmp):
    """B75 国内源（Mirror 酱）接入：默认值 / 错误码 / 按源校验 / 时效链接不落盘

    2026-11-25 接 PR #137（workflow 上传包到 Mirror 酱）+ 客户端适配。
    这里**一个网络请求都不发**：_request 换成假响应，验的是我们自己的逻辑。

    几条被钉死的规矩（都是官方文档写明、违反就会出事的）：

    - 不填 CDK 也能查到版本（没有 url），所以「查版本」不能拿 url 判断；
    - 两个源的包不是同一份字节，**校验值不能串源**；
    - Mirror 的下载 url 有时效，**不许落盘**；
    - CDK 等同密码：只落 DPAPI 密文，`settings.json` 里一个字都不留，
      报错信息里也不许出现带 cdk 的 URL。
    """
    from core import api, appupdate, mirror, settings

    keep = (settings.CONFIG_DIR, settings.SETTINGS_PATH, settings._cache,
            appupdate._cache[0], mirror.KEY_PATH)
    try:
        cfg = os.path.join(tmp, 'cfg-mirror')
        os.makedirs(cfg, exist_ok=True)
        settings.CONFIG_DIR = cfg
        settings.SETTINGS_PATH = os.path.join(cfg, 'settings.json')
        settings._cache = None
        appupdate._cache[0] = None
        mirror.KEY_PATH = os.path.join(cfg, 'mirror.key')

        # ---------- 1. 更新源设置：默认 auto，脏值不许把更新检查弄死 ----------
        assert settings.DEFAULTS['updateSource'] == 'auto', '默认更新源改了'
        settings.save({'updateSource': ' MIRROR '})
        assert settings.load()['updateSource'] == 'mirror'
        settings.save({'updateSource': 'nonsense'})
        assert settings.load()['updateSource'] == 'auto', '脏值没回落到 auto'
        assert appupdate._update_source() == 'auto'

        # ---------- 2. 版本名格式（current_version 必须同格式才有增量） ----------
        assert mirror._fmt_current('2.7.0') == 'v2.7.0', '我们发的 tag 带 v'
        assert mirror._fmt_current('v2.7.0') == 'v2.7.0'
        assert mirror._fmt_current('dev') == '', 'dev 版不该拿去问服务端'
        assert mirror._fmt_current('') == ''

        # ---------- 3. 错误码 → 界面用的状态词 ----------
        for code, word in ((7001, 'expired'), (7002, 'invalid'), (7003, 'quota'),
                           (7004, 'mismatch'), (7005, 'blocked'),
                           (8001, 'error'), (1001, 'error'), (0, 'error'),
                           (12345, 'error')):
            assert mirror.cdk_state(code) == word, (code, mirror.cdk_state(code))
        assert mirror.MirrorError(7002).cdk_error is True
        assert mirror.MirrorError(8001).cdk_error is False
        assert 'CDK' in str(mirror.MirrorError(7002)), '7002 没给中文提示'

        # ---------- 4. 到期时间戳：秒 / 毫秒都吃 ----------
        sec = 1765000000
        want = time.strftime('%Y-%m-%d', time.localtime(sec))
        assert mirror.expires_text(sec) == want
        assert mirror.expires_text(sec * 1000) == want, '毫秒时间戳没归一'
        assert mirror.expires_text('') == '' and mirror.expires_text(None) == ''

        # ---------- 5. 响应解析（假网络） ----------
        old_req = mirror._request
        try:
            # 5a. 不填 CDK：能拿版本号，但没有 url —— 文档第一条规矩
            mirror._request = lambda url, timeout: {
                'version_name': 'v2.9.0', 'url': '', 'sha256': '', 'filesize': 0,
                'update_type': 'full', 'release_note': '## 更新内容',
                'cdk_expired_time': sec,
            }
            r1 = mirror.check(current_version='')
            assert r1['version'] == 'v2.9.0' and r1['url'] == '', r1
            assert r1['withCdk'] is False and r1['updateType'] == 'full'
            assert r1['expiredAt'] == want

            # 5b. 有 url 时字段规整（sha256 小写、size 转 int）
            mirror._request = lambda url, timeout: {
                'version_name': 'v2.9.0',
                'url': 'https://cdn.example.com/p.zip?e=1',
                'sha256': 'AB' * 32, 'filesize': 12345, 'update_type': 'full',
            }
            r2 = mirror.check(current_version='2.8.0')
            assert r2['sha256'] == 'ab' * 32 and r2['size'] == 12345, r2
            assert r2['queryVersion'] == 'v2.8.0', 'current_version 没补 v'
            assert r2['url'].startswith('https://cdn.example.com/')

            # 5c. code != 0 抛 MirrorError，提示是中文，且不含 cdk 参数
            def boom(url, timeout):
                raise mirror.MirrorError(7002, 'KEY_INVALID')
            mirror._request = boom
            try:
                mirror.check()
                assert False, '7002 应该抛错'
            except mirror.MirrorError as e:
                assert e.code == 7002 and 'CDK' in str(e)
                assert 'cdk=' not in str(e), '错误信息里不许出现 cdk 参数'
                assert 'mirrorchyan.com/api' not in str(e), '错误信息里不许出现完整 URL'

            # 5d. 没有 version_name = 失败，不能当「已是最新」
            mirror._request = lambda url, timeout: {}
            try:
                mirror.check()
                assert False, '没有 version_name 应该抛错'
            except mirror.MirrorError:
                pass

            # 5e. probe 不该把明文 CDK 带出来
            p = mirror.probe('some-secret-cdk')
            assert 'some-secret-cdk' not in json.dumps(p, ensure_ascii=False), p
        finally:
            mirror._request = old_req

        # ---------- 6. CDK：DPAPI 加密、只回掩码、不进 settings.json ----------
        try:
            saved = mirror.save_cdk('abcd-1234-efgh-5678')
            assert saved['hasCdk'] is True
            assert saved['masked'].endswith('5678'), saved
            assert 'abcd' not in saved['masked'], '掩码露太多了'
            raw = open(mirror.KEY_PATH, 'rb').read()
            assert b'abcd-1234' not in raw, 'CDK 是明文落盘的'
            txt = open(settings.SETTINGS_PATH, encoding='utf-8').read()
            assert 'efgh-5678' not in txt, 'settings.json 里出现了 CDK'
            assert mirror.save_cdk('')['hasCdk'] is False
            assert not os.path.isfile(mirror.KEY_PATH), '清除后密文文件还在'
            try:
                mirror.save_cdk('has space')
                assert False, '带空格的 CDK 应该被拒'
            except ValueError:
                pass
        except OSError:
            pass          # 非 Windows（没有 DPAPI）：这部分跳过，别的照测

        # ---------- 7. 带时效的链接不许落盘 ----------
        asset = {
            'name': 'MAA-PRTS-v2.9.0-win-x64.zip', 'size': 100,
            'sha256': 'aa' * 32, 'origin': 'mirror',
            'urls': ['https://cdn.example.com/p.zip?e=1'],
            'github': {'urls': ['https://github.com/x'], 'size': 0, 'sha256': ''},
        }
        st = appupdate._persistable({'tag': 'v2.9.0', 'asset': asset})
        assert 'urls' not in st['asset'], 'Mirror 的加速链接被落盘了（隔天必过期）'
        assert st['asset']['sha256'] == 'aa' * 32 and st['asset']['size'] == 100
        assert st['asset']['github']['urls'], 'GitHub 兜底地址不该被剥'
        gh = {'urls': ['https://github.com/x'], 'sha256': 'bb' * 32}
        assert appupdate._persistable({'asset': gh})['asset']['urls'], \
            'GitHub 的稳定直链被误删了'

        # ---------- 8. 下载计划：**每个源用自己那套校验值** ----------
        plan = appupdate._download_plan(asset)
        assert plan[0][0].startswith('https://cdn.example.com/')
        assert plan[0][1]['sha256'] == 'aa' * 32, 'Mirror 的包没用 Mirror 的哈希'
        assert plan[1][0] == 'https://github.com/x'
        assert plan[1][1]['sha256'] == '', \
            'GitHub 兜底用了 Mirror 的哈希（会稳定报 sha256 不匹配）'
        plain = appupdate._download_plan(gh)
        assert len(plain) == 1 and plain[0][1]['sha256'] == 'bb' * 32

        # ---------- 9. 状态文件里不许出现明文 CDK / 加速链接 ----------
        appupdate._save_state({'tag': 'v2.9.0', 'latest': '2.9.0',
                               'source': 'mirror', 'asset': dict(asset)})
        on_disk = open(appupdate.state_path(), encoding='utf-8').read()
        assert 'cdn.example.com' not in on_disk, '加速链接落盘了'
        assert 'efgh' not in on_disk

        # ---------- 10. 国内源「没有更新」时也要带回到期时间 ----------
        # 用户配了 CDK 但当时恰好没有新版本，设置页也要能显示「（2027-02-01 到期）」，
        # 否则有效期只在有更新那一刻看得到，判断不了该不该续费。
        keep_chk, keep_head, keep_cur, keep_state5 = (
            appupdate.mirror.check, appupdate._head_tag, appupdate._current,
            appupdate._cache[0])
        try:
            appupdate._cache[0] = None
            appupdate._current = lambda: 'v2.9.0'
            appupdate.mirror.check = lambda **kw: {
                'version': 'v2.9.0', 'url': '', 'sha256': '', 'size': 0,
                'updateType': 'full', 'notes': '', 'expiredAt': want,
                'channel': 'stable', 'queryVersion': '', 'withCdk': True,
            }
            appupdate._head_tag = lambda: 'v2.9.0'
            same = appupdate.status(force=True)
            assert same['hasUpdate'] is False, same
            assert same['cdkState'] == 'ok' and same['cdkExpiredAt'] == want, same
        finally:
            (appupdate.mirror.check, appupdate._head_tag, appupdate._current,
             appupdate._cache[0]) = (keep_chk, keep_head, keep_cur, keep_state5)

        # ---------- 11. 接线：路由 / 平台参数 / 前端 ----------
        for r in ('/api/mirror/cdk', '/api/mirror/probe', '/api/mirror/status'):
            assert r in api.ROUTES, r

        py = open(os.path.join(REPO, 'backend', 'core', 'mirror.py'),
                  encoding='utf-8').read()
        assert "OS = 'win'" in py and "ARCH = 'x64'" in py, \
            '平台参数要和上传 workflow 的 os=win / arch=x64 一致（不是 windows/amd64）'
        assert "'MAA-PRTS'" in py, 'RID 不对'

        js = open(os.path.join(REPO, 'frontend', 'app.js'), encoding='utf-8').read()
        for need in ('updateSource', '/api/mirror/cdk', '/api/mirror/probe',
                     'mirrorMsgText', 'data-src='):
            assert need in js, 'app.js 少了 %s' % need
        css = open(os.path.join(REPO, 'frontend', 'style.css'), encoding='utf-8').read()
        assert '.src-opt' in css, '下载源卡片没有样式'

        # 上传 workflow 是对方 PR 带的文件：还没合并时跳过（不影响本地开发）
        yml_path = os.path.join(REPO, '.github', 'workflows', 'mirrorchyan_release.yml')
        if os.path.isfile(yml_path):
            yml = open(yml_path, encoding='utf-8').read()
            assert 'mirrorchyan_rid: MAA-PRTS' in yml, 'workflow 里的 RID 和我们不一致'
            assert 'MirrorChyanUploadToken' in yml
            assert 'os: win' in yml or 'os: ${{ matrix.os }}' in yml
    finally:
        (settings.CONFIG_DIR, settings.SETTINGS_PATH, settings._cache,
         appupdate._cache[0], mirror.KEY_PATH) = keep


def main():
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass
    _isolate_data_root()   # 必须先于一切 core.* 导入（A 组后面 B/C 都会 import）
    print('MAA-PRTS 冒烟测试  %s' % REPO)
    print('-' * 60)
    r = Report()

    r.check('A1 .bat 编码（UTF-8 无 BOM + CRLF）', check_bat_encoding)
    r.check('A2 全部 .py 可编译', check_py_compile)

    tmp = tempfile.mkdtemp(prefix='maaprts-smoke-unit-')
    try:
        settings_mod = _patch_settings(tmp)
        r.check('B1 DPAPI 加解密往返', check_vault_roundtrip)
        r.check('B2 DPAPI 篡改必报错', check_vault_tamper)
        r.check('B3 tokens 随账号 skd 段（去重/备注/不外泄）', lambda: check_tokens_in_accounts(tmp))
        r.check('B4 旧 tokens.txt 自动迁移', lambda: check_tokens_migration(tmp))
        r.check('B5 坏 skd 逐条跳过并点名', lambda: check_tokens_bad_skd(tmp))
        r.check('B6 畸形旧 txt 留证并警告', lambda: check_tokens_bad_txt(tmp))
        r.check('B7 作业 json 修正后 MaaCore 可解析', check_copilot_normalize)
        r.check('B8 难度位标志（普通/突袭/通用）', check_copilot_difficulty)
        r.check('B9 突袭关拆普通/突袭两行', check_copilot_variants)
        r.check('B10 悖论清单与解锁推算', check_paradox_plan)
        r.check('B11 悖论写 MAA 的命名', check_maa_paradox_name)
        r.check('B12 v1 作业默认练度（压级号不再误推）', check_copilot_v1_default_req)
        r.check('B13 旧布局 config/skland 压平迁移', lambda: check_layout_migration(settings_mod, tmp))
        r.check('B14 MAA 干员 JSON 解析与练度映射', lambda: check_operbox_parse(tmp))
        r.check('B15 从 MAA 直接建号（无 token）', lambda: check_create_from_maa(tmp))
        r.check('B16 账号手动排序（accountOrder）', lambda: check_account_order(tmp))
        r.check('B17 MAA 导入账号只比等级', check_maa_import_level_only)
        r.check('B18 剧情关不进搜索', check_story_stage_filter)
        r.check('B19 主线难度变体（简单/标准/磨难/险地）', check_mainline_difficulty_variants)
        r.check('B20 资源包生成幂等（版本/指纹）', check_pack_idempotent)
        r.check('B21 资源更新校验（sha256/条数）', check_pack_verify)
        r.check('B22 程序自更新（版本比较/安装包/替换边界）', check_app_update)
        r.check('B23 作业黑名单（maa:// 代码归一化 + 出口过滤）', lambda: check_op_blacklist(tmp))
        r.check('B24 抽卡统计（星级归一/保底/池合并/终末地翻页/武器口径/跨游戏隔离）', lambda: check_gacha_stats(tmp))
        r.check('B25 森空岛签到（两套口径/已签到判定/403/跳过/去重）', lambda: check_signin(tmp))
        r.check('B26 skland HTTP 错误响应体进任务日志（401 鉴别信息）', lambda: check_skland_http_body(tmp))
        r.check('B27 app.log 失败现场（森空岛响应体全量 + 任务失败摘要/traceback）', lambda: check_applog_capture(tmp))
        r.check('B28 推荐排序分档 + 详情缺练度/缺人提示', check_copilot_rank_band)
        r.check('B29 剧情关双视图 + 森空岛进度解析', lambda: check_story_stages(tmp))
        r.check('B30 日志观测（增量/轮转/停滞判定/运行记录）', lambda: check_asstlog(tmp))
        r.check('B31 多账号编排（切号名/一账号一档案/作业列表）', lambda: check_multiacct(tmp))
        r.check('B32 助手工具白名单 + 写操作闸门 + CLI 契约', lambda: check_agent_cli(tmp))
        r.check('B33 任务编排（GUI 队列剔除 Copilot/直连序列/档案隔离）', lambda: check_maaplan(tmp))
        r.check('B34 活动关导航（区域行号/页面判别/主线关不点）', lambda: check_stagenav(tmp))
        r.check('B35 老故事集导航（曲谱入口/卡片模板/EX 切换）', lambda: check_story_nav(tmp))
        r.check('B36 打关预检（前置关/练度/连锁/卡在哪关）', lambda: check_stage_precheck(tmp))
        r.check('B37 环境检测（配置来源/静默/替用户启动/任务前闸门）', lambda: check_envcheck(tmp))
        r.check('B38 设置页接口（token 读写/掩码/切号名归一）', lambda: check_settings_panel(tmp))
        r.check('B39 培养干员（练度导入/材料暂停/续跑/战斗日志）', lambda: check_oper_train(tmp))
        r.check('B40 全局 json 不炸账号列表（train-plan/畸形 account 段）', lambda: check_config_globals(tmp))
        r.check('B41 每关只打要打的档（默认突袭/@后缀逐关/不再垫普通）', lambda: check_raid_order(tmp))
        r.check('B42 工具调用断链自愈 + 点名作业真的生效', lambda: check_agent_tool_chain(tmp))
        r.check('B43 逐关战报 + 失败换作业重挂 + 分段扫图', lambda: check_battle_retry(tmp))
        r.check('B44 当期活动导航（有效期/指代/模板/点结算页/名单核对）', lambda: check_event_nav(tmp))
        r.check('B45 资源包缺分区（EX/S 推断/默认不补前置/突袭不降级）', lambda: check_stage_infer(tmp))
        r.check('B46 牛杂小工具（小游戏/活动商店/黑名单位置/卡教程提示）', lambda: check_maa_tool(tmp))
        r.check('B47 卫戍协议（核心检测/版本目录扫描/状态兜底/MAA 连接默认值/选项清洗/核心补丁）', lambda: check_garrison(tmp))
        r.check('B48 干员替换（塞1←黍1：匹配/写入/干员组/不触发边界）', check_copilot_substitution)
        r.check('B49 定时任务（清洗/下次运行/链式串接/参数解析）', lambda: check_scheduler(tmp))
        r.check('B50 切号名绑定（配置文件优先/手填优先/助手存尾号）', lambda: check_account_bind(tmp))
        r.check('B51 复刻活动 OS + TL 收尾（只留商店/复刻标记/最新活动指向 OS）', lambda: check_event_os(tmp))
        r.check('B52 多 MAA 多模拟器编排 + 领奖 skill + 默认用当前账号',
                lambda: check_multi_emu_batch(tmp))
        r.check('B53 多开三处硬伤（分区直点/地址传到 MaaCore/严格不换设备/日志落盘）',
                lambda: check_multi_emu_address(tmp))
        r.check('B54 导航从任意页起步（不盲点终端大卡/提示条定点比对/已在地图不绕路）',
                lambda: check_nav_from_stage_list(tmp))
        r.check('B55 右栏日志按账号分栏（序列化不带句柄/前缀补齐/owners 过滤/子进程入口）',
                lambda: check_task_log_isolation(tmp))
        r.check('B56 页面识别+基建确认框+多账号默认导航+MAA 风格日志',
                lambda: check_pages_skills_logs(tmp))
        r.check('B57 跨分区分段导航（OS-10 → 先切 EX 区再挂 OS-EX-1）',
                lambda: check_cross_zone_segments(tmp))
        r.check('B58 散点关卡（S 关）：认格子→点进编队→单作业模式一关一趟',
                lambda: check_scatter_stages(tmp))
        r.check('B59 定时任务预设（预设表/找程序/缺路径兜底/脱敏守卫）',
                lambda: check_schedule_presets(tmp))
        r.check('B60 实例绑定与渠道（地址钉在账号上/钉死不换台/b服按Bilibili）',
                lambda: check_emu_binding(tmp))
        r.check('B61 客户端类型进任务参数 / 停止能按账号点名',
                lambda: check_client_and_stop(tmp))
        r.check('B62 多开启动（按地址反查实例号/启动那一台/只等那台上线）',
                lambda: check_emu_auto_start(tmp))
        r.check('B63 一路一个进程（多开第二个号不再把前面那路跑挂）',
                lambda: check_one_engine_per_proc(tmp))
        r.check('B64 退出确认点 ✕（不再按 ESC 把游戏关掉）',
                lambda: check_exit_confirm(tmp))
        r.check('B65 难度口径（要突袭就排突袭 / 排不出来报 raidMissing）',
                lambda: check_raid_variant(tmp))
        r.check('B66 暂停真停（按账号记账 / 段循环收手 / 不误伤别的号）',
                lambda: check_pause_stops(tmp))
        r.check('B67 主线导航（章号解析/18 张卡模板/格子定位/主页图标标定）',
                lambda: check_mainstory_nav(tmp))
        r.check('B68 主线作战环境（剧情/标准/磨难：认得准、切得对、不误切）',
                lambda: check_story_difficulty(tmp))
        r.check('B69 同账号串行 + 导航带难度（不抢界面、不切错档、不只导航不切）',
                lambda: check_parallel_guard(tmp))
        r.check('B70 游戏没跑就自己唤醒（不干等、轮询不刷屏）',
                lambda: check_game_wake(tmp))
        r.check('B71 结束活动的商店导航（TL：卡片灰条/节点剩余时间，模板与 roi 绑死）',
                lambda: check_closed_shop_nav(tmp))
        r.check('B72 多账号每个号先唤醒切号（不重复补、不改原步骤、引导卡片接线）',
                lambda: check_multi_account_wake(tmp))
        r.check('B73 主题包与开机自启（按需下载/降级/sha/防穿越/默认不勾自启）',
                lambda: check_theme_autostart(tmp))
        r.check('B74 主题切换不报错（保存回值/本地快照/已装不消失）',
                lambda: check_theme_switch(tmp))
        r.check('B75 国内源 Mirror 酱（默认值/错误码/按源校验/时效链接不落盘）',
                lambda: check_mirror_source(tmp))
        r.check('B76 桌宠点一下播随机动作（点击与定时共用 / 播不起来也回待机）',
                lambda: check_theme_pet(tmp))
        r.check('B77 多开分组只认设备（同一台模拟器不许拆成两个进程）',
                lambda: check_emulator_group(tmp))
        r.check('B78 绿票 / 黄票商店（从主界面直跑 / 黄票必须先确认才连模拟器）',
                lambda: check_maatools_shop(tmp))
        r.check('B79 单账号先看界面再干活（在主界面就不重启客户端 / 多账号必须真切号）',
                lambda: check_home_before_task(tmp))
        r.check('B80 中文关键词兜底（「结城理模组」→ 作业站全文搜 / 关键词+关卡锁定）',
                lambda: check_keyword_search(tmp))
        r.check('B81 多账号一键长草（读每号配置的理智作战关卡 / 白本兜底 / 不自己导航）',
                lambda: check_daily_longgrass(tmp))
        r.check('B82 程序图标（美术源 → 七档 ICO / 美术源缺失退回占位图）',
                lambda: check_app_icon(tmp))
        r.check('B83 换完 exe 刷图标缓存（不刷重启也不管用 / 装失败不白刷）',
                lambda: check_icon_cache_refresh(tmp))
        r.check('B84 干员头像按需下载（缓存优先 / 索引决定走镜像 / 兜底 / 负缓存）',
                lambda: check_avatar_cache(tmp))
        r.check('B85 账号头像（设置决定游戏内/看板娘 / 都没有退首字 / 资源统一 pack-data）',
                lambda: check_account_avatar(tmp))
        r.check('B86 作业详情带简介与干员头像（简介原样下传 / charId 来自资源包）',
                lambda: check_op_detail_desc(tmp))
        r.check('B87 卫戍协议战绩（图标零打包 / 三个接口拼装 / 界面结构）',
                lambda: check_garrison_stat(tmp))
        r.check('B88 干员练度 + 账号头像设置（快照直读 / 图标零打包 / 非法值回默认）',
                lambda: check_training(tmp))
        r.check('B89 多账号排程/一键长草也要过环境闸（模拟器没开先替你开）',
                lambda: check_plan_env_gate(tmp))
        r.check('B90 高危操作只确认一次（黄票商店重试/换号不再弹卡）',
                lambda: check_one_confirm(tmp))
        r.check('B91 新活动散点地图（DS）：剧情关自动跳过 / 没解锁要说清楚',
                lambda: check_ds_scatter_story(tmp))
        r.check('B92 DS 作业按推图顺序跑 / 剧情只认 ST-1（手动过剧情时）',
                lambda: check_ds_order(tmp))
        r.check('B93 DS 整图活动：补 DS-TR-1，整包直接交给 MAA',
                lambda: check_ds_handoff(tmp))
        r.check('B94 同名代号取最新活动 / 作业按推图排序 / 暂停真能停',
                lambda: check_ds_latest_and_stop(tmp))
        r.check('B95 终末地素材：id 映射 / 缓存落盘 / 前端分流',
                lambda: check_ef_art(tmp))
        r.check('B96 终末地练度：整账号一次拉 / 字段精简 / 竖图保比例',
                lambda: check_ef_train(tmp))
        r.check('B97 解锁链只补基础区 / MAA 资源缺关卡要提前说',
                lambda: check_chain_zone_and_res(tmp))
        r.check('B98 补充低信赖干员默认勾选 / 说了不要才关',
                lambda: check_trust_fill_default(tmp))
        r.check('B99 任务链路图：节点幂等 / 逐关染色 / 失败收尾',
                lambda: check_task_steps(tmp))
        r.check('B100 未许之地复刻导航（UR 模板/分区/商店奖励 + DS 结束态收尾）',
                lambda: check_event_ur(tmp))
        r.check('B101 复刻活动排单口径修正（打过照打普通 + EX 末关突袭 / 没打过含 TR 全套）',
                lambda: check_event_reprint_rule(tmp))
        r.check('B102 翻车只重挂翻车分区 + 所有任务都有进度节点',
                lambda: check_retry_and_all_progress(tmp))
        r.check('B103 干员黑名单过滤作业（单煌 v1 作业不再出现 / 详情提示已隐藏）',
                lambda: check_char_blacklist_filter(tmp))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    r.check('C1 启动 + 只读接口 + 目录零污染', check_boot_smoke)

    print('-' * 60)
    if r.fails:
        print('结果：FAIL（%d 项未通过）' % r.fails)
        return 1
    print('结果：全部通过')
    return 0


def check_ds_scatter_story(tmp):
    """B91 新活动散点地图（DS）：剧情关自动跳过 + 没解锁要说清楚

    用户 2026-12-02 的三句话定了这条路的边界：
      · 「美梦时间点进去，需要过关 DS-ST-1 才会显示 DS-TR-1，打过 DS-TR-1
         才会显示 DS-1」——解锁链是游戏定的，剧情关的点击归我们；
      · 「没有 DS-1，MAA 作业集好像会卡住」——散点地图上 MaaCore 的
         ClickStageName 一个关都认不出，会一直干等到超时；
      · 「教程关卡交给 MAA 就行，过剧情关卡就行」——TR/战斗关不归这里管。

    所以这里钉四件事：代号能解析成布局键、剧情关的点击顺序、没标定的关
    **明确失败且一次都不点**、活动主页不能被误判成「已经在地图上」。
    """
    _reset_config(tmp)
    import io as _io

    from PIL import Image

    from core import eventnav, maacore, maaplan, scatter, stagenav

    # ---- ① 代号形状：DS-1 / DS-ST-1 都要解析得出 ----
    # cell_index 只认 -S-<数字>，DS 的关全被判成 0，分派就退回 MaaCore，
    # 然后在散点地图上找不到关卡、干等超时（用户报的就是这个）。
    assert scatter.cell_key('DS-1') == '1'
    assert scatter.cell_key('DS-ST-1') == 'ST-1'
    assert scatter.cell_key('DS-TR-1') == 'TR-1'
    assert scatter.cell_key('DS-EX-1') == 'EX-1'
    assert scatter.cell_key('1-7') == '' and scatter.cell_key('OS') == ''
    assert scatter.has('DS-1') and scatter.has('DS-ST-1')
    assert scatter.node_kind('DS', 'ST-1') == 'story', 'ST-1 要标成剧情关'
    assert scatter.node_kind('DS', '1') == ''

    # ---- ② 模板齐全（打包漏文件时这里当场暴露）----
    lay = scatter.LAYOUTS['DS']
    specs = [v for v in (lay.get('cells') or {}).values()]
    specs += [lay[k] for k in ('story', 'start', 'skip', 'skip_ok', 'got_ok',
                               'formation', 'map')]
    for spec in specs:
        name = spec.get('tpl') if isinstance(spec, dict) else spec
        assert scatter._tpl(name), '缺 DS 散点模板：%s' % name
    assert lay['zone'] == 'base', '美梦时间对应 eventnav 的 base 分区'

    # ---- ③ 合成帧（都用真模板贴回原位，和真机同一套识别）----
    def frame(items, size=(1920, 1080), bg=(40, 44, 56)):
        im = Image.new('RGB', size, bg)
        for name, xy in items:
            p = scatter._tpl(name) or eventnav._tpl_path(name)
            assert p, '缺模板 %s' % name
            im.paste(Image.open(p).convert('RGB'), xy)
        buf = _io.BytesIO()
        im.save(buf, 'PNG')
        return buf.getvalue()

    map_f = frame([('DSst1.png', (215, 365)), ('DS_logo.png', (210, 845))])
    detail_f = frame([('DSstory.png', (1360, 380))])
    story_f = frame([('DSskip.png', (1660, 48))])
    confirm_f = frame([('DSskipok.png', (1160, 655))])
    got_f = frame([('DSgotok.png', (915, 915))])
    map_done = frame([('DS_map.png', (100, 848))])      # ST-1 打完，节点没了
    home_f = frame([('DS_zone.png', (1510, 825))])      # 活动主页：只有美梦时间

    class FakeTouch:
        """按 tap 次数切帧：0 次=地图，点一次换一屏"""

        def __init__(self, frames):
            self.frames = frames
            self.taps = []

        def ready(self):
            return True, 'adb 正常（测试桩）'

        def shot(self):
            return self.frames[min(len(self.taps), len(self.frames) - 1)]

        def tap_px(self, x, y):
            self.taps.append((int(x), int(y)))

        def tap(self, x, y):
            self.taps.append((int(x), int(y)))

        def back(self):
            self.taps.append((-1, -1))

    old_sleep = scatter.time.sleep
    scatter.time.sleep = lambda *a, **k: None
    try:
        # ---- ④ 剧情关的点击顺序：节点 → 开始剧情 → 跳过 → 确认 → 收物资 ----
        t = FakeTouch([map_f, detail_f, story_f, confirm_f, got_f, map_done])
        ok, why = scatter.open_story(t, 'DS', 'ST-1', lambda *_: None)
        assert ok, why
        assert len(t.taps) == 5, t.taps
        assert 200 <= t.taps[0][0] <= 520 and 350 <= t.taps[0][1] <= 460, \
            '第一下必须落在 ST-1 的 ROI 里：%s' % (t.taps[0],)
        assert 1660 <= t.taps[2][0] <= 1822, \
            '第三下要点剧情页右上的「跳过」：%s' % (t.taps[2],)

        # 之前看过的剧情：点「开始剧情」后游戏自己回地图，不能死等「跳过」
        t2 = FakeTouch([map_f, detail_f, map_done, map_done])
        ok2, why2 = scatter.open_story(t2, 'DS', 'ST-1', lambda *_: None)
        assert ok2, why2
        assert len(t2.taps) == 2, t2.taps

        # ---- ⑤ run_stories：把地图上挂着的剧情关过掉，过完就没动作 ----
        t3 = FakeTouch([map_f, detail_f, story_f, confirm_f, got_f,
                        map_done, map_done])
        n = scatter.run_stories(t3, 'DS', lambda *_: None)
        assert n == 1, n
        assert scatter.run_stories(FakeTouch([map_done]), 'DS',
                                   lambda *_: None) == 0, '没有剧情关时不该有动作'

        # ---- ⑥ 没标定/没解锁的战斗关：明确失败，且一次都不点 ----
        # 这就是「MAA 作业集卡住」的正解：别把散点地图扔给 ClickStageName 干等。
        class FakeEng:
            stopped = False

            def __init__(self, *a, **k):
                self.chains = []

            def open(self):
                return self

            def connect(self, *a, **k):
                return True

            def append(self, typ, params):
                self.chains.append({'ok': True, 'why': ''})
                return 1

            def start(self):
                return True

            def wait(self, timeout=None, poll=1.0):
                return True

            def stop(self):
                pass

            def close(self):
                pass

        t4 = FakeTouch([map_done])
        old = (stagenav.Touch, maacore.Engine, eventnav.run,
               scatter.run_stories, maaplan._connection)
        stagenav.Touch = lambda *a, **k: t4
        maacore.Engine = FakeEng
        eventnav.run = lambda *a, **k: (True, 'ok')
        scatter.run_stories = lambda *a, **k: 0
        maaplan._connection = lambda d, profile=None: {
            'adb_path': 'adb', 'address': '127.0.0.1:5555',
            'config': 'General', 'touch': 'MiniTouch', 'maa_dir': d}
        try:
            spec = {'maaDir': tmp, 'copilot': {},
                    'copilotList': [{'filename': 'x.json',
                                     'stage_name': 'DS-1',
                                     'is_raid': False}]}
            r = maaplan.run_scatter(spec, tid=None, timeout=60)
            assert not r['ok'], r
            assert '还没开放' in r['error'], r['error']
            assert t4.taps == [], '没标定的关绝不能盲点：%s' % (t4.taps,)
        finally:
            (stagenav.Touch, maacore.Engine, eventnav.run,
             scatter.run_stories, maaplan._connection) = old
    finally:
        scatter.time.sleep = old_sleep

    # ---- ⑦ 活动主页 ≠ 地图：DS 的 base 在主页也有，不能拿它当锚 ----
    # 2026-12-16 DS 结束后 map 锚换成主页左下角的活动 logo（DS_logo.png）
    ent = eventnav.ENTRIES['DS']
    assert ent.get('map'), 'DS 要写 map 锚'
    assert eventnav._on_map(map_f, ent) is True, '活动主页要判成在「活动地图」上'
    assert eventnav._on_map(home_f, ent) is False, \
        '没有活动 logo 的页面不能判成在地图上'


def check_ds_order(tmp):
    """B92 DS 作业按推图顺序跑 + 剧情只点 ST-1（2026-12-02）

    用户截图里搜活动名，作业站返回的关卡是 DS-7、DS-8、DS-6…DS-1、DS-2：
    接口按热度 / 时间混排。散点地图是一关一关点进去的，顺序错了第一关就会
    去点还没解锁的格子。这条用例钉三件事：

      · ``sort_rows`` 把乱序的代号排成 ST-1 → TR-1 → DS-1 → DS-2 → …；
      · 布局里写死的 ``story_keys`` 只有 ST-1，``run_stories(only=...)``
        在地图上还挂着别的剧情节点时也不许多点；
      · 代号能查到资源行（``stage_by_code``），有关卡名和 flow 位置才排得出
        推图顺序。
    """
    _reset_config(tmp)
    from core import resources, scatter

    rows = [{'stage_name': c} for c in
            ('DS-7', 'DS-8', 'DS-6', 'DS-5', 'DS-4', 'DS-1', 'DS-2')]
    got = [r['stage_name'] for r in scatter.sort_rows(rows)]
    assert got == ['DS-1', 'DS-2', 'DS-4', 'DS-5', 'DS-6',
                   'DS-7', 'DS-8'], got

    rows = [{'stage_name': c} for c in
            ('DS-1', 'DS-EX-2', 'DS-TR-1', 'DS-ST-1')]
    got = [r['stage_name'] for r in scatter.sort_rows(rows)]
    assert got == ['DS-ST-1', 'DS-TR-1', 'DS-1', 'DS-EX-2'], got

    assert scatter.LAYOUTS['DS'].get('story_keys') == ('ST-1',), \
        'DS 只该替用户过 ST-1'
    row = resources.stage_by_code('DS-7')
    assert row and (row.get('code') or '').upper() == 'DS-7', row

    # 只过 ST-1：地图上认得到两个剧情节点时，也只点 ST-1
    calls = []
    old = (scatter.cells_of, scatter.node_kind, scatter.is_here,
           scatter.open_story, scatter.time.sleep)

    class T:
        def shot(self):
            return b'x'

    scatter.cells_of = lambda d, p: {'ST-1': (11, 12), 'X-1': (21, 22)}
    scatter.node_kind = lambda p, k: 'story'
    scatter.is_here = lambda d, p: True
    scatter.open_story = lambda t, p, k, log=None, pos=None: (
        calls.append(k), (True, ''))[1]
    scatter.time.sleep = lambda *a, **k: None
    try:
        n = scatter.run_stories(T(), 'DS', lambda *_: None, only=('ST-1',))
    finally:
        (scatter.cells_of, scatter.node_kind, scatter.is_here,
         scatter.open_story, scatter.time.sleep) = old
    assert n == 1 and calls == ['ST-1'], (n, calls)


def check_ds_handoff(tmp):
    """B93 DS 整图活动：补 DS-TR-1，过完 ST-1 整包交给 MAA（2026-12-02）

    用户口径：「DS 活动我们只需要帮助用户过了 DS-ST-1 就行了，然后 MaaCore
    内置运行 DS-TR-1、DS-1 到 8 的作业集合」，并特别指出「如果没有
    DS-TR-1，MAA 的这个作业集会报错」。这条用例钉三件事：

      · ``LAYOUTS['DS']`` 声明了 handoff / chain，OS 没有（S 关仍走单作业模式，
        MAA 认不出积雪地图）；
      · 用户只说「DS-1 到 8」时 :func:`skills._pad_chain` 把 DS-TR-1 补到最前
        面；已经点名了、纯刷理智、OS 的活动都不补；
      · ``run_scatter(stories_only=True)`` 只调 ``run_stories``，一个关卡都
        不点、也不开 MaaCore 引擎 —— **这条现在是留给手动过剧情的**（2026-12-02
        下午用户实测 MAA 自己会点 ST-1，要求先不替他点，但功能别删）；
      · ``skill_fight`` 的 DS 路由：**只调一次 run_core**，不再先跑一遍剧情，
        日志里要提醒「开头可能停一分钟」。
    """
    _reset_config(tmp)
    sys.path.insert(0, os.path.join(REPO, 'backend'))
    from core import maaplan, scatter, skills
    import core.stagenav as stagenav

    assert scatter.handoff_of('DS') and scatter.chain_of('DS') == ('TR-1',)
    assert not scatter.handoff_of('OS') and scatter.chain_of('OS') == ()

    st = ['DS-1', 'DS-2', 'DS-8']
    pre, added = skills._pad_chain(st, 'copy', lambda *_: None)
    assert (pre, added) == ('DS', ['DS-TR-1']), (pre, added)
    assert st[0] == 'DS-TR-1', st
    assert skills._pad_chain(['DS-TR-1', 'DS-1'], 'copy',
                             lambda *_: None)[1] == []
    assert skills._pad_chain(['DS-1'], 'fight', lambda *_: None) == ('', [])
    assert skills._pad_chain(['OS-S-1'], 'copy', lambda *_: None) == ('', [])

    seen = {'stories': 0, 'open': 0}
    old = (maaplan._conn_for, maaplan.maa.running_in, scatter.is_here,
           scatter.run_stories, scatter.cells_of, scatter.open_stage,
           stagenav.Touch)

    class T:
        def ready(self):
            return True, 'adb 正常'

        def shot(self):
            return b'x'

    maaplan._conn_for = lambda spec: {
        'adb_path': 'adb', 'address': 'emulator-5554',
        'config': 'General', 'touch': 'MiniTouch'}
    maaplan.maa.running_in = lambda d: False
    stagenav.Touch = lambda *a, **k: T()
    scatter.is_here = lambda d, p: True
    scatter.cells_of = lambda d, p: {'ST-1': (1, 2)}
    scatter.run_stories = lambda t, p, log=None, only=None, rounds=4: (
        seen.__setitem__('stories', seen['stories'] + 1), 1)[1]
    scatter.open_stage = lambda *a, **k: (
        seen.__setitem__('open', seen['open'] + 1), (True, ''))[1]
    try:
        r = maaplan.run_scatter({'maaDir': tmp, 'clientType': 'Official',
                                 'stages': ['DS-TR-1', 'DS-1'],
                                 'copilotList': []}, stories_only=True)
    finally:
        (maaplan._conn_for, maaplan.maa.running_in, scatter.is_here,
         scatter.run_stories, scatter.cells_of, scatter.open_stage,
         stagenav.Touch) = old
    assert r.get('ok') and r.get('went') == 1, r
    assert seen['stories'] == 1 and seen['open'] == 0, seen

    # 「不用切号」只关 StartUp，导航照做（2026-12-02）：任务表里剔掉 startup，
    # 但 Copilot 还在——不剔的话用户说「别换号」我们还是跑了一遍开始唤醒
    cp = [{'filename': os.path.join(tmp, 'a.json'), 'stage_name': 'DS-1'}]
    seq = maaplan.core_tasks({'tasks': ['startup', 'copilot'],
                              'copilotList': cp, 'maaDir': tmp}, tmp)
    assert [t for t, _ in seq] == ['StartUp', 'Copilot'], seq
    seq = maaplan.core_tasks({'tasks': ['startup', 'copilot'], 'noStartUp': True,
                              'copilotList': cp, 'maaDir': tmp}, tmp)
    assert [t for t, _ in seq] == ['Copilot'], seq

    # 路由：整包直接交给 run_core（多作业模式），不再先跑剧情（2026-12-02 下午）
    calls = []
    logs = []
    orig2 = (maaplan.run_scatter, maaplan.run_core, skills._account_file,
             skills._maa_dir_of, skills._spec_kw, skills._account_name_tail)

    def fake_scatter(spec, tid=None, timeout=None, stories_only=False):
        calls.append(('scatter', stories_only))
        return {'ok': True, 'went': 1}

    def fake_core(spec, tid=None, timeout=None):
        calls.append(('core', [r['stage_name'] for r in spec['copilotList']]))
        return {'ok': True, 'stage_trail': [], 'stages_failed': [],
                'chains': [], 'timed_out': False, 'failed_stage': '',
                'failed_why': '', 'swaps': [], 'paused': '', 'pauseDetail': '',
                'trained': {}, 'trainSummary': {}, 'stageReport': 'trail'}

    skills._account_file = lambda n: 'a.json'
    skills._maa_dir_of = lambda f: tmp
    skills._account_name_tail = lambda f: ''
    skills._spec_kw = lambda f: {}
    maaplan.run_scatter = fake_scatter
    maaplan.run_core = fake_core
    try:
        skills.skill_fight({'stages': ['DS-1'], 'mode': 'copy',
                            'account': 'a.json', 'precheck': False,
                            'copilotList': [
                                {'filename': 't.json', 'stage_name': 'DS-TR-1'},
                                {'filename': 'a.json', 'stage_name': 'DS-1'}]},
                           lambda m, *a: logs.append(str(m) % a if a else str(m)))
    finally:
        (maaplan.run_scatter, maaplan.run_core, skills._account_file,
         skills._maa_dir_of, skills._spec_kw, skills._account_name_tail) = orig2
    assert [c[0] for c in calls] == ['core'], calls
    assert calls[0][1][0] == 'DS-TR-1', calls
    assert any('一分钟' in x for x in logs), logs        # 提醒用户别急着停

    # 作业集缺 TR-1：宁可报错也不硬跑（用户原话：没有它 MAA 会报错）
    skills._account_file = lambda n: 'a.json'
    skills._maa_dir_of = lambda f: tmp
    skills._account_name_tail = lambda f: ''
    skills._spec_kw = lambda f: {}
    maaplan.run_scatter = fake_scatter
    maaplan.run_core = fake_core
    calls.clear()
    try:
        raised = ''
        try:
            skills.skill_fight({'stages': ['DS-1'], 'mode': 'copy',
                                'account': 'a.json', 'precheck': False,
                                'copilotList': [
                                    {'filename': 'a.json',
                                     'stage_name': 'DS-1'}]},
                               lambda *_: None)
        except ValueError as e:
            raised = str(e)
    finally:
        (maaplan.run_scatter, maaplan.run_core, skills._account_file,
         skills._maa_dir_of, skills._spec_kw, skills._account_name_tail) = orig2
    assert 'DS-TR-1' in raised and not calls, (raised, calls)


def check_ds_latest_and_stop(tmp):
    """B94 同名代号取最新活动 / 作业按推图排序 / 暂停真能停（2026-12-02 晚）

    用户真机报的三件事，根因各不相同：

      1. 「挂完教程关卡不是挂 DS-1，而是 DS-3」+「助手说 DS 的前置是 DP-6」：
         ``stageplan.stage_index`` 用 ``setdefault`` 建索引，同名代号留下的是
         **资源包里第一条**——老活动 act1dp 也有 DS-1 / DS-2（「午间休息！」），
         于是 flow / chain 全按老活动算：DP-1~DP-6 被当成 DS 的前置，预检排序
         也把 DS-3 排到最前。修法是同名代号改取活动开始时间最晚的那条（和
         ``resources.stage_by_code`` 同一口径），另外交给 MAA 前再按推图顺序
         排一遍（``scatter.sort_codes``）。
      2. 「按了暂停，作业集还在一直翻 DS-3」：MAA 的多作业链会把「这一份被停」
         当成「这份作业不行」接着换下一份；``_wait_run`` 看到 ``eng.stopped``
         还继续等，等于没停。现在立刻补一刀并返回「没跑完」，上层不再重挂、
         ``finally`` 里的 ``close()`` 把任务掐掉。
      3. 顺带修掉一个埋着的坑：自己导航前的 ``eng.stop()`` 会把 ``stopped``
         永久置 True，``_retry_failed`` 就以为「用户按了停止」，翻车后从不换
         作业。现在内部叫停走 ``soft_stop()``，只有用户停才置位。
    """
    import inspect
    sys.path.insert(0, os.path.join(REPO, 'backend'))
    from core import maacore, maaplan, scatter, stageplan

    # ---- ① 同名代号只认最新活动 ----
    row = stageplan.row_of('DS-1')
    assert row.get('stageId') == 'act56side_01', row
    assert row.get('zoneName') == '美梦时间', row
    pre = stageplan.prereq_codes('DS-1')
    assert not [c for c in pre if c.startswith('DP-')], pre      # 别把 DP 当前置
    plan = stageplan.expand(['DS-1', 'DS-2', 'DS-3', 'DS-8', 'DS-TR-1'])
    codes = [x['code'] for x in plan]
    assert codes == ['DS-TR-1', 'DS-1', 'DS-2', 'DS-3', 'DS-8'], codes

    # ---- ② 作业按推图顺序排（进 MAA 的顺序）----
    got = scatter.sort_codes(['DS-3', 'DS-8', 'DS-1', 'DS-TR-1', 'DS-2'])
    assert got == ['DS-TR-1', 'DS-1', 'DS-2', 'DS-3', 'DS-8'], got
    assert scatter.sort_codes(['DS-1']) == ['DS-1']
    assert scatter.sort_codes([]) == []

    # ---- ③ 暂停：stopped 之后不许再等，且真的补一刀 ----
    class FakeEng:
        stopped = True

        def __init__(self):
            self.stops = 0

        def stop(self):
            self.stops += 1

        def wait(self, timeout=None, poll=1.0):
            raise AssertionError('用户已经按了停止，不该再 wait')

        def running(self):
            return True

    eng = FakeEng()
    t0 = time.time()
    ok = maaplan._wait_run(eng, 600, lambda *_: None, {})
    assert ok is False and eng.stops >= 1, (ok, eng.stops)
    assert time.time() - t0 < 2, '停止后还在干等'

    # soft_stop 不置 stopped（内部导航用），stop 才置位
    e = maacore.Engine.__new__(maacore.Engine)
    e._handle = None
    e.stopped = False
    e.stopped_by_user = False
    e.soft_stop()
    assert e.stopped is False and e.stopped_by_user is False
    e.stop(external=True)
    assert e.stopped is True and e.stopped_by_user is True

    # run_core 自己导航那段必须走 soft_stop（旧代码 eng.stop() 埋了「不换作业」的坑）
    src = inspect.getsource(maaplan.run_core)
    assert 'eng.soft_stop()' in src, '内部导航还在用 stop()，会把 stopped 置脏'


def check_ef_art(tmp):
    """B95 终末地素材：id → 图源映射 / 缓存落盘 / 前端分流（2026-12-09）

    抽卡界面的图标一直只有首字块：后端只认方舟那套 ``/api/avatar/<charId>``
    （PRTS 镜像），终末地的 ``chr_0004_pelica`` / ``wpn_lance_0017`` 它当然没有。

    现在多了一条 :mod:`core.efart`：id 前缀直接拼 BeyondUID 资源镜像的地址
    （``charicon/icon_<charId>.png``、``charremoteicon700/…``、``itemiconbig/
    <weaponId>.png``），下回来压成 WebP 落 ``config/cache/ef/``。这条用例只钉
    纯逻辑，不联网——真正的下载在界面自测里验过（22 个干员全命中，37 把武器
    缺 1 把新六星 ``wpn_lance_0017``）。
    """
    import inspect
    sys.path.insert(0, os.path.join(REPO, 'backend'))
    from core import efart

    # ---- ① id → 地址：三种类型的目录和文件名都不能错 ----
    base = 'https://lulush.microgg.cn/BeyondUID/resource/'
    assert efart.url_of('char', 'chr_0004_pelica') == \
        base + 'charicon/icon_chr_0004_pelica.png', efart.url_of('char', 'chr_0004_pelica')
    assert efart.url_of('splash', 'chr_0004_pelica') == \
        base + 'charremoteicon700/icon_chr_0004_pelica.png'
    assert efart.url_of('weapon', 'wpn_pistol_0002') == \
        base + 'itemiconbig/wpn_pistol_0002.png'
    assert efart.url_of('CHAR', 'chr_0004_pelica').endswith('charicon/icon_chr_0004_pelica.png')

    # ---- ② 非法输入一律 KeyError（拼 URL 前必须卡死，防目录穿越）----
    for kind, cid in (('xxx', 'chr_0004_pelica'), ('char', '../etc/passwd'),
                      ('char', 'chr 0004'), ('char', ''), ('char', 'a' * 80)):
        try:
            efart.url_of(kind, cid)
        except KeyError:
            pass
        else:
            raise AssertionError('未拦住：%r / %r' % (kind, cid))

    # ---- ③ 缓存落在数据根下，写到哪读哪 ----
    d = efart.cache_dir()
    assert d.startswith(str(tmp)), d                     # 别写到真实用户目录
    raw = b'\x89PNG\r\n\x1a\n' + b'0' * 600           # 头对、够大
    efart._save('char', 'chr_0004_pelica', raw, 'png')
    p, ext = efart._path_of('char', 'chr_0004_pelica')
    assert ext == 'png' and os.path.isfile(p), (p, ext)
    assert efart.stats()['files'] >= 1
    efart.clear()
    assert efart._path_of('char', 'chr_0004_pelica') == ('', '')

    # ---- ④ 压图：按比例缩，别把竖版头图裁成方的 ----
    from PIL import Image
    buf = io.BytesIO()
    Image.new('RGBA', (152, 212), (255, 0, 0, 255)).save(buf, 'PNG')
    webp = efart._to_webp(buf.getvalue(), 96)
    assert efart._kind_of(webp) == 'webp', '压出来的不是 WebP'
    im = Image.open(io.BytesIO(webp))
    assert im.size == (96, 134), im.size                  # 152:212 → 96:134

    # ---- ⑤ 接口挂上了，前端也按前缀分流 ----
    src = open(os.path.join(REPO, 'backend', 'main.py'), encoding='utf-8').read()
    assert "path == '/api/ef/img'" in src, 'main.py 没挂 /api/ef/img'
    js = open(os.path.join(REPO, 'frontend', 'app.js'), encoding='utf-8').read()
    assert '/api/ef/img?k=' in js and '/^chr_\\d{2,4}_/' in js and '/^wpn_[a-z]+_\\d{2,4}$/' in js, \
        'app.js 的 opAvSrc 分流不对'
    assert 'class="six-wall cards"' in js, '六星墙没换成图卡'
    css = open(os.path.join(REPO, 'frontend', 'style.css'), encoding='utf-8').read()
    assert '.wall-card' in css and 'aspect-ratio' in css, 'style.css 缺图卡样式'


def check_ef_train(tmp):
    """B96 终末地干员练度：一次拉全账号 / 字段精简 / 缓存判定（2026-12-09）

    方舟练度是读账号快照，终末地没有 MAA 侧识别——只能用用户自己的森空岛
    token 打 ``/api/v1/game/endfield/card/detail``（813KB，一次就是整账号）。

    这里只钉**纯逻辑**（不联网）：缓存落点、精简后的字段映射（技能等级要跟
    ``userSkills`` 对齐、装备稀有度在 ``equip_rarity_5`` 的 key 尾巴上而不是
    value 的「金色品质」里）、排序、以及「没缓存要让前端知道 needSync」。
    """
    import json as _json
    from unittest import mock
    sys.path.insert(0, os.path.join(REPO, 'backend'))
    from core import eftrain, gasset, settings

    # ---- ① 缓存路径：跟账号文件名走，落在 config/eftrain（config 根只扫 *.json，
    #         子目录不会混进账号列表）----
    p = eftrain.cache_path('灰 终末地.json')
    assert os.path.dirname(p) == os.path.join(settings.CONFIG_DIR, 'eftrain'), p
    assert os.path.basename(p) == '灰 终末地.json', p
    assert p.startswith(str(tmp)), '练度缓存写到了真实用户目录：%s' % p

    # ---- ② 精简：结构照接口实测（只留用得上的字段）----
    def _sk(sid, name, typ, lv, mx):
        return {'id': sid, 'name': name, 'type': {'key': 'k', 'value': typ},
                'iconUrl': 'https://bbs.hycdn.cn/%s.png' % sid, 'desc': '',
                'descParams': {}}

    detail = {
        'base': {'name': '灰', 'roleId': '1582058667', 'serverName': 'China',
                 'level': 60, 'worldLevel': 7, 'charNum': 2, 'weaponNum': 65,
                 'docNum': 499, 'saveTime': 1796704618},
        'chars': [
            # 故意把终结技排在最前：输出必须按 普攻/战技/连携/终结 归位
            {'level': 90, 'evolvePhase': 4, 'potentialLevel': 5, 'ownTs': 1769091278,
             'charData': {'name': '骏卫', 'rarity': {'key': 'rarity_6', 'value': '6'},
                          'profession': {'key': 'profession_vanguard', 'value': '先锋'},
                          'property': {'key': 'char_property_physical', 'value': '物理'},
                          'weaponType': {'key': 'weapon_type_sword', 'value': '单手剑'},
                          'avatarSqUrl': 'https://bbs.hycdn.cn/sq.png',
                          'avatarRtUrl': 'https://bbs.hycdn.cn/rt.png',
                          'skills': [_sk('s4', '盾卫旗队，上前', '终结技', 0, 0),
                                     _sk('s3', '盈月邀击', '连携技', 0, 0),
                                     _sk('s1', '全面攻势', '普通攻击', 0, 0),
                                     _sk('s2', '粉碎阵线', '战技', 0, 0)]},
             'userSkills': {'s4': {'skillId': 's4', 'level': 7, 'maxLevel': 12},
                            's3': {'skillId': 's3', 'level': 8, 'maxLevel': 12},
                            's1': {'skillId': 's1', 'level': 12, 'maxLevel': 12},
                            's2': {'skillId': 's2', 'level': 11, 'maxLevel': 12}},
             'talent': {'latestBreakNode': 'charBreak70',
                        'attrNodes': ['chr_0029_pograni_1', 'chr_0029_pograni_3'],
                        'latestPassiveSkillNodes': ['chr_0029_pograni_passive_skill_0_2'],
                        'latestFactorySkillNodes': [],
                        'latestSpaceshipSkillNodes': ['spaceship_skill_chr_0029_pograni_2_2']},
             'weapon': {'level': 90, 'refineLevel': 4, 'breakthroughLevel': 4,
                        'weaponData': {'id': 'w1', 'name': '热熔切割器',
                                       'iconUrl': 'https://bbs.hycdn.cn/w.png',
                                       'rarity': {'key': 'rarity_6', 'value': '6'},
                                       'type': {'key': 't', 'value': '单手剑'}},
                        'skills': [{'name': '意志提升·大', 'level': 9, 'currentMaxLevel': 9}],
                        'gem': {'icon': '', 'gemData': {'name': '无瑕基质·流转'},
                                'terms': [{'id': 'a', 'cost': 6, 'name': '意志提升'}]}},
             'bodyEquip': {'enhance': {'1': 3, '2': 3, '3': 3},
                           'equipData': {'name': '拓荒减重护甲',
                                         'iconUrl': 'https://bbs.hycdn.cn/e.png',
                                         # 装备的 rarity value 是中文，数字在 key 尾巴上
                                         'rarity': {'key': 'equip_rarity_5', 'value': '金色品质'},
                                         'level': {'key': 'equip_level_70', 'value': '70'},
                                         'type': {'key': 'et', 'value': '护甲'},
                                         'suit': {'name': '拓荒'}}},
             'armEquip': {}, 'firstAccessory': {}, 'secondAccessory': {},
             'tacticalItem': {'tacticalItemData': {
                 'name': '优质芽针针剂',
                 'iconUrl': 'https://bbs.hycdn.cn/t.png',
                 'rarity': {'key': 'equip_rarity_4', 'value': '紫色品质'},
                 'activeEffect': '使用后，每秒回复<@ba.vup>{triggerheal:0}</>点生命值。',
                 'activeEffectParams': {'triggerheal': '391'}}}},
            # 等级低的要排后面（同为 90 时保持接口原顺序）
            {'level': 60, 'evolvePhase': 2, 'potentialLevel': 0,
             'charData': {'name': '管理员', 'rarity': {'key': 'rarity_5', 'value': '5'},
                          'profession': {'key': 'p', 'value': '术师'},
                          'property': {'key': 'pp', 'value': '寒冷'},
                          'weaponType': {'key': 'w', 'value': '手铳'},
                          'skills': []}},
        ],
    }
    acc = {'nickName': '灰', 'game': 'endfield', 'roleId': '1582058667',
           'serverId': '1', 'serverName': 'China'}
    row = eftrain._pick('灰 终末地.json', acc, detail)
    assert row['version'] == eftrain.CACHE_VERSION
    assert row['game'] == 'endfield' and row['base']['nickName'] == '灰'
    assert [c['name'] for c in row['chars']] == ['骏卫', '管理员'], '等级降序没生效'

    c = row['chars'][0]
    assert c['rarity'] == 6 and c['profession'] == '先锋' and c['property'] == '物理'
    assert c['level'] == 90 and c['evolve'] == 4 and c['potential'] == 5
    assert c['avatarRt'].endswith('/rt.png'), '立绘地址没带上（详情页靠它）'

    # 技能：顺序归位 + 等级从 userSkills 取 + 类型齐全
    assert [s['type'] for s in c['skills']] == ['普通攻击', '战技', '连携技', '终结技'], \
        [s['type'] for s in c['skills']]
    assert [(s['name'], s['level'], s['max']) for s in c['skills']] == \
        [('全面攻势', 12, 12), ('粉碎阵线', 11, 12), ('盈月邀击', 8, 12), ('盾卫旗队，上前', 7, 12)]

    # 天赋：只留有点的组（factory 是空数组，必须消失）
    labels = [g['label'] for g in c['talent']['groups']]
    assert labels == ['属性节点', '被动技能', '舰船技能'], labels
    assert c['talent']['break'] == 'charBreak70'

    # 武器 / 装备 / 战术物品
    assert c['weapon']['name'] == '热熔切割器' and c['weapon']['rarity'] == 6
    assert c['weapon']['refine'] == 4 and c['weapon']['skills'][0]['max'] == 9
    assert c['weapon']['gem']['name'] == '无瑕基质·流转'
    assert len(c['equips']) == 1, '空装备槽不该占位'          # arm/first/second 都是 {}
    e0 = c['equips'][0]
    assert e0['slot'] == '上身' and e0['name'] == '拓荒减重护甲'
    assert e0['rarity'] == 5, 'equip_rarity_5 没解析成 5 星'
    assert e0['level'] == '70' and e0['enhance'] == [3, 3, 3]
    assert c['tactical']['rarity'] == 4, '战术物品稀有度也走 key 尾巴'
    assert c['tactical']['active'] == '使用后，每秒回复391点生命值。', c['tactical']['active']

    # ---- ③ 视图：没缓存要 needSync，落盘后读回来，版本不对当没有 ----
    from core import atomicio
    os.makedirs(os.path.dirname(p), exist_ok=True)
    v0 = eftrain.view('灰 终末地.json')
    assert v0['needSync'] is True and v0['chars'] == [], v0
    atomicio.dump_json(p, row)
    v1 = eftrain.view('灰 终末地.json')
    assert v1.get('needSync') is None, '有缓存还让前端同步'
    assert len(v1['chars']) == 2 and v1['game'] == 'endfield'
    bad = dict(row, version=eftrain.CACHE_VERSION + 1)
    atomicio.dump_json(p, bad)
    assert eftrain.view('灰 终末地.json')['needSync'] is True, '旧版本缓存没被丢掉'

    # ---- ④ fetch 的守卫：非终末地账号 / 没 token 直接说清楚，不去打网络 ----
    with mock.patch.object(eftrain.accounts, 'get_account',
                           lambda f: {'account': {'game': 'arknights', 'uid': '1'}}), \
            mock.patch.object(eftrain.accounts, 'token_for', lambda f: 'x'):
        try:
            eftrain.fetch('a.json')
        except ValueError as e:
            assert '终末地' in str(e), e
        else:
            raise AssertionError('方舟账号居然去拉终末地练度')
    with mock.patch.object(eftrain.accounts, 'get_account',
                           lambda f: {'account': {'game': 'endfield', 'roleId': '99'}}), \
            mock.patch.object(eftrain.accounts, 'token_for', lambda f: ''):
        try:
            eftrain.fetch('b.json')
        except ValueError as e:
            assert 'token' in str(e), e
        else:
            raise AssertionError('没 token 也放行了')

    # ---- ⑤ 图标代理：boxed=False 保比例（竖立绘不能被塞进方框）----
    from PIL import Image
    buf = io.BytesIO()
    Image.new('RGBA', (396, 554), (0, 128, 255, 255)).save(buf, 'PNG')
    tall = gasset._to_webp(buf.getvalue(), 256, False)
    assert Image.open(io.BytesIO(tall)).size == (256, 358), '竖图没按宽度等比缩'
    boxed = gasset._to_webp(buf.getvalue(), 256, True)
    assert Image.open(io.BytesIO(boxed)).size == (256, 256), '方图标应当塞进正方形'
    assert 256 in gasset.SIZES and 512 in gasset.SIZES, '练度要用的尺寸档没放开'
    assert gasset._key('u', 96, True) != gasset._key('u', 96, False), \
        'boxed 没进缓存键：两种压法会互相顶掉'

    # ---- ⑥ 接线：接口挂在 api 表上、前端有独立模块 ----
    api_src = open(os.path.join(REPO, 'backend', 'core', 'api.py'), encoding='utf-8').read()
    assert "'/api/eftrain': api_eftrain" in api_src and \
        "'/api/eftrain/refresh': api_eftrain_refresh" in api_src, 'api.py 没挂终末地练度'
    html = open(os.path.join(REPO, 'frontend', 'index.html'), encoding='utf-8').read()
    assert 'data-mod="eftrain"' in html and 'id="mod-eftrain"' in html, 'index.html 缺 tab/section'
    js = open(os.path.join(REPO, 'frontend', 'app.js'), encoding='utf-8').read()
    assert 'function renderEftrain' in js and 'eft-card' in js and 'efRefresh' in js
    assert "'eftrain'" in js and 'MODS_LINKABLE' in js, '模块没进 ?mod= 直链表'
    assert '&box=0' in js, '前端没告诉代理立绘要保比例'
    css = open(os.path.join(REPO, 'frontend', 'style.css'), encoding='utf-8').read()
    assert '.eft-card' in css and '.eft-detail' in css and '.eft-grid[hidden]' in css


def check_chain_zone_and_res(tmp):
    """B97 解锁链只补基础区 / MAA 资源缺关卡要说清楚（2026-12-09）

    用户报：「让它打 ex 关卡，他死都要加上 TR-1，然后打完 TR-1 就直接切号」。
    分两条钉住：

      · ``skills._pad_chain`` 只对**基础区**（珍珠链）补 DS-TR-1。EX / S 关在
        活动主页另一个分区，TR-1 通没通跟它们无关；点名全是 EX/S 时一关都不
        补（2026-12-09 之前无条件补，白烧理智还多切一次分区），判断和分段导航
        共用 ``maaplan.zone_of``，不许自己再抄一套口径；
      · ``maaplan._unknown_stages`` 要能认出「MaaCore 的 resource 里没有这关」
        （``Arknights-Tile-Pos/overview.json``）。2026-12-09 的 DS-EX-1~8 全被
        拒收就是 MAA 资源停在 12-02、EX 关 16:00 才开，当时只报一句
        EngineError，整号判失败——看着就是「打完 TR-1 就切号」；
      · ``skills._warn_maa_res`` 在**挂作业集之前**就把这件事讲出来：等
        append 报错已经晚了，前面几段（TR-1）的理智白烧。读不到资源文件
        时不提醒（判断不了就别吓人），也不改排程。
    """
    _reset_config(tmp)
    sys.path.insert(0, os.path.join(REPO, 'backend'))
    from core import maaplan, skills

    # ---- ① 补链只看分区 ----
    assert maaplan.zone_of('DS-EX-1') == 'ex', maaplan.zone_of('DS-EX-1')
    assert maaplan.zone_of('DS-S-1') == 's', maaplan.zone_of('DS-S-1')
    assert maaplan.zone_of('DS-1') == 'base', maaplan.zone_of('DS-1')
    assert skills._pad_chain(['DS-EX-1', 'DS-EX-2'], 'copy',
                             lambda *_: None) == ('DS', [])
    assert skills._pad_chain(['DS-S-1'], 'copy', lambda *_: None) == ('DS', [])
    st = ['DS-1']
    assert skills._pad_chain(st, 'copy', lambda *_: None) == ('DS', ['DS-TR-1'])
    assert st == ['DS-TR-1', 'DS-1'], st
    assert skills._pad_chain(['DS-TR-1', 'DS-EX-1'], 'copy',
                             lambda *_: None)[1] == []
    assert skills._pad_chain(['OS-S-1'], 'copy', lambda *_: None) == ('', [])

    # ---- ② MAA 资源认哪些关（读不到不拦 / 旧版要认出来） ----
    d = os.path.join(tmp, 'maa')
    ov = os.path.join(d, 'resource', 'Arknights-Tile-Pos', 'overview.json')
    os.makedirs(os.path.dirname(ov), exist_ok=True)

    def _dump(ids):
        with io.open(ov, 'w', encoding='utf-8', newline='') as f:
            json.dump({('%s-x' % i): {'stageId': i, 'code': i.upper()}
                       for i in ids}, f, ensure_ascii=False)
        maaplan._RES_IDS.clear()

    assert maaplan._unknown_stages([{'stage_name': 'DS-1'}],
                                   os.path.join(tmp, 'none')) == []
    _dump({'act56side_01', 'act56side_tr01'})
    assert maaplan._unknown_stages(
        [{'stage_name': 'DS-EX-1'}, {'stage_name': 'DS-1'}], d) == ['DS-EX-1']
    _dump({'act56side_01', 'act56side_tr01', 'act56side_ex01'})
    assert maaplan._unknown_stages([{'stage_name': 'DS-EX-1'}], d) == []

    # ---- ③ 资源缺关卡时 _run_tail 要说明白，别只丢 EngineError ----
    _dump({'act56side_01', 'act56side_tr01'})

    class E:
        chains = []

        def append(self, _t, _p):
            raise RuntimeError('MaaCore 不接受这个任务：Copilot {...}')

    spec = {'maaDir': d, 'accountFile': 'a.json',
            'copilotList': [{'filename': 'a.json', 'stage_name': 'DS-EX-1'}]}
    logs = []
    ok = maaplan._run_tail(E(), [('Copilot', {'copilot_list': []})], spec, {},
                           logs.append, None, d, time.time() + 600,
                           can_reuse_nav=True)
    assert ok is False, '资源缺关卡被当成跑完了'
    assert any('MAA 资源里没有 DS-EX-1' in x for x in logs), logs

    # ---- ④ 挂之前就要提醒（别等 TR-1 那 9 理智烧完才说） ----
    logs = []
    assert skills._warn_maa_res([{'stage_name': 'DS-1'}], d,
                                logs.append) == []
    assert logs == [], logs
    _dump({'act56side_01', 'act56side_tr01'})
    logs = []
    assert skills._warn_maa_res(
        [{'stage_name': 'DS-EX-1'}, {'stage_name': 'DS-1'}], d,
        logs.append) == ['DS-EX-1']
    assert len(logs) == 1 and '更新到最新' in logs[0] \
        and 'DS-EX-1' in logs[0], logs
    logs = []
    assert skills._warn_maa_res([{'stage_name': 'DS-EX-1'}],
                                 os.path.join(tmp, 'none'),
                                 logs.append) == []
    assert logs == [], logs


def check_trust_fill_default(tmp):
    """B98 补充低信赖干员默认勾选（2026-12-10）

    用户口径：「MAA 的自动战斗单作业和作业集合都有『补充低信赖干员』，我们
    现在默认不选，但有用户反馈要靠它刷信赖」→ **默认勾上**，只有用户明确说
    不要才关。钉四件事：

      · ``maaplan._copilot_params`` 默认 ``add_trust=True``，显式 false 才关；
      · 单作业模式 ``_single_params`` 与作业集共用同一份工厂，别各写一份
        （2026-12-09 就有一份硬编码的 ``add_trust: False`` 藏在「补 Copilot」
        分支里，改默认值时差点漏掉）；
      · 助手的 ``skill_fight`` 是扁平传参，``skills._copilot_opts`` 要把顶层的
        ``addTrust`` 并进 copilot 子字典，否则「说了不要」传了也不生效；
      · 工具 schema 里得有这个开关，模型才传得出来。
    """
    _reset_config(tmp)
    sys.path.insert(0, os.path.join(REPO, 'backend'))
    from core import agent, maaplan, skills

    row = {'filename': 'a.json', 'stage_name': '1-7', 'is_raid': False}

    # ---- ① 默认开 / 显式关 ----
    assert maaplan._copilot_params([row], {})['add_trust'] is True
    assert maaplan._copilot_params([row], {'copilot': {}})['add_trust'] is True
    assert maaplan._copilot_params(
        [row], {'copilot': {'addTrust': False}})['add_trust'] is False
    # 老 spec 只带 formation（run_plan 那条路）也要默认开
    assert maaplan._copilot_params(
        [row], {'copilot': {'formation': False}})['add_trust'] is True

    # ---- ② 单作业模式同一份工厂 ----
    single = maaplan._single_params(row, {})
    assert single['add_trust'] is True, single
    assert 'copilot_list' not in single, '单作业模式不该带 copilot_list'
    assert maaplan._single_params(
        row, {'copilot': {'addTrust': False}})['add_trust'] is False

    # ---- ③ 助手扁平传参要能进去 ----
    assert skills._copilot_opts({'stages': ['1-7']}) == {}
    assert skills._copilot_opts({'addTrust': False})['addTrust'] is False
    assert skills._copilot_opts(
        {'copilot': {'addTrust': False}})['addTrust'] is False
    # 子字典里的显式值优先，别被顶层盖掉
    assert skills._copilot_opts(
        {'addTrust': True, 'copilot': {'addTrust': False}})['addTrust'] is False

    # ---- ④ 工具 schema 有开关 ----
    props = {}
    for t in agent.TOOLS:
        f = t.get('function') or {}
        if f.get('name') == 'skill_fight':
            props = (f.get('parameters') or {}).get('properties') or {}
    assert 'addTrust' in props, sorted(props)

    # ---- ⑤ 源码里不许再有写死的 add_trust: False ----
    src = io.open(os.path.join(REPO, 'backend', 'core', 'maaplan.py'),
                  encoding='utf-8').read()
    assert "'add_trust': False" not in src


def check_task_steps(tmp):
    """B99 任务链路图（右栏「任务进度」，2026-12-12）

    用户口径：「agent 看不见任务进度，右上角日志上方腾一块专门显示，唤醒 /
    导航 / 挂关卡都用链路图显示，通过的绿色、出错的红色」。

    链路图不能让前端去猜日志文本（改一句措辞就全断），所以后端主动打点。这里
    钉五件事：

      · ``tasks.step`` 幂等：同一 key 只改状态不重复插节点，``tid`` 为空/过期
        时静默返回（同步调用和冒烟里直接跑 skill 都不判空）；
      · 节点能进 ``_public``（``/api/task`` 直接吐它），必须可 JSON 序列化；
      · ``finish(error=...)`` 把最后一个还在跑的节点染红——skill 里没来得及收尾
        的失败也要看得见败在哪一步；
      · 同一关的普通 / 突袭是**两个**节点，且「普通→突袭」换档时上一趟要收绿
        （只比关卡代号会把上一趟永远挂在「进行中」）；
      · 收尾补齐最后一关的状态（MaaCore 打完最后一关不会再发「换作业」，不补
        就会留一个永远转圈的节点）。
    """
    _reset_config(tmp)
    sys.path.insert(0, os.path.join(REPO, 'backend'))
    from core import maaplan, tasks

    # ---- ① 幂等 + 全量可序列化 ----
    tid = tasks.create('skill:fight')
    try:
        assert (tasks.get(tid) or {}).get('steps') == []
        tasks.step(tid, 'plan', '排计划', 'run')
        tasks.step(tid, 'plan', None, 'ok', '8 关 / 16 趟')
        nodes = tasks.get(tid)['steps']
        assert len(nodes) == 1, nodes
        assert nodes[0]['status'] == 'ok' and nodes[0]['detail'] == '8 关 / 16 趟'
        # 空 tid / 已过期的 tid 一律静默
        assert tasks.step(None, 'x', 'y') is None
        assert tasks.step('nope', 'x', 'y') is None
        json.dumps(tasks.get(tid), ensure_ascii=False)
    finally:
        tasks.finish(tid, result={'ok': True})

    # ---- ② 失败收尾：还在跑的节点染红并带原因 ----
    tid = tasks.create('skill:fight')
    tasks.step(tid, 'plan', '排计划', 'ok')
    tasks.step(tid, 'nav:DS-EX-1', '导航 · DS-EX-1', 'run')
    tasks.finish(tid, error='RuntimeError: 导航没到位')
    by_key = {s['key']: s for s in tasks.get(tid)['steps']}
    assert by_key['plan']['status'] == 'ok', by_key
    assert by_key['nav:DS-EX-1']['status'] == 'fail', by_key
    assert '导航没到位' in by_key['nav:DS-EX-1']['detail'], by_key

    # ---- ③ 作业集 → 按顺序铺开的节点（普通 / 突袭分开）----
    rows = [{'stage_name': 'DS-EX-1', 'filename': 'DS-EX-1_1.json',
             'is_raid': False},
            {'stage_name': 'DS-EX-1', 'filename': 'DS-EX-1_9.json',
             'is_raid': True},
            {'stage_name': 'DS-1', 'filename': 'DS-1_2.json', 'is_raid': False}]
    plan = maaplan._planned_steps(rows)
    keys = [k for k, _ in plan]
    assert keys == ['st:DS-EX-1:normal', 'st:DS-EX-1:raid', 'st:DS-1:normal'], keys
    labels = dict(plan)
    assert '普通' in labels['st:DS-EX-1:normal'], labels
    assert '突袭' in labels['st:DS-EX-1:raid'], labels
    # 只有一档的关不加「· 普通」这种噪音
    assert labels['st:DS-1:normal'] == 'DS-1', labels

    # ---- ④ 事件驱动染色：普通跑完 → 突袭开跑，上一趟必须收绿 ----
    tid = tasks.create('skill:fight')
    state = {'stage': '', 'trail': [], 'results': [], 'nodes': {},
             'by_file': {os.path.basename(r['filename']): r['stage_name']
                         for r in rows},
             'cid_of': {}, 'cur_cid': 0,
             'raid_of': {os.path.basename(r['filename']): bool(r['is_raid'])
                         for r in rows},
             'step': tasks.step_factory(tid), 'cur_key': '', 'node_status': {}}
    for k, lb in plan:
        maaplan._node(state, k, lb, 'pending')

    def ev(filename, stage_name):
        maaplan._on_core_event(
            {'kind': 'extra', 'what': 'CopilotListLoadTaskFileSuccess',
             'data': {'file_name': filename, 'stage_name': stage_name}},
            lambda *_: None, tid, state)

    def status_of():
        return {s['key']: s['status'] for s in tasks.get(tid)['steps']}

    ev('DS-EX-1_1.json', 'DS-EX-1')
    st0 = status_of()
    assert st0['st:DS-EX-1:normal'] == 'run', st0
    assert st0['st:DS-EX-1:raid'] == 'pending', st0
    ev('DS-EX-1_9.json', 'DS-EX-1')          # 同一关换档
    st1 = status_of()
    assert st1['st:DS-EX-1:normal'] == 'ok', st1
    assert st1['st:DS-EX-1:raid'] == 'run', st1

    # 翻车：这一趟染红
    maaplan._mark_fail({'chain': 'Copilot', 'why': 'EndOfAction'},
                       lambda *_: None, state)
    assert status_of()['st:DS-EX-1:raid'] == 'fail', status_of()

    # ---- ⑤ 收尾：最后一关没有「换作业」可等，得自己补 ----
    state.update({'stage': 'DS-EX-1', 'cur_key': 'st:DS-EX-1:raid'})
    maaplan._settle_steps(state, [], False, False)
    assert status_of()['st:DS-EX-1:raid'] == 'ok', status_of()

    state.update({'stage': 'DS-1', 'cur_key': 'st:DS-1:normal'})
    maaplan._settle_steps(state, [{'stage': 'DS-1', 'why': '漏怪'}], False, False)
    node = {s['key']: s for s in tasks.get(tid)['steps']}['st:DS-1:normal']
    assert node['status'] == 'fail' and '漏怪' in node['detail'], node

    state.update({'stage': 'DS-1', 'cur_key': 'st:DS-1:normal'})
    maaplan._settle_steps(state, [], False, True)      # 用户按了停止
    assert status_of()['st:DS-1:normal'] == 'skip', status_of()
    tasks.finish(tid, result={'ok': True})

    # ---- ⑥ 前端接得上：面板 / 画法 / 轮询透传都要在 ----
    html = io.open(os.path.join(REPO, 'frontend', 'index.html'),
                   encoding='utf-8').read()
    assert 'id="chat-steps"' in html, '右栏没给链路图留位置'
    assert html.index('id="chat-steps"') < html.index('id="chat-side-log"'), \
        '链路图必须在日志上方'
    js = io.open(os.path.join(REPO, 'frontend', 'app.js'),
                 encoding='utf-8').read()
    for need in ('function paintSteps', 'function sideAddSteps',
                 'sideAddSteps(tid, steps)', 'paintSteps()'):
        assert need in js, need
    css = io.open(os.path.join(REPO, 'frontend', 'style.css'),
                  encoding='utf-8').read()
    for need in ('.chat-steps', '.step[data-st="ok"]', '.step[data-st="fail"]',
                 '.step[data-st="run"]'):
        assert need in css, need


def check_plan_env_gate(tmp):
    """B89 多账号排程 / 一键长草也要过环境闸（模拟器没开就替用户开）

    2026-11-29 用户报「之前他都会帮我开模拟器，现在不会了」。原因不是闸坏了：
    ``skills.run_skill`` 起任务前有 :mod:`envcheck` 这层闸，而「一键长草」和
    多账号排程走的是另一条链（``run_plan`` → ``_run_group`` → ``run_core``），
    原样直连 adb，模拟器没开就只报一句「连不上模拟器 emulator-5556」。

    这里钉三件事：闸拦下时**一次 run_core 都不许调**（否则还是等两小时超时）、
    同一台设备只查一次（别给每个号重复问 adb）、闸自己崩了不许把任务堵死。
    """
    sys.path.insert(0, os.path.join(REPO, 'backend'))
    from unittest import mock
    from core import envcheck, maaplan

    rows = [{'name': 'A号', 'file': 'a.json', 'accountName': 'aaa',
             'profile': 'moren'},
            {'name': 'B号', 'file': 'b.json', 'accountName': 'bbb',
             'profile': 'moren'}]
    group = {'dir': 'D:/maa', 'address': 'emulator-5556', 'rows': rows}
    calls = {'core': 0, 'ensure': 0}
    logs = []

    def fake_core(spec, tid=None, timeout=None):
        calls['core'] += 1
        return {'ok': True, 'tasks': []}

    with mock.patch.object(maaplan, 'run_core', fake_core), \
            mock.patch.object(maaplan, 'prepare_copilot', lambda *a, **k: []), \
            mock.patch.object(maaplan.maa, 'running_in', lambda d: False):

        # 1) 模拟器没开、也启动不了：拦住，别去连 adb
        def bad_ensure(log=None, **k):
            calls['ensure'] += 1
            return False, '指定的模拟器「emulator-5556」没在线'
        with mock.patch.object(envcheck, 'ensure', bad_ensure):
            out = maaplan._run_group(group, {'maaDir': 'D:/maa'}, None,
                                     logs.append)
        assert calls['core'] == 0, '闸没拦住，还是去连 adb 了'
        assert calls['ensure'] == 1, '同一台设备查了 %d 次' % calls['ensure']
        assert len(out) == 2 and all(not o['ok'] for o in out), out
        assert all('环境没准备好' in o['error'] for o in out), out
        assert any('没准备好' in l for l in logs), logs

        # 2) 替用户启动起来了：照常跑，第二个号不再重复查 adb
        calls.update(core=0, ensure=0)
        logs.clear()

        def good_ensure(log=None, **k):
            calls['ensure'] += 1
            return True, 'adb 正常'
        with mock.patch.object(envcheck, 'ensure', good_ensure):
            out = maaplan._run_group(group, {'maaDir': 'D:/maa'}, None,
                                     logs.append)
        assert calls['core'] == 2 and calls['ensure'] == 1, calls
        assert all(o['ok'] for o in out), out

        # 3) 闸自己崩了：放行，交给 run_core 报真因
        calls.update(core=0, ensure=0)
        logs.clear()

        def boom(*a, **k):
            raise RuntimeError('配置读崩了')
        with mock.patch.object(envcheck, 'ensure', boom):
            maaplan._run_group(group, {'maaDir': 'D:/maa'}, None, logs.append)
        assert calls['core'] == 2, '闸崩了却把任务堵死了'
        assert any('环境检查没做成' in l for l in logs), logs

    # 4) 闸要按「这台设备」查：地址原样传下去，别退成档案里的那台
    src = open(os.path.join(REPO, 'backend', 'core', 'maaplan.py'),
               encoding='utf-8').read()
    assert 'address=(g.get(\'address\') or None)' in src, '环境闸没按组地址查'


def check_one_confirm(tmp):
    """B90：高危操作（黄票商店）点一次确认就够，重试 / 换账号不再弹卡

    2026-12-02 用户报：「黄票商店的确定要反复点，后面一次没有确定按钮，根本
    没法挂」。根因不在游戏里，在我们这张确认卡：跑失败之后模型自动重试、或者
    一个号一张卡地重来，每轮都摆一张新的；卡上明明写着「确认后立刻开跑，不会
    再问第二次」，实现里却没有这回事。

    现在 ``_guard(force=True)`` 带一个「这件事」的指纹（``risky:<工具名>``，
    不含账号 / 模拟器），用户点过一次之后 ``_CONFIRM_TTL`` 内直接放行。
    """
    _reset_config(tmp)

    from core import agent, settings

    class Sess:
        def __init__(self):
            self.pending = None
            self.approved = {}

    s = Sess()
    # ① 第一次必须问，并且把指纹记在 pending 上（_run_pending 据此记账）
    r = agent._guard(s, 'skill_tool', {'name': '黄票商店'}, '摘要',
                     force=True, key='risky:黄票商店')
    assert r and r.get('need_confirm'), r
    assert (s.pending or {}).get('guard_key') == 'risky:黄票商店', s.pending

    # ② 用户点了「确认执行」→ _run_pending 记账 → 重试不再弹卡
    s.approved['risky:黄票商店'] = time.time()
    assert agent._guard(s, 'skill_tool', {'name': '黄票商店'}, '摘要',
                        force=True,
                        key='risky:黄票商店') is None, '同一次高危操作重试不该再弹卡'

    # ③ 换账号 / 换模拟器 / 换个入口（run_steps）还是同一件事：两处都用
    #    ``risky:<工具名>`` 当指纹，所以第一个号确认过，第二个号直接放行
    assert agent._guard(s, 'run_steps',
                        {'accounts': ['b.json'],
                         'steps': [{'skill': 'tool', 'name': '黄票商店'}]},
                        '摘要', force=True,
                        key='risky:黄票商店') is None, '第二个号不该再问一次'

    # ④ 换一个高危动作仍然要问；过了保鲜期也要重新问
    assert agent._guard(s, 'skill_tool', {'name': '活动商店'}, '摘要',
                        force=True, key='risky:活动商店')
    s.approved['risky:黄票商店'] = time.time() - agent._CONFIRM_TTL - 1
    assert agent._guard(s, 'skill_tool', {'name': '黄票商店'}, '摘要',
                        force=True, key='risky:黄票商店'), '过了保鲜期要重新确认'

    # ⑤ autoApply 开着也拦（force 不看这个开关——这是「花 258 黄票」）
    settings.save({'agent': {'autoApply': True}})
    s2 = Sess()
    assert agent._guard(s2, 'skill_tool', {'name': '黄票商店'}, '摘要',
                        force=True, key='risky:黄票商店'), '自动执行开着也要先确认'

    # ⑥ 两个高危入口都传了指纹，_run_pending 也确实记账（源码钉住，别被改回去）
    src = open(os.path.join(REPO, 'backend', 'core', 'agent.py'),
               encoding='utf-8').read()
    assert "key='risky:%s'" in src, '两个高危入口没传确认指纹'
    assert src.count("key='risky:%s'") >= 2, 'skill_tool / run_steps 都要传'
    assert 's.approved = appr' in src, '_run_pending 没记账，指纹永远不生效'


def check_emulator_group(tmp):
    """B77 多开分组只认设备，不认 MAA 目录

    2026-11-26 现场：账号分别绑在 ``MAA-v6.20.1-win-x64`` 和它的 ``…-1``
    副本上，分组 key 里带着目录，于是 emulator-5554 / 5556 各被拆成两组，
    同一台模拟器上两个独立进程同时点账号列表 → MAA「点登录 没成功」→
    ``Login failed, entering game-restart loop`` → 反复关掉并重启游戏。

    这里不连模拟器：``_maa_dir_of`` / ``_conn_of`` 换成假的，只验 key 的
    组成和地址归一。
    """
    from core import skills

    # 同一台设备的两种写法（雷电：adb 口 = 控制台口 + 1）
    assert skills._norm_addr('127.0.0.1:5557') == 'emulator-5556'
    assert skills._norm_addr('127.0.0.1:5555') == 'emulator-5554'
    assert skills._norm_addr('EMULATOR-5554 ') == 'emulator-5554'
    assert skills._norm_addr('') == '' and skills._norm_addr(None) == ''

    old = (skills._maa_dir_of, skills._conn_of)
    try:
        # 两个号绑不同的 MAA 目录、连同一台模拟器 → 必须同一组
        skills._maa_dir_of = lambda f: 'D:/MAA-A' if f == 'a.json' else 'D:/MAA-B'
        skills._conn_of = lambda f, d: {'address': 'emulator-5554'}
        ka, da, _ = skills._emulator_key('a.json')
        kb, db, _ = skills._emulator_key('b.json')
        assert ka == kb == 'emulator-5554', (ka, kb)
        # 目录还是要按号返回（组只保证串行，不能拿组的目录去跑别人的号）
        assert da != db, 'MAA 目录没按号取'
        # 换个写法还是同一台
        skills._conn_of = lambda f, d: {'address': '127.0.0.1:5555'}
        assert skills._emulator_key('b.json')[0] == ka, '换写法就分成了两台'
        # 不同设备仍然要分开
        skills._conn_of = lambda f, d: {'address': 'emulator-5556'}
        assert skills._emulator_key('b.json')[0] != ka, '两台设备被并成了一组'
    finally:
        skills._maa_dir_of, skills._conn_of = old

    # 一键挂机那条路（maaplan.plan_groups）同一条规矩
    from core import maaplan
    rows = [{'maaDir': 'D:/MAA-A', 'address': 'emulator-5554', 'name': 'A'},
            {'maaDir': 'D:/MAA-B', 'address': '127.0.0.1:5555', 'name': 'B'}]
    groups = maaplan.plan_groups(rows, {})
    assert len(groups) == 1, '同地址不同 MAA 目录被拆成了 %d 组' % len(groups)
    assert [r['name'] for r in groups[0][1]['rows']] == ['A', 'B']
    rows[1]['address'] = 'emulator-5556'
    assert len(maaplan.plan_groups(rows, {})) == 2, '两台设备被并成了一组'


def check_theme_pet(tmp):
    """B76 桌宠点一下播随机动作（点击与定时共用一份 / 播不起来也回待机）

    素材（pet/idle.webm 加 pet.actions 里的动作）由主题包自己提供，前端只
    负责随机挑一个、播完回待机。这里一个视频都不加载，验的是接线：

    - 定时触发和点击触发共用 playPetAction，不许各写一份——「播完回待机」
      和「播不起来也回待机」这两条分支写两遍，早晚会有一边漏掉；
    - play() reject 时必须回待机，否则停在动作最后一帧不动；
    - 容器 #theme-pet 保持 pointer-events:none，只让视频本体接点击，不然
      右下角那块会把右栏按钮挡住。
    """
    js = open(os.path.join(REPO, 'frontend', 'app.js'), encoding='utf-8').read()
    css = open(os.path.join(REPO, 'frontend', 'themes.css'),
               encoding='utf-8').read()

    assert 'function playPetAction(acts, base, idle) {' in js, '没有抽 playPetAction'
    assert js.count('playPetAction(') >= 3, '定时器 / 点击没有共用 playPetAction'
    body = js.split('function playPetAction(acts, base, idle) {', 1)[1].split(
        'function syncThemePet', 1)[0]
    assert 'v.onended = back' in body, '动作播完没回待机'
    assert 'v.play().catch(back)' in body, '动作播不起来时没回待机'
    assert 'Math.floor(Math.random()' in body, '没随机挑动作'

    assert 'el.onclick = acts.length' in js, '桌宠没接点击'
    assert 'el.onclick = null' in js, '关桌宠 / 换主题后没摘掉点击'
    tail = js.split('_petTimer = setInterval', 1)[1][:240]
    assert 'document.hidden' in tail, '后台标签页还在播动作'

    # 容器不许放开（右栏照常可点），只放视频本体
    container = css.split('#theme-pet {', 1)[1].split('}', 1)[0]
    assert 'pointer-events: none' in container, '桌宠容器放开了点击，会拦住右栏'
    assert '#theme-pet.on video { pointer-events: auto' in css, '桌宠视频没接点击'


def check_maatools_shop(tmp):
    """B78 绿票 / 黄票商店（牛杂常驻商店，从主界面直接跑）

    用户口径（2026-11-26）：

      - **绿票**：一层全买、二层买寻访凭证和招聘许可——正好是 MAA 内置流程，
        所以我们**不传 params**，照 ``GreenTicket@Store@Begin`` 跑；
      - **黄票**：花 258 黄票买 38 抽，**高危**，没确认之前连模拟器都不许连；
      - 两项都**不用我们导航**：任务自己从主界面走到「终端 → 仓库 → 凭证
        交易所」，这边只保证「人在主界面」（``stagenav.reach_home``）。

    全程打桩：不连模拟器、不花任何凭证。
    """
    _reset_config(tmp)

    from core import agent, maaplan, maatools, settings, skills

    # ① 名字 → 键 / 任务名（写错了 MAA 当成不存在，跑完什么也没买还不报错）
    assert maatools.resolve('绿票商店')[0] == 'green_shop'
    assert maatools.resolve('绿票')[0] == 'green_shop'
    assert maatools.resolve('资质凭证区')[0] == 'green_shop'
    assert maatools.resolve('黄票商店')[0] == 'yellow_shop'
    assert maatools.resolve('高级凭证')[0] == 'yellow_shop'
    # 「商店」这种泛称还是活动商店，别被新加的两项抢走
    assert maatools.resolve('商店')[0] == 'event_shop'
    assert maatools.build_params('green_shop') == {
        'task_names': ['GreenTicket@Store@Begin']}
    assert maatools.build_params('yellow_shop') == {
        'task_names': ['YellowTicket@Store@Begin']}
    # 不传 params：绿票「一层全买 / 二层只买单抽+招募许可」是任务自带的
    assert 'params' not in maatools.build_params('green_shop')

    # ② 两项都不用导航，但要求在主界面
    for k in ('green_shop', 'yellow_shop'):
        assert not maatools.TOOLS[k].get('nav'), k
        assert maatools.TOOLS[k].get('home') is True, k
    assert maatools.TOOLS['yellow_shop']['confirm'] is True
    assert '258' in maatools.TOOLS['yellow_shop']['risk']

    # ③ 黄票没确认：直接返回 need_confirm，**连 Touch 都不许构造**
    def boom(*a, **k):
        raise AssertionError('没确认就去连模拟器了')

    orig = (skills._account_file, skills._default_maa_dir,
            skills.stagenav.Touch, skills.stagenav.reach_home,
            maaplan._connection, maaplan.run_custom)
    logs = []
    try:
        skills.stagenav.Touch = boom
        r = skills.skill_tool({'name': 'yellow_shop'}, logs.append)
        assert r.get('need_confirm') and not r.get('ok'), r
        assert '258' in (r.get('risk') or ''), r
        assert any('高危' in m for m in logs), logs

        # ④ 确认之后才走到 run_custom（仍旧不连模拟器）
        seen = {}

        class Touch:
            def __init__(self, *a, **k):
                pass

            def ready(self):
                return True, 'adb ok'

            def game_alive(self):
                return True

        def fake_home(t, log):
            seen['home'] = True
            return True, '已在主界面'

        def fake_custom(spec, tid=None, timeout=None):
            seen['spec'] = spec
            seen['timeout'] = timeout
            return {'ok': True, 'stuck': '', 'timed_out': False,
                    'tutorial': '', 'error': ''}

        skills._account_file = lambda n: 'x.json'
        skills._default_maa_dir = lambda: 'D:/fake-maa'
        skills.stagenav.Touch = lambda *a, **k: Touch()
        skills.stagenav.reach_home = fake_home
        maaplan._connection = lambda d, profile=None: {
            'adb_path': 'adb', 'address': '127.0.0.1:5555',
            'config': 'General', 'touch': 'MiniTouch', 'maa_dir': d}
        maaplan.run_custom = fake_custom

        r2 = skills.skill_tool({'name': 'yellow_shop', 'account': 'x',
                                'confirm': True}, logs.append)
        assert r2.get('ok'), r2
        assert seen.get('home'), '黄票商店没有先回到主界面'
        assert seen['spec']['task'] == {
            'task_names': ['YellowTicket@Store@Begin']}, seen['spec']

        # 绿票同一条路：回主界面 → 交给 MAA，不导航、不传 params
        seen.pop('home', None)
        r3 = skills.skill_tool({'name': '绿票商店', 'account': 'x'}, logs.append)
        assert r3.get('ok') and seen.get('home'), (r3, seen)
        assert seen['spec']['task'] == {
            'task_names': ['GreenTicket@Store@Begin']}, seen['spec']
        assert 'params' not in seen['spec']['task'], seen['spec']
    finally:
        (skills._account_file, skills._default_maa_dir,
         skills.stagenav.Touch, skills.stagenav.reach_home,
         maaplan._connection, maaplan.run_custom) = orig

    # ⑤ 唤醒口径：tool 默认不自己唤醒；多账号补一步，单号 / 明说不用切号不补
    assert skills._wakes_itself([('tool', {})]) is False
    assert skills._wakes_itself([('tool', {'wakeup': True})]) is True
    one = [('tool', {'name': 'green_shop'})]
    assert skills._with_auto_wake(one, False)[0] == one
    many, added = skills._with_auto_wake(one, True)
    # 多账号补的这一步要带 switch=True：2026-11-26 起单账号可以「已在主界面
    # 就不重启客户端」，切号必须把这条捷径关掉，否则第二个号跑在前一个号上
    assert added and many[0] == ('wakeup', {'switch': True}) \
        and many[1] == one[0], many
    assert skills._with_auto_wake(one, True, False)[0] == one

    # ⑥ 助手层：autoApply 开着，黄票照样先弹确认卡；批量步骤也能被认出来
    settings.save({'agent': {'autoApply': True}})
    try:
        out = agent._tool_skill_tool({'name': 'yellow_shop', 'account': 'x.json'})
        assert out.get('need_confirm') and not out.get('taskId'), out
        assert '258' in (out.get('summary') or ''), out
        hit, nm, risk = agent._tool_step_need_confirm(
            {'skill': 'tool', 'name': 'yellow_shop'})
        assert hit and nm == '黄票商店' and risk, (hit, nm, risk)
        assert not agent._tool_step_need_confirm(
            {'skill': 'tool', 'name': 'green_shop'})[0]
        assert not agent._tool_step_need_confirm(
            {'skill': 'sweep', 'stage': 'OS'})[0]
    finally:
        settings.save({'agent': {'autoApply': False}})


def check_home_before_task(tmp):
    """B79 单账号先看界面再干活（在主界面就不重启客户端 / 多账号必须真切号）

    用户口径（2026-11-26）：「每个单账号任务的运行前检查当前明日方舟界面的
    位置，必须回到明日方舟主页，再开始导航干他需要干的事情」——目的是
    **减小重复自动唤醒的时间**（MAA 的 StartUp 每次都要重启一遍客户端，
    冷启动 40~80 秒）。多账号不用这一步：自动唤醒切完号本来就在主页。

    四件事：哪些 skill 要做检查、``ensure_home`` 的四种走法、``skill_wakeup``
    的快速返回，以及多账号必须把这条捷径关掉（否则第二个号跑在前一个号上）。

    全程打桩：不连模拟器、不跑 MaaCore。
    """
    _reset_config(tmp)

    from core import maaplan, skills, stagenav

    # ① 谁要做前置检查
    assert skills._home_check_on('sweep', {})
    assert skills._home_check_on('tool', {})
    assert skills._home_check_on('navigate', {})
    assert not skills._home_check_on('wakeup', {})     # 它自己就是唤醒
    assert not skills._home_check_on('signin', {})     # 不碰游戏
    # 2026-12-02 起 fight 默认就走唤醒 + 导航（单号也一样），所以默认要检查
    assert skills._home_check_on('fight', {})
    assert skills._home_check_on('fight', {'wakeup': True})
    # 不用切号 ≠ 不用导航：不跑 StartUp，但仍要 ESC 回主页再导航
    assert skills._home_check_on('fight', {'noSwitch': True})
    assert not skills._home_check_on('fight', {'assumeStageList': True})
    # 多账号（switch）/ 用户说已经停在关卡列表 → 都不许把人拖回主页
    assert not skills._home_check_on('sweep', {'switch': True})
    assert not skills._home_check_on('navigate', {'assumeStageList': True})
    # 「不用切号」不等于「不用导航」：不回主页也得先退到主页再导航（2026-12-02）
    assert skills._home_check_on('navigate', {'noSwitch': True})

    def run(home, alive, reach, wake=None):
        """假 Touch 跑一次 ensure_home，返回 (结果, 走了哪几步)"""
        calls = {'reach': 0, 'wake': 0}
        orig = (stagenav.Touch, stagenav.at_home, stagenav.on_login_page,
                stagenav.in_story_page, stagenav.in_story_dialog,
                stagenav.reach_home, skills.skill_wakeup, skills._account_file,
                skills._maa_dir_of, skills._conn_of, skills._client_of,
                skills._strict_addr, skills._account_name_tail)

        class Touch:
            def ready(self):
                return True, 'adb 正常'

            def game_alive(self, quiet=False):
                return alive

        stagenav.Touch = lambda *a, **k: Touch()
        stagenav.at_home = lambda _t: home
        stagenav.on_login_page = lambda _t: False
        stagenav.in_story_page = lambda _t: False
        stagenav.in_story_dialog = lambda _t: False

        def fake_home(_t, _log):
            calls['reach'] += 1
            return reach, ('在主界面' if reach else '卡在弹窗里')

        def fake_wake(_p, _l, tid=None):
            calls['wake'] += 1
            return {'ok': True, 'how': 'maa-startup'}

        stagenav.reach_home = fake_home
        skills.skill_wakeup = fake_wake
        skills._account_file = lambda x: 'x.json'
        skills._maa_dir_of = lambda f: 'D:/fake-maa'
        skills._conn_of = lambda f, d: {'adb_path': 'adb',
                                        'address': 'emulator-5554'}
        skills._client_of = lambda f: 'Official'
        skills._strict_addr = lambda f: False
        skills._account_name_tail = lambda f: '2144'
        try:
            r = {'how': None}
            try:
                r = skills.ensure_home('', lambda *_: None, wake=wake) or {}
                out = r.get('how')
            except RuntimeError as e:
                out = 'raise:%s' % str(e)[:12]
            return out, calls
        finally:
            (stagenav.Touch, stagenav.at_home, stagenav.on_login_page,
             stagenav.in_story_page, stagenav.in_story_dialog,
             stagenav.reach_home, skills.skill_wakeup, skills._account_file,
             skills._maa_dir_of, skills._conn_of, skills._client_of,
             skills._strict_addr, skills._account_name_tail) = orig

    # ② ensure_home 的四种走法
    how, calls = run(True, True, True)
    assert how == 'already-home' and calls == {'reach': 0, 'wake': 0}, (how, calls)
    how, calls = run(False, True, True)
    assert how == 'reach-home' and calls == {'reach': 1, 'wake': 0}, (how, calls)
    how, calls = run(False, True, False)
    assert how.startswith('raise') and calls == {'reach': 1, 'wake': 0}, (how, calls)
    how, calls = run(False, False, False)
    assert how.startswith('raise') and calls == {'reach': 0, 'wake': 0}, (how, calls)
    # wake=True：走不回去才真唤醒（这是唯一会重启客户端的一档）
    how, calls = run(False, True, False, wake=True)
    assert how == 'wakeup' and calls == {'reach': 1, 'wake': 1}, (how, calls)

    # ③ skill_wakeup：有切号名就跑开始唤醒切号（2026-12-02）；明确不用切号才
    #    先看界面、省一次客户端重启
    ran = {'core': 0}
    orig = (skills.ensure_home, skills._account_file, skills._account_name_tail,
            skills._remember_tail, skills._spec_kw, skills._maa_dir_of,
            maaplan.run_core)
    try:
        def fake_ensure(f, log, tid=None, tail='', wake=False):
            return {'how': 'already-home', 'detail': '当前在明日方舟主界面'}

        def fake_core(spec, tid=None, timeout=0):
            ran['core'] += 1
            return {'ok': True}

        skills.ensure_home = fake_ensure
        skills._account_file = lambda x: 'x.json'
        skills._account_name_tail = lambda f: '2144'
        skills._remember_tail = lambda f, g: ''
        skills._spec_kw = lambda f: {}
        skills._maa_dir_of = lambda f: 'D:/fake-maa'
        maaplan.run_core = fake_core

        # 点名了账号（有切号名）→ 哪怕界面就在主页也要真跑 StartUp 切号：
        # 主页上登的可能是别人（2026-12-02 用户口径）
        r1 = skills.skill_wakeup({'accountName': '2144'}, lambda *_: None)
        assert r1['how'] == 'maa-startup' and ran['core'] == 1, (r1, ran)
        # 用户明说不用切号 → 只把界面退回主页，不重启客户端
        r2 = skills.skill_wakeup({'accountName': '2144', 'switch': False},
                                 lambda *_: None)
        assert r2['how'] == 'already-home' and ran['core'] == 1, (r2, ran)
    finally:
        (skills.ensure_home, skills._account_file, skills._account_name_tail,
         skills._remember_tail, skills._spec_kw, skills._maa_dir_of,
         maaplan.run_core) = orig

    # ④ 多账号：补的那一步自带 switch，且每一步都被盖上——这条捷径在多账号
    #    下绝不能生效（否则第二个号在前一个号的账号上开打）
    #    用 claim：它不像 sweep / weekly / train 那样自己会唤醒，正好验证「补」
    one = [('claim', {'prefix': 'OS'})]
    many, added = skills._with_auto_wake(one, True)
    assert added and many[0] == ('wakeup', {'switch': True}), many
    marked = skills._mark_switch(many, True)
    assert all(p.get('switch') is True for _n, p in marked), marked
    assert skills._mark_switch(one, False) == one


def check_keyword_search(tmp):
    """B80 中文关键词兜底（「结城理模组」→ 作业站全文搜 / 关键词+关卡锁定）

    用户 2026-11-26：「搜索中文不能检索到对应关卡……我让 agent 帮我打模组
    任务，他一直会说没有模组任务的作业」。以前 ``resources.resolve`` 认不出
    就直接 ``mode='unknown'``，界面一句「没有结果」，而作业站上带这个词的
    作业有十几份。

    现在：关键词里认得出关卡就 ``levelKeyword`` + ``document`` **强制锁定**
    （网页上那颗搜索框 + 关卡下拉就是这个组合），认不出就只传 ``document``
    全文搜、按作业自己的 ``stage_name`` 分组。

    作业站用打桩 ``_pull``，不联网。
    """
    _reset_config(tmp)

    from core import copilot, resources

    # ① 前提：这几个词在资源包里压根不是关卡（旧路径就是在这里落空的）
    assert resources.resolve('结城理模组')['mode'] == 'unknown'
    assert resources.resolve('结城理模组')['stages'] == []

    # ② 拆关键词：认得出关卡就拆出来，认得出的形态不止一种
    doc, lock = copilot.split_keyword('结城理模组 4-3')
    assert doc == '结城理模组' and lock and lock['stageId'] == 'main_04-03', (doc, lock)
    doc, lock = copilot.split_keyword('4-3 结城理模组')
    assert doc == '结城理模组' and lock and lock['code'] == '4-3', (doc, lock)
    doc, lock = copilot.split_keyword('结城理模组')
    assert doc == '结城理模组' and lock is None, (doc, lock)
    # 「模组3」这种带数字但不是代号的东西不许被当成关卡
    assert copilot.split_keyword('模组3')[1] is None

    def item(sid, title, rid):
        return {'meta': {'id': rid, 'rating_level': 9, 'views': 10,
                         'uploader': 'zane', 'uploader_id': '7'},
                'content': {'stage_name': sid, 'doc': {'title': title},
                            'opers': [{'name': '银灰', 'skill': 1}],
                            'groups': []}}

    calls = []

    def fake_pull(params, pages=2, limit=50):
        calls.append(dict(params))
        text = str(params.get('document') or '')
        if '结城理' not in text:
            return []
        if params.get('levelKeyword'):
            # 故意混一条别的关进来：锁定必须靠 stage_name 二次校验兜住
            return [item('main_04-03', '4-3 人工制冷【结城理模组任务】', 11),
                    item('act55side_s03', '别关的作业', 12)]
        return [item('main_04-03', '4-3 人工制冷【结城理模组任务】', 11),
                item('act55side_s03', '时间啊，向前！- TL-S-3', 12),
                item('main_04-03', '4-3 结城理单核', 13)]

    orig = copilot._pull
    copilot._pull = fake_pull
    try:
        # ③ 纯关键词：全文搜 → 按关卡分组，每行都带关卡代号，空行不留
        r = copilot.search('结城理模组', {}, pages=1, limit=5)
        assert r['mode'] == 'keyword', r.get('mode')
        assert calls and calls[0] == {'document': '结城理模组'}, calls
        assert r['stages'], '关键词兜底一条都没出来'
        # 2026-12-02 资源包补上 TL-EX/TL-S 之后，act55side_s03 能反查出代号
        # TL-S-3（以前包里没有这条关卡，只能退回 stageId 原样显示）
        codes = {s['stage']['code'] for s in r['stages']}
        assert codes == {'4-3', 'TL-S-3'}, codes
        assert all((s['total'] or 0) > 0 for s in r['stages']), r['stages']
        assert all(s['stage']['stageId'] for s in r['stages'])
        # 关键词结果不是一条推图线，没有「下一关」；说明里要讲清怎么锁定
        assert r['next'] is None, r['next']
        assert '全文搜' in (r.get('note') or ''), r.get('note')

        # ④ 关键词 + 关卡：强制锁定，混进来的别关作业必须被 stage_name 挡掉
        calls.clear()
        r2 = copilot.search('结城理模组 4-3', {}, pages=1, limit=5)
        assert calls and calls[0] == {'levelKeyword': 'main_04-03',
                                      'document': '结城理模组'}, calls
        assert r2['mode'] == 'stage', r2.get('mode')
        assert (r2.get('locked') or {}).get('stage') == '4-3', r2.get('locked')
        assert {s['stage']['code'] for s in r2['stages']} == {'4-3'}, r2['stages']
        assert r2['next'] is None

        # ⑤ 真搜不到还是 unknown（界面照旧显示「没有结果」）
        r3 = copilot.search('不存在的词xyz', {}, pages=1, limit=5)
        assert r3['mode'] == 'unknown' and not r3['stages'], r3

        # ⑥ 助手：build_run 不许照单全挂跨关卡的作业，要问清是哪一关
        from core import agent, multiacct, settings
        settings.save({'maaDir': 'D:/fake-maa'})
        orig_roster, orig_snap = agent._roster, multiacct._snap_of
        try:
            agent._roster = lambda files, names, d: ([
                {'file': 'a.json', 'name': 'A', 'channel': '',
                 'accountName': '1234', 'nameSource': 'settings',
                 'maaDir': d, 'profile': '', 'ops': [], 'stages': []}], [], '')
            multiacct._snap_of = lambda f: {}
            out = agent._tool_build_run({'keyword': '结城理模组',
                                         'accounts': [], 'mode': 'copy',
                                         'start': False})
        finally:
            agent._roster, multiacct._snap_of = orig_roster, orig_snap
        assert out.get('error') and '关卡' in out['error'], out
        assert out.get('keywordStages'), out
    finally:
        copilot._pull = orig


def check_daily_longgrass(tmp):
    """B81 多账号一键长草（读每号配置的理智作战关卡 / 白本兜底 / 不自己导航）

    用户口径（2026-11-26）：多账号日常别再用「我们的导航 + 作业站」打——MAA
    这时也在跑自己的日常队列，两条腿抢同一台模拟器就报错。改成：读每个号自己
    MAA 配置里「理智作战」的关卡 → 用户确认 → 用 MAA 的开始唤醒 + 理智作战 +
    公招/基建/信用/领奖跑；没配档案的号用白本（地址/切号名/关卡留空）。

    五件事：白本内容、档案字段映射、核心任务链的形状（不带 Copilot、Fight
    次数不写 0）、探测与排方案、工具与引导卡片接线。全程打桩，不连模拟器。
    """
    _reset_config(tmp)

    from core import agent, daily, eventnav, maa, maaplan, multiacct

    # ① 白本：任务顺序 + 从 181 抄来的参数；地址 / 切号名 / 关卡必须留空
    tpl = daily.load_default()
    assert tpl['tasks'] == ['startup', 'recruit', 'infrast', 'fight',
                            'mall', 'award'], tpl['tasks']
    ch = tpl['chain']
    assert ch['recruit']['times'] == 4, ch['recruit']
    assert ch['recruit']['first_tags'] == ['支援机械'], ch['recruit']
    assert ch['infrast']['drones'] == 'CombatRecord', ch['infrast']
    assert ch['infrast']['threshold'] == 0.3, ch['infrast']
    assert ch['mall']['buy_first'] == ['招聘许可'], ch['mall']
    assert ch['mall']['blacklist'] == ['碳', '家具', '加急许可'], ch['mall']
    assert ch['award']['mail'] and ch['award']['orundum'], ch['award']
    assert not tpl.get('stage') and not tpl.get('accountName'), tpl
    assert not tpl.get('address'), tpl

    # ② 档案 → 任务链：只认勾了的；Copilot 进不了核心队列要跳过；
    #    只剩「开始唤醒」等于没配日常，得退回白本
    prof = {'TaskQueue': [
        {'TaskType': 'StartUp', 'IsEnable': True,
         'AccountName': '181****5505', 'AccountSwitchEnabled': True},
        {'TaskType': 'Recruit', 'IsEnable': True, 'MaxTimes': 4,
         'Level3Choose': True, 'Level4Choose': True, 'Level5Choose': False,
         'Level6Choose': False, 'PreserveTagEnabled': True,
         'PreserveTagList': ['支援机械'], 'ForceRefresh': True, 'ExtraTagMode': 0},
        {'TaskType': 'Infrast', 'IsEnable': True, 'UsesOfDrones': 'CombatRecord',
         'DormThreshold': 30, 'OriginiumShardAutoReplenishment': True,
         'DormFilterNotStationed': True, 'ReceptionMessageBoard': True,
         'SendClue': True, 'RoomList': [{'Room': 'Mfg'}, {'Room': 'Trade'}],
         'PlanSelect': -1},
        {'TaskType': 'Fight', 'IsEnable': True, 'StagePlan': ['Annihilation']},
        # 没勾的理智作战不算（用户档案里常见「日常/活动/剿灭」三档并排）
        {'TaskType': 'Fight', 'IsEnable': False, 'StagePlan': ['OS-9']},
        # Copilot 根本进不了 MaaCore 的任务队列（见 maaplan 顶部）
        {'TaskType': 'Copilot', 'IsEnable': True},
        {'TaskType': 'Mall', 'IsEnable': True, 'FirstList': '招聘许可',
         'BlackList': '碳;家具', 'CreditFight': True, 'CreditFightFormation': 1,
         'VisitFriends': True, 'Shopping': True},
        {'TaskType': 'Award', 'IsEnable': True, 'Award': True, 'Mail': True,
         'FreeGacha': True, 'Orundum': True, 'Mining': True,
         'SpecialAccess': True},
    ]}
    keys, stages, chain = daily.chain_of_queue(prof['TaskQueue'])
    assert keys == ['startup', 'recruit', 'infrast', 'fight', 'mall', 'award'], keys
    assert stages == ['Annihilation'], stages
    assert chain['recruit']['times'] == 4 and chain['recruit']['select'] == [3, 4]
    assert chain['infrast']['drones'] == 'CombatRecord'
    assert chain['infrast']['plan_index'] == -1
    assert chain['mall']['blacklist'] == ['碳', '家具']
    assert chain['mall']['formation_index'] == 0
    assert chain['award']['recruit'] is True          # FreeGacha → MaaCore 的 recruit
    assert 'times' not in chain['fight']              # 没勾次数限制就别乱给
    only_wake = [{'TaskType': 'StartUp', 'IsEnable': True}]
    k2, _s2, _c2 = daily.chain_of_queue(only_wake)
    assert set(k2) <= {'startup'}, k2                 # detect 会据此退回白本

    # ③ 核心任务链：一键长草的六个任务、没有 Copilot、Fight 次数不是 0
    spec = {'tasks': keys, 'stages': stages, 'taskParams': chain,
            'accountName': '181****5505', 'switchAccount': True,
            'clientType': 'Bilibili', 'maaDir': tmp}
    seq = maaplan.core_tasks(spec, tmp)
    assert [t for t, _ in seq] == ['StartUp', 'Recruit', 'Infrast', 'Fight',
                                   'Mall', 'Award'], [t for t, _ in seq]
    p = {t: v for t, v in seq}
    assert p['StartUp']['client_type'] == 'Bilibili', p['StartUp']
    assert p['StartUp']['account_name'] == '181****5505', p['StartUp']
    assert p['Fight']['stage'] == 'Annihilation', p['Fight']
    assert p['Fight']['times'] == 999, p['Fight']     # 单关刷到理智不足
    assert 'max_times' not in p['Recruit'], p['Recruit']
    assert p['Infrast']['plan_index'] == -1, p['Infrast']
    assert p['Mall']['buy_first'] == ['招聘许可'], p['Mall']
    assert p['Award']['specialaccess'] is True, p['Award']

    # 勾了「限制次数」就照办，别被 999 盖掉
    spec2 = dict(spec, taskParams=dict(chain, fight={'times': 3}))
    f2 = {t: v for t, v in maaplan.core_tasks(spec2, tmp)}
    assert f2['Fight']['times'] == 3, f2['Fight']

    # 一键长草的语义：档案里两关（剿灭 + 活动）也都要刷到理智不够，
    # 不是「每关打一遍」——run_plan 会给逐号 spec 打 farmToEmpty
    spec3 = dict(spec, farmToEmpty=True)
    f3 = [p['times'] for t, p in maaplan.core_tasks(spec3, tmp) if t == 'Fight']
    assert f3 and all(n == 999 for n in f3), f3

    # ④ 探测：有档案读关卡；没档案用白本并要问关卡
    orig_c = multiacct.candidates
    orig_d = multiacct._maa_dir
    orig_l = daily._load_cfg
    orig_e = getattr(eventnav, 'ENTRIES')
    try:
        multiacct.candidates = lambda: [
            {'file': 'own.json', 'name': '有档案的号', 'nickName': '',
             'channel': '官服', 'level': 120, 'maaProfile': '181',
             'accountName': '181****5505', 'maaDir': tmp, 'progress': {},
             'adbAddress': 'emulator-5554'},
            {'file': 'bare.json', 'name': '没档案的号', 'nickName': '',
             'channel': 'bilibili服', 'level': 100, 'maaProfile': '',
             'accountName': '某b服名', 'maaDir': tmp, 'progress': {},
             'adbAddress': 'emulator-5554'},
        ]
        multiacct._maa_dir = lambda req=None: tmp
        daily._load_cfg = lambda d: {'Configurations': {
            '181': dict(prof, Gui={'ConnectSettings': {'Address': 'emulator-5554',
                                                       'Config': 'LDPlayer'}})},
            'Current': '181'}
        info = daily.detect({'accounts': []})
        assert info['ok'], info
        by = {a['file']: a for a in info['accounts']}
        own, bare = by['own.json'], by['bare.json']
        assert own['source'] == 'profile' and own['profile'] == '181', own
        assert own['stages'] == ['Annihilation'], own['stages']
        assert own['address'] == 'emulator-5554', own['address']
        assert not own['needStage'], own
        assert bare['source'] == 'default' and not bare['stages'], bare
        assert bare['needStage'] and bare['tasks'] == list(daily.ORDER), bare
        assert [x['file'] for x in info['needStage']] == ['bare.json'], info['needStage']

        # 用户没给关卡 → 没档案的号排不出来，原样告诉他缺什么
        p0 = daily.plan({'accounts': []})
        assert p0['ok'] and [r['file'] for r in p0['rows']] == ['own.json'], p0
        assert [x['file'] for x in p0['needStage']] == ['bare.json'], p0['needStage']

        # 给了关卡 → 两个号都刷它（用户改口以他为准）
        p1 = daily.plan({'accounts': [], 'stage': 'OS-8'})
        assert p1['ok'] and len(p1['rows']) == 2, p1
        assert all(r['stages'] == ['OS-8'] for r in p1['rows']), p1['rows']
        assert p1['rows'][0]['tasks'] == keys, p1['rows'][0]

        # 只有没档案的号、又不给关卡 → 直接说排不出来（不偷偷用白本的空关卡）
        p2 = daily.plan({'accounts': ['bare.json']})
        assert not p2['ok'] and p2['needStage'], p2

        # 推荐设置只补「自己没写关卡」的号：别人配好的剿灭不许被改掉
        p3 = daily.plan({'accounts': [], 'fallbackStage': 'OS-8'})
        assert p3['ok'], p3
        by3 = {r['file']: r for r in p3['rows']}
        assert by3['own.json']['stages'] == ['Annihilation'], by3['own.json']
        assert by3['bare.json']['stages'] == ['OS-8'], by3['bare.json']

        # 推荐关卡：只挑还开着的活动，默认 -8（用真实存在的前缀 OS，
        # 关卡代号要能被资源包认出来——认不出就往下退一档，这本身也是逻辑）
        eventnav.ENTRIES = {'OS': {'name': '测试活动', 'until': '2999-01-01'}}
        rec = daily.recommended()
        assert rec and rec[0]['code'] == 'OS-8', rec
        # 活动没结束但关卡认不出（ZZ 不在资源包里）→ 宁可不推荐
        eventnav.ENTRIES = {'ZZ': {'name': '假活动', 'until': '2999-01-01'}}
        assert daily.recommended() == [], daily.recommended()

        # ⑤ 执行：交给 run_plan 的「按模拟器分组」，逐号参数都带过去
        got = {}
        orig_run = maaplan.run_plan
        try:
            maaplan.run_plan = lambda rows, base, tid=None: got.update(
                rows=rows, base=base) or {'ok': True}
            daily.run({'rows': p1['rows'], 'maaDir': tmp}, None)
        finally:
            maaplan.run_plan = orig_run
        assert len(got['rows']) == 2, got
        assert got['base']['tasks'] == list(daily.ORDER), got['base']
        assert got['rows'][0]['chain']['mall']['buy_first'] == ['招聘许可'], got['rows'][0]

        # ⑤2 逐号 spec：任务清单 / 关卡 / 参数 / 档案 / 客户端类型都不能共用一份
        seen = []
        orig_core, orig_running = maaplan.run_core, maa.running_in
        from core import envcheck
        orig_ensure = envcheck.ensure
        try:
            maaplan.run_core = lambda spec, tid=None: seen.append(dict(spec)) or {'ok': True}
            maa.running_in = lambda d: None
            # 这一步验的是「逐号 spec 别共用一份」；环境闸会连真 adb，这里
            # 放行（闸本身由 B89 单独盯，别在这儿重复验）
            envcheck.ensure = lambda *a, **k: (True, '')
            maaplan.run_plan(p1['rows'], {'tasks': list(daily.ORDER),
                                          'maaDir': tmp}, None)
        finally:
            maaplan.run_core, maa.running_in = orig_core, orig_running
            envcheck.ensure = orig_ensure
        assert len(seen) == 2, seen
        a0, a1 = seen
        assert a0['tasks'] == keys and a0['stages'] == ['OS-8'], a0
        assert a0['taskParams']['infrast']['drones'] == 'CombatRecord', a0['taskParams']
        assert a0['profile'] == '181', a0            # 用他自己的连接设置
        assert a0['clientType'] == 'Official', a0    # 官服按官服包开
        assert a1['clientType'] == 'Bilibili', a1    # b 服不许被按官服启动
        assert a1['accountName'] == '某b服名', a1
        assert a0.get('farmToEmpty') is True, a0     # 一键长草：刷到理智不够
        assert 'noNav' not in a0, a0                 # 一键长草不需要我们导航
    finally:
        multiacct.candidates = orig_c
        multiacct._maa_dir = orig_d
        daily._load_cfg = orig_l
        eventnav.ENTRIES = orig_e

    # ⑥ 接线：两个工具都在、daily_run 走写操作闸门、引导卡片有那一条
    names = [t['function']['name'] for t in agent.TOOLS]
    assert 'daily_check' in names and 'daily_run' in names, names
    assert agent._HANDLERS.get('daily_check'), 'daily_check 是只读工具'
    assert agent._WRITE_HANDLERS.get('daily_run'), 'daily_run 必须先确认'
    js = open(os.path.join(REPO, 'frontend', 'app.js'),
              encoding='utf-8', errors='ignore').read()
    assert '帮我使用推荐设置一键长草刷左侧所有账号' in js, '引导卡片没加上'
    # 提示词里必须点名这条路，否则模型还会拿 build_run(mode=daily) 顶替
    assert 'daily_check' in agent.SYSTEM and 'daily_run' in agent.SYSTEM


def check_app_icon(tmp):
    """B82 程序图标：吃美术源出多尺寸 ICO，美术源坏了也不许让打包挂掉

    图标是用户唯一看得到、却最容易被「打包漏文件」坑掉的东西：

    - ICO 里只有 256 一档时，任务栏 / 开始菜单会硬缩，糊成一团 → 七档必须齐；
    - ``resources/assets/icon.png`` 没进包（或路径写错），exe 会静悄悄落回
      PyInstaller 的默认图标，构建日志一个字都不报，装完才发现变成别人的壳；
    - 美术源读坏了（真有人传了个 CMYK JPEG 改后缀）不能连累打包 → 必须能退回
      现画的占位图。

    全程只读仓库资源，产物写临时目录，不碰 ``build/``。
    """
    import importlib.util

    from PIL import Image

    src = os.path.join(REPO, 'resources', 'assets', 'icon.png')
    assert os.path.isfile(src), '图标美术源丢了：%s' % src
    im = Image.open(src)
    assert im.width == im.height, '美术源必须是正方形，现在是 %s' % (im.size,)
    assert im.width >= 256, '美术源太小（%d），放到 256 会糊' % im.width
    assert im.mode == 'RGBA', '美术源要转成 RGBA（%s 没法带透明）' % im.mode
    assert im.getchannel('A').getextrema()[0] == 0, \
        '美术源四周不透明，装到任务栏上就是个白方块'

    spec = importlib.util.spec_from_file_location(
        'build_under_test', os.path.join(REPO, 'tools', 'build.py'))
    bld = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bld)
    bld.ICON = os.path.join(tmp, 'icon.ico')

    out = bld.make_icon()
    assert out and os.path.isfile(out), '生成不出 ico：%s' % out
    got = sorted(Image.open(out).info.get('sizes') or [], reverse=True)
    assert got[:1] == [(256, 256)], got          # 大图标视图那一档
    assert (16, 16) in got, '缺 16px 档：%s' % (got,)
    assert len(got) >= 5, '尺寸档太少（任务栏会硬缩）：%s' % (got,)

    keep = bld.ICON_SRC
    bld.ICON_SRC = os.path.join(tmp, 'nope.png')
    try:
        out2 = bld.make_icon()
        assert out2 and os.path.isfile(out2), '美术源缺失时必须退回占位图标'
    finally:
        bld.ICON_SRC = keep

    doc = open(os.path.join(REPO, 'docs', 'resources.md'),
               encoding='utf-8').read()
    assert 'assets/icon.png' in doc, 'docs/resources.md 没写美术源在哪'


def check_icon_cache_refresh(tmp):
    """B83 换完 exe 主动刷图标缓存（不刷的话重启电脑也不管用）

    2026-11-28 现场：v2.8.7 装好了，桌面快捷方式还是 v2.8.6 的旧图。
    `install.ps1` 换完文件直接 Start-Process，全程没通知 shell；本机
    `iconcache_*.db` 时间戳停在 11-25 02:49，而系统 11-26 12:23 重启过
    —— 说明**重启不会重建缓存**，只能主动发 SHCNE_ASSOCCHANGED。

    这里不去碰真实缓存目录（也碰不到）：on_start 打桩到临时 update 目录，
    验的是「替换成功补一次、没装成功不白刷」，最后真调一次函数本身。
    """
    from core import appupdate

    keep = (appupdate.update_dir, appupdate._current, appupdate._state,
            appupdate._save_state, appupdate.refresh_icon_cache)
    try:
        upd = os.path.join(tmp, 'update-icon')
        os.makedirs(upd, exist_ok=True)
        appupdate.update_dir = lambda: upd
        appupdate._current = lambda: '2.8.8'
        appupdate._state = lambda: {}
        appupdate._save_state = lambda st: None

        hits = []
        appupdate.refresh_icon_cache = lambda: (hits.append(1), True)[1]

        # 1) 替换成功（pending.to == 当前版本）→ 必须补一次刷新
        appupdate._write_json(os.path.join(upd, 'pending.json'),
                              {'from': '2.8.7', 'to': '2.8.8', 'tag': 'v2.8.8'})
        st = appupdate.on_start()
        assert st.get('ok') is True, st
        assert len(hits) == 1, '替换成功后没刷新图标缓存，用户会一直看旧图标'

        # 2) 没装成功（还是旧版本号）→ 不许白刷，还要带出失败原因
        appupdate._current = lambda: '2.8.7'
        appupdate._write_json(os.path.join(upd, 'pending.json'),
                              {'from': '2.8.7', 'to': '2.8.8', 'tag': 'v2.8.8'})
        with io.open(os.path.join(upd, 'install-error.txt'), 'w', encoding='utf-8') as f:
            f.write('替换 _internal 失败 rc=9')
        st = appupdate.on_start()
        assert st.get('ok') is False and 'rc=9' in (st.get('error') or ''), st
        assert len(hits) == 1, '没装成功却去刷了图标缓存'

        # 3) 函数本身：Windows 上必须能调通（无副作用，只让 shell 重扫）
        appupdate.refresh_icon_cache = keep[4]
        if os.name == 'nt':
            assert appupdate.refresh_icon_cache() is True, 'SHChangeNotify 调用失败'
    finally:
        (appupdate.update_dir, appupdate._current, appupdate._state,
         appupdate._save_state, appupdate.refresh_icon_cache) = keep


def check_avatar_cache(tmp):
    """B84 干员头像按需下载：安装包不带图，用到哪张下哪张

    2026-11-28 加。三条线被钉死：

    - **安装包不许变大**：350+ 张 96px WebP 约 2MB，只能落 ``config/cache/avatar``；
    - **索引决定要不要走镜像**：数据分支没这张时还去挨个试三个镜像，等于每张
      白等 5 秒（实测首张 5.7s → 0.7s）；
    - **拿不到就 404，前端回落首字母**：负缓存 5 分钟，别让列表页每次刷新
      都把失败请求重打一遍。

    全程打桩，不联网、不写真 config（``settings.CONFIG_DIR`` 指到临时目录）。
    """
    from core import avatarcache, settings

    keep = (settings.CONFIG_DIR, avatarcache.avatar_index,
            avatarcache._from_mirrors, avatarcache._from_prts,
            dict(avatarcache._neg))
    try:
        settings.CONFIG_DIR = os.path.join(tmp, 'cfg-avatar')
        avatarcache._neg.clear()

        webp = b'RIFF' + b'\x00' * 4 + b'WEBP' + b'\x00' * 2000
        png = b'\x89PNG\r\n\x1a\n' + b'\x00' * 2000

        # 1) id 只认 [A-Za-z0-9_]，路径穿越必须当场拒绝
        for bad in ['../x', 'a/b', '', 'x' * 80, 'char_002.amiya', '..']:
            try:
                avatarcache.fetch(bad)
                raise AssertionError('id 没校验住：%r' % (bad,))
            except KeyError:
                pass

        # 2) 索引里有 → 走镜像；落盘后第二次不再下载
        avatarcache.avatar_index = lambda: {'char_002_amiya': {}}
        calls = []
        avatarcache._from_mirrors = lambda cid: (calls.append('m'), (webp, 'webp'))[1]
        avatarcache._from_prts = lambda cid: (calls.append('p'), None)[1]
        data, ext = avatarcache.fetch('char_002_amiya')
        assert ext == 'webp' and data[:4] == b'RIFF', (ext, data[:8])
        assert calls == ['m'], calls
        assert os.path.isfile(os.path.join(avatarcache.cache_dir(),
                                           'char_002_amiya.webp'))
        avatarcache.fetch('char_002_amiya')
        assert calls == ['m'], '命中缓存后又去下载了：%r' % (calls,)

        # 3) 索引里没有 → 不许空跑三个镜像，直接兜底 PRTS
        calls.clear()
        avatarcache.avatar_index = lambda: {}
        avatarcache._from_prts = lambda cid: (calls.append('p'), (png, 'png'))[1]
        data, ext = avatarcache.fetch('char_1001_amiya2')
        assert ext == 'png' and calls == ['p'], (ext, calls)

        # 4) 两条路都挂 → KeyError；5 分钟内不再重试（负缓存）
        calls.clear()
        avatarcache.avatar_index = lambda: {'char_999_none': {}}
        avatarcache._from_mirrors = lambda cid: (calls.append('m'), None)[1]
        avatarcache._from_prts = lambda cid: (calls.append('p'), None)[1]
        for _ in range(2):
            try:
                avatarcache.fetch('char_999_none')
                raise AssertionError('拿不到却返回了')
            except KeyError:
                pass
        assert calls == ['m', 'p'], '负缓存没生效，重复打了网络：%r' % (calls,)

        # 5) 不是图片的字节（CDN 回一段 HTML / 空包）一律不认
        assert avatarcache._ok(b'<html>404 not found</html>' * 100) == ''
        assert avatarcache._ok(b'') == ''
        assert avatarcache._ok(b'RIFF' + b'\x00' * 4000) == '', '假的 RIFF 也认了'

        # 6) 占用统计与清理
        st = avatarcache.stats()
        assert st['files'] >= 2, st
        avatarcache.clear()
        assert avatarcache.stats()['files'] == 0, '清缓存没清干净'
    finally:
        (settings.CONFIG_DIR, avatarcache.avatar_index,
         avatarcache._from_mirrors, avatarcache._from_prts) = keep[:4]
        avatarcache._neg.clear()
        avatarcache._neg.update(keep[4])


def check_account_avatar(tmp):
    """B85 账号头像改成看板娘 + 资源统一到 pack-data

    2026-11-28 加。用户提的三件事，各钉一条：

    - **账号头像不许再是首字**：森空岛同步时存了两样东西——``account.avatar``
      （游戏内头像直链）和 ``account.secretary``（看板娘 charId / 皮肤）。
      取哪张由设置 ``acctAvatar`` 决定（2026-11-29 起默认游戏内，可切看板娘），
      两样都没有的账号（MAA 导入的）才退回昵称首字；
    - **头像资源只走 pack-data**：之前单独开了 ``avatar-data`` 分支，是因为
      pack.yml 强推会冲掉它。现在 pack.yml 改成「继承整条分支再覆盖自己那
      三个文件」，头像和主题都住 pack-data，客户端不该再认别的分支名；
    - **图片要有尺寸约束**：``object-fit: cover`` 缺失时 96px 的正方形会按
      原尺寸撑破 36px 的圆角块。
    """
    import json
    from core import accounts, packrepo, settings

    repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    js = open(os.path.join(repo, 'frontend', 'app.js'), encoding='utf-8').read()
    css = open(os.path.join(repo, 'frontend', 'style.css'), encoding='utf-8').read()

    # 1) 后端把 secretary 带出来（列表页直接用，不用再请求详情）
    keep_dir = settings.ACCOUNTS_DIR
    d = os.path.join(tmp, 'cfg-acct')
    os.makedirs(d, exist_ok=True)
    snap = {
        'account': {'uid': '1', 'nickName': '测试#1234', 'channelName': '官服',
                    'secretary': {'charId': 'char_4080_lin', 'name': '林',
                                  'skinId': 'char_4080_lin@summer#19'}},
        'stats': {'charCount': 100, 'charTotal': 440},
    }
    with open(os.path.join(d, '测试#1234 官服.json'), 'w', encoding='utf-8') as f:
        json.dump(snap, f, ensure_ascii=False)
    # 没有 secretary 的（MAA 导入的账号长这样）
    with open(os.path.join(d, '纯导入.json'), 'w', encoding='utf-8') as f:
        json.dump({'account': {'uid': '2', 'nickName': '纯导入'},
                   'stats': {}}, f, ensure_ascii=False)
    try:
        settings.ACCOUNTS_DIR = d
        rows = {r['file']: r for r in accounts.list_accounts()}
        assert rows['测试#1234 官服.json']['secretary']['charId'] == 'char_4080_lin', \
            rows['测试#1234 官服.json'].get('secretary')
        assert rows['纯导入.json']['secretary'] == {}, rows['纯导入.json']['secretary']
    finally:
        settings.ACCOUNTS_DIR = keep_dir

    # 2) 前端三处头像都走同一个 helper，按设置的来源取图，不许各自拼首字
    assert 'function acctAvatar(' in js and 'function acctAvatarUrl(' in js, 'app.js 缺头像 helper'
    assert "a.secretary.charId" in js and "a.avatar" in js, '两种头像来源没都读'
    assert "=== 'secretary'" in js, '看板娘分支没了'
    assert "'/api/gasset/img?u='" in js, '游戏内头像没走白名单代理（直连 CDN 会漏 referer）'
    assert 'onerror="this.remove()"' in js, '头像 img 缺 onerror 自删（加载失败会裂图）'
    assert js.count('${acctAvatar(a, cls)}') == 2, \
        '侧栏/设置页应该都用 acctAvatar，实际 %d 处' % js.count('${acctAvatar(a, cls)}')
    assert "hBox.classList.toggle('has-pic', !!hSrc)" in js, '顶部头像没跟设置走'
    assert "classList.remove('ef', 'has-pic')" in js, '删光账号后头像状态没清干净'

    # 3) 样式：图片铺满 + 裁边
    assert '.avatar img, .hero-avatar img' in css, 'style.css 缺头像图片规则'
    assert 'object-fit: cover' in css, '头像没写 object-fit，会拉伸变形'
    assert '.avatar {' in css and 'position: relative' in css, '.avatar 缺定位（img 绝对定位要靠它）'

    # 4) 头像资源统一走 pack-data（不再有 AVATAR_BRANCH 这条岔路）
    assert not hasattr(packrepo, 'AVATAR_BRANCH'), 'packrepo 还留着 AVATAR_BRANCH'
    assert not hasattr(packrepo, 'avatar_urls'), 'packrepo 还留着 avatar_urls'
    for u in packrepo.mirror_urls('resources/avatars/char_002_amiya.webp'):
        assert '/' + packrepo.PACK_BRANCH + '/' in u or '@' + packrepo.PACK_BRANCH + '/' in u, \
            '头像地址没指向 pack-data：%s' % u
    from core import avatarcache
    src = open(avatarcache.__file__, encoding='utf-8').read()
    assert 'avatar_urls' not in src, 'avatarcache 还在用 avatar_urls'


def check_op_detail_desc(tmp):
    """B86 作业详情弹窗：作业简介 + 干员头像

    2026-11-28 加。用户截图里那份弹窗只有「干员与要求」，两个诉求各钉一条：

    - **作业简介**：作者写在 ``doc.details`` 里的自由文本，之前只有搜索列表
      截 400 字给 ``briefOf`` 用，详情弹窗拿不到全文。改成 ``/api/op`` 原样
      下传，前端超 7 行折叠——不筛行，怕把「这个位置要手动下干员」这类关
      键说明当推广删掉；
    - **干员头像**：``detail_opers`` 从资源包索引里补 ``charId`` / ``stars``，
      前端复用抽卡那套 ``opAv()``。名字对不上资源包（改名、异格）时 charId
      为空，img 不渲染，退回首字底块，不会裂图。

    这两条都是「字段有没有从头传到尾」，桩掉网络请求直接查返回值最稳。
    """
    repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    js = open(os.path.join(repo, 'frontend', 'app.js'), encoding='utf-8').read()
    css = open(os.path.join(repo, 'frontend', 'style.css'), encoding='utf-8').read()

    from core import api, copilot

    content = {
        'stage_name': 'act46side_01',
        'doc': {'title': 'OS-1 - 呼号声中',
                'details': '原作者：萧然Q\n作业交流群 123456\n站位见图'},
        'opers': [{'name': '艾雅法拉'}, {'name': '这个人不存在'}],
        'actions': [{'type': 'Deploy'}, {'type': 'Skill'}],
    }
    keep = copilot.operation_detail
    try:
        copilot.operation_detail = lambda cid: {'meta': {'id': cid}, 'content': content}
        d = api.api_op({'id': '73176'}, None)
    finally:
        copilot.operation_detail = keep

    # 1) 简介原样下传（含换行，不截断）
    assert d['desc'] == content['doc']['details'], repr(d.get('desc'))
    assert d['desc'].count('\n') == 2, '简介的换行丢了（前端靠 pre-wrap 排版）'

    # 2) 干员带上 charId / 星级；认不出的名字留空（前端退回首字）
    o1, o2 = d['opers']
    assert o1['charId'].startswith('char_'), o1.get('charId')
    assert o1['stars'] == 6, o1.get('stars')
    assert o2['charId'] == '', '认不出的干员不该瞎编 charId：%r' % o2.get('charId')
    # 详情_opers 的展示字段没被这轮改动挤掉
    assert 'req' in o1, 'req 丢了'

    # 3) 前端：简介块 + 折叠 + 头像行
    assert '<div id="op-desc" hidden></div>' in js, '弹窗里没有简介占位'
    assert '作业简介' in js, '没有「作业简介」标题'
    assert 'String(d.desc || \'\')' in js, '没读 /api/op 的 desc'
    assert "classList.toggle('open')" in js, '「展开全文」没有展开态'
    assert '<div class="op-row">' in js, '干员行没用 op-row'
    assert '${opAv(o.charId, o.name, o.stars)}' in js, '干员行没接头像'
    assert 'rgba(255,255,255' not in js.split('function check_op_detail_desc')[0][-4000:], \
        '干员行还在写死白色边框'

    # 4) 样式：折叠高度 + 头像尺寸
    assert '.op-desc-text.open { max-height: none; }' in css, '展开后没解除高度限制'
    assert '.op-row .op-av {' in css, '弹窗里的头像没单独定尺寸'
    assert 'white-space: pre-wrap' in css, '简介不保留换行会挤成一坨'


def check_garrison_stat(tmp):
    """B87 卫戍协议战绩（图标零打包 / 三个接口拼装 / 界面结构）

    2026-11-28 加。这一页的立论是「官方资源接口把图标 CDN 直链发下来」，
    所以安装包一张图都不用带；底下几条都是这轮踩过的坑，各钉一行：

    - **图标白名单**：``/api/garrison/img`` 的 url 由前端传，不卡白名单就成了
      任意 URL 代理（SSRF）。只放行鹰角两个 CDN，其它一律空串，前端回落占位块；
    - **分队名 vs 技能名**：分队名是带队的干员 / NPC（登录版 ``name``、公开版
      ``initiatorName``，例如「复奏」）；「二重奏」是分队技能（``effectName``）。
      2026-11-28 这两个字段反过一次，整排分队都显示成技能名；
    - **没生效的盟约不算常用**：``layer=0`` 或 ``activate=0`` 的条目也算场次，
      结果「最高 0」混进常用盟约；
    - **首领名**：资源没给名字时按 enemyId 查映射，别把 enemy_1521_dslily
      直接甩到界面上；
    - **盟约图标绿底**：白线稿配黑底在浅色主题下几乎看不见，用 ``#123a30``。
    - **证章不是模组**：``uniequip_001_*`` 公开资源里不列、CDN 也没图，查不到时
      变量是 None 还去 ``.get`` 会让整页「拉取失败」（2026-11-29 用户撞上）；
      查不到的一律按 id 拼 CDN 图兜底，证章直接当没有。
    - **切号要认账**：页头 ``#gar-sub`` 是速刷/战绩共用的，战绩视图也得刷；
      战绩请求按发起时的账号记，别拿 ``S.current`` 写缓存（中途切号会串）。

    三件事都靠桩掉网络请求来查返回值（真接口要 token，跑不了 CI）。
    """
    repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    js = open(os.path.join(repo, 'frontend', 'app.js'), encoding='utf-8').read()
    css = open(os.path.join(repo, 'frontend', 'style.css'), encoding='utf-8').read()
    html = open(os.path.join(repo, 'frontend', 'index.html'), encoding='utf-8').read()
    main_src = open(os.path.join(repo, 'backend', 'main.py'), encoding='utf-8').read()
    api_src = open(os.path.join(repo, 'backend', 'core', 'api.py'), encoding='utf-8').read()

    from core import accounts, garrisonstat, gasset

    # 1) 图标地址白名单：只放行鹰角 CDN，其余一律空串
    assert gasset.normalize('https://web.hycdn.cn/a/b.png?v=1') == 'https://web.hycdn.cn/a/b.png?v=1'
    assert gasset.normalize('http://bbs.hycdn.cn/x.png') == 'https://bbs.hycdn.cn/x.png', \
        'http 要能归一成 https'
    for bad in ('', None, 'ftp://web.hycdn.cn/a.png', 'https://evil.com/a.png',
                'https://web.hycdn.cn.evil.com/a.png', 'https://127.0.0.1/a.png'):
        assert gasset.normalize(bad) == '', '白名单漏了：%r' % (bad,)

    # 2) 富文本清洗：HTML 标签吃掉，<战斗中> 这种语义标签换成书名号保留
    assert garrisonstat.text('<b>加血</b> 20%') == '加血 20%'
    assert garrisonstat.text('<color=#ff0000>红字</color>') == '红字'
    t = garrisonstat.text('回合<战斗中>额外资金</>')
    assert '〈战斗中〉' in t and '<' not in t, '语义标签没换成书名号：%r' % t

    # 3) 三个接口拼装（桩掉 token / guide / resource / info）
    guide = {
        'versionInfo': {'seasonId': 'act3autochess', 'versionId': 'v1'},
        'image': [{'backgroundPc': 'https://web.hycdn.cn/bg.png'}],
        'chars': [{
            'charId': 'char_291_justl', 'name': '能天使',
            'halfBodyUrl': 'https://web.hycdn.cn/char/half.png',
            'professionIconUrl': 'https://web.hycdn.cn/p.png',
            'skills': [{'skillId': 'sk1', 'name': '过载模式',
                        'iconUrl': 'https://web.hycdn.cn/sk1.png'}],
            'modules': [],
        }],
        'strategies': [{'strategyId': 'band1', 'name': '二重奏',
                        'effect': '每回合额外获得资金', 'initiatorName': '复奏', 'hp': 23}],
        'bonds': [{'bondId': 'b1', 'name': '不屈', 'effect': '生命 +20%'},
                  {'bondId': 'b2', 'name': '精准', 'effect': '攻击 +15%'},
                  {'bondId': 'b3', 'name': '绝技', 'effect': '技能伤害 +100%'}],
    }
    res = {
        'versionInfo': {'activityId': 'act3autochess', 'seasonName': '卫戍协议·第三期',
                        'phaseName': '正赛'},
        'bandInfo': {'band1': {'id': 'band1', 'name': '复奏',
                               'icon': 'https://web.hycdn.cn/band1.png',
                               'desc': '发起人演示', 'totalHp': 23}},
        'bondInfo': {'b1': {'id': 'b1', 'icon': 'https://web.hycdn.cn/b1.png', 'activeCount': 3},
                     'b2': {'id': 'b2', 'icon': 'https://web.hycdn.cn/b2.png'},
                     'b3': {'id': 'b3', 'icon': 'https://web.hycdn.cn/b3.png'}},
        'chessInfo': {'c1': {'chessLevel': 6, 'evolvePhase': 2, 'charName': '能天使',
                             'charLevel': 60, 'charProfession': 'SNIPER', 'id': 'c1'}},
        'bossInfo': {'bz1': {'enemyId': 'enemy_1521_dslily'}},
        'equipInfo': {}, 'titleInfo': {},
    }
    rec1 = {
        'id': 'r1', 'activityId': 'act3autochess', 'completeState': 1, 'bandId': 'band1',
        'bondInfo': [{'bondId': 'b1', 'layer': 385, 'activate': 1},
                     {'bondId': 'b2', 'layer': 0, 'activate': 1},     # 层数 0：没生效
                     {'bondId': 'b3', 'layer': 5, 'activate': 0}],     # 没激活
        'chessSquad': [{'charId': 'char_291_justl', 'chessId': 'c1', 'skillId': 'sk1',
                        'chessInfo': {'charName': '能天使', 'charLevel': 60,
                                      'evolvePhase': 2, 'chessLevel': 6}}],
        'acBossInfo': [{'bossId': 'bz1', 'isHidden': 1, 'isKilled': 1}],
        'gameStartTs': 1000, 'gameEndTs': 1000 + 2940,
        'trophyBefore': 570, 'trophyAfter': 581, 'killCnt': 297, 'coinCost': 189,
        'modeDifficulty': 'ABYSS', 'modeType': 'MULTI', 'passRound': 14,
    }
    rec2 = {'id': 'r2', 'activityId': 'act3autochess', 'completeState': 0, 'bandId': 'band1',
            'bondInfo': [], 'acBossInfo': [],
            'chessSquad': [
                # 证章（uniequip_001_*）+ 资源里查不到的技能：曾经这里 .get(None) 崩整页
                {'charId': 'char_291_justl', 'moduleId': 'uniequip_001_gravel',
                 'skillId': 'sk_vonly'},
                # 资源里查不到的模组：按 id 拼 CDN 图兜底，别整行没图标
                {'charId': 'char_291_justl', 'moduleId': 'uniequip_002_unknown',
                 'skillId': 'sk1'},
                None,                       # 列表里夹 null 是见过的
            ],
            'gameStartTs': 500, 'gameEndTs': 900, 'mode': '规程等级13',
            'modeDifficulty': 'FAST', 'modeType': 'SINGLE', 'passRound': 7}
    raw = {'gameUserInfo': {'name': '测试博士', 'level': 120,
                            'avatar': {'url': 'https://web.hycdn.cn/av.png'}},
           'career': {'totalSingleBattleCnt': 10, 'totalSingleBattleWinCnt': 5,
                      'totalMultiBattleCnt': 20, 'totalMultiBattleWinCnt': 12,
                      'totalTrophyCnt': 574,
                      'bandBadges': [{'id': 'band1', 'masterVictor': 1}],
                      'normalTitles': [], 'specialTitles': [], 'titleTypeCnt': {'BOND': 2}},
           'history': {'records': [rec1, rec2], 'favourRecords': []}}

    class _FakeSk:
        def garrison_info(self, uid, activity_id=None):
            assert uid, 'uid 没传下去'
            return raw

    keep = (accounts.token_for, accounts.get_account, garrisonstat.guide,
            garrisonstat.resources, garrisonstat._session)
    try:
        accounts.token_for = lambda f: 'tok'
        accounts.get_account = lambda f: {'account': {'uid': 58061849, 'channelMasterId': '1'}}
        garrisonstat.guide = lambda force=False: guide
        garrisonstat.resources = lambda sk, force=False: [res]
        garrisonstat._session = lambda token: _FakeSk()
        d = garrisonstat.stat('x.json')
    finally:
        (accounts.token_for, accounts.get_account, garrisonstat.guide,
         garrisonstat.resources, garrisonstat._session) = keep

    c = d['career']
    # 统计口径：总场次/完成率按返回的对局算，生涯总数单独放 totalAll
    assert c['total'] == 2 and c['totalAll'] == 30, (c['total'], c['totalAll'])
    assert c['completeRate'] == 50.0, c['completeRate']
    assert d['counts'] == {'current': 2, 'all': 2}, d['counts']
    assert d['player']['name'] == '测试博士' and d['player']['uid'] == '58061849'
    assert d['season']['name'] == '卫戍协议·第三期'

    # 分队名是带队的干员（「复奏」），「二重奏」是分队技能名，别搞反
    band = d['records'][0]['band']
    assert band['name'] == '复奏', '分队名取成技能名了：%r' % band['name']
    assert band['skill'] == '二重奏', '技能名没带出来：%r' % band['skill']
    assert band['initiator'] == '复奏'
    assert band['icon'].startswith('https://web.hycdn.cn/'), band['icon']
    assert band['master'] is True

    # 常用盟约只算「激活且层数 > 0」的，且最高层数取得对
    assert [b['id'] for b in c['topBonds']] == ['b1'], c['topBonds']
    assert c['topBonds'][0]['maxLayer'] == 385
    assert c['topBonds'][0]['icon'].startswith('https://'), '盟约图标没带上'

    # 首领名按 enemyId 查映射，别直接显示 enemy id
    boss = d['records'][0]['bosses'][0]
    assert boss['name'] == '盐风主教昆图斯', boss['name']
    assert boss['hidden'] is True and boss['killed'] is True
    assert c['bossKills'] == 1 and c['hiddenBossKills'] == 1

    # 干员：阶数 / 精英化 / 技能名 / 立绘都在，精锐标记靠 chessId 判定
    o = d['records'][0]['opers'][0]
    assert (o['tier'], o['phase'], o['level']) == (6, 2, 60), (o['tier'], o['phase'], o['level'])
    assert o['golden'] is False, '没有 goldenChessId 不该判成精锐'
    assert o['skill']['name'] == '过载模式'
    assert o['halfBody'].startswith('https://web.hycdn.cn/'), o['halfBody']

    # 单场基础字段
    r = d['records'][0]
    assert (r['id'], r['success'], r['dur']) == ('r1', True, 2940), (r['id'], r['success'], r['dur'])
    assert r['modeCn'] == '终极模拟 · 联合模拟' and r['modeTypeCn'] == '联合模拟'
    # 官方 mode 优先于代号表：独立模拟的 mode 是「规程等级 N」，
    # 以前被代号表盖成「趣味模拟」，游戏里根本没有这个叫法
    assert d['records'][1]['modeCn'] == '独立模拟 · 规程等级13', d['records'][1]['modeCn']

    # 4) 界面结构：两个 tab + 战绩面板 + 详情抽屉
    assert 'data-garview="quick"' in html and 'data-garview="stat"' in html, '卫戍协议没分 tab'
    assert 'id="gar-pane-quick"' in html and 'id="gar-pane-stat"' in html
    assert 'id="gs-root"' in html, '战绩面板没挂载点'
    assert 'id="btn-gs-refresh"' in html, '战绩视图缺刷新按钮（空态文案还让人点它）'
    assert 'btn-gs-refresh' in js and 'gsEnsure(true)' in js, '刷新按钮没绑强制拉取'
    assert 'gs-dt-opers' in js, '详情里的干员卡漏了网格容器（会一张撑满一行）'
    assert 'function gsOpenDetail(' in js and 'class="gs-drawer"' in js
    assert 'GS_GOLDEN' in js, '精锐标记没用内联 SVG（会多一张图）'
    assert "'/api/garrison/stat'" in api_src, '战绩接口没注册'
    assert '/api/garrison/img' in main_src, '图标代理没注册'

    # 5) 盟约图标绿底（黑底在浅色主题下看不清）
    assert css.count('background: #123a30') >= 3, '盟约图标底不是绿底'
    for old in ('#1a2028', '#1d242c'):
        assert old not in css, '盟约图标还留着黑底 %s' % old
    assert 'filter: brightness(1.25) contrast(1.08)' in css, '白线稿没提亮'
    # 近 10 场叠层的点也一样：半透明底会把白线稿吃得看不见
    assert 'fill="#123a30"' in js, '叠层图的点没铺绿底'

    # 6) 分队名 / 技能名的叫法：分队 = 带队的干员，「常用分队」不是「常用策略」
    assert '常用分队' in js and '常用策略' not in js, '左栏标题还叫策略'
    assert '分队与盟约' in js and '策略与盟约' not in js, '详情标题还叫策略'
    assert '技能：' in js, '详情没把分队技能名单独标出来'

    # 7) 证章 / 资源里查不到的技能与模组：不能崩，也不能把证章摆成模组
    #    （2026-11-29：某个号 100 场里有 11 次带 uniequip_001_gravel，
    #     skill/module 变量是 None 还去 .get，整页变成「拉取失败」）
    ops2 = d['records'][1]['opers']
    assert ops2[0]['module'] is None, '证章被当成模组了（CDN 没图、恒 1 级）'
    assert ops2[0]['skill']['id'] == 'sk_vonly' and \
        ops2[0]['skill']['icon'].endswith('/char_skill/sk_vonly.png'), ops2[0]['skill']
    assert ops2[1]['module']['icon'].endswith('/uniequip/uniequip_002_unknown.png'), \
        '资源里查不到的模组没按 id 拼 CDN 图兜底'
    assert ops2[2]['name'] == '未知干员', 'chessSquad 里夹 null 没兜住'
    assert garrisonstat._module_view('uniequip_001_x', {'name': '证章'}) is None
    assert garrisonstat._module_view('', None) is None
    assert garrisonstat._skill_view('', None) is None

    # 8) 切号：页头是速刷/战绩共用的，两个视图都得刷；战绩请求按「发起时的号」记账
    assert 'function garPaintHead(' in js, '页头没抽成一个函数，两个视图各写一遍会漏'
    assert 'garPaintHead();' in js.split('async function gsEnsure')[1][:400], \
        '战绩视图不刷页头：停在「战绩查询」切号，页头还挂着上一个账号的名字'
    assert 'garStatBusy === want' in js, \
        '战绩忙标志还是布尔值：换号会被旧请求挡住，旧响应还会把成绩写进新号'
    assert 'S.garStatOf[want] = d' in js, '战绩按 S.current 写缓存，请求期间切号会串号'
    assert '这是接口数据的问题，不是 token' in js, \
        '非鉴权异常还劝人重贴 token（这次就是被这句话带偏的）'


def check_training(tmp):
    """B88 干员练度表 + 账号头像设置（读快照 / 图标零打包）

    2026-11-29 加。两块东西：

    - **账号头像设置**（设置 → 常规）：``acctAvatar`` 默认 ``game``（森空岛给的
      游戏内头像，``status.avatar.url`` 官方 CDN 直链），可切 ``secretary``
      （看板娘）。默认值写错等于一夜之间把所有用户的头像换掉，钉死在这里；
      两个值之外一律回 ``game``（手改 settings.json 写坏了不能让界面没头像）。
    - **干员练度表**：纯读账号快照的 chars 段，不发网络请求（MAA 导入的号也能
      看）；技能/模组图标按官方 CDN 拼地址，安装包零增长；「证章」
      （``uniequip_001_*``）不进模组列——CDN 没图、恒 1 级，摆出来只是灰块。
    - **公共技能的等级后缀**（2026-11-29 补）：快照给的是被剥掉后缀的裸 id
      （``skcom_heal_up``），CDN 上只有 ``skcom_heal_up[1]/[2]/[3].png``，
      必须用资源包 ``chars[].skills`` 补正，否则整格空着。
    - **精英化 / 专精图标**（2026-11-29 换 PRTS 那套）：三档剑形是本地素材
      （``frontend/img/elite-0/1/2.png``，mask 上色、随包走），专精是内联 SVG
      三圆花；``.tr-tier`` 必须压过头像 ``img`` 的 z-index，否则剑形只露一角。
    """
    repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    js = open(os.path.join(repo, 'frontend', 'app.js'), encoding='utf-8').read()
    css = open(os.path.join(repo, 'frontend', 'style.css'), encoding='utf-8').read()
    themes = open(os.path.join(repo, 'frontend', 'themes.css'), encoding='utf-8').read()
    html = open(os.path.join(repo, 'frontend', 'index.html'), encoding='utf-8').read()
    main_src = open(os.path.join(repo, 'backend', 'main.py'), encoding='utf-8').read()
    api_src = open(os.path.join(repo, 'backend', 'core', 'api.py'), encoding='utf-8').read()
    tr_src = open(os.path.join(repo, 'backend', 'core', 'training.py'), encoding='utf-8').read()
    pack_src = open(os.path.join(repo, 'resources', 'make_pack.py'), encoding='utf-8').read()

    from core import accounts, resources, settings, training

    # 1) 头像设置：默认游戏内，非法值回游戏内
    assert settings.DEFAULTS.get('acctAvatar') == 'game', '账号头像默认值必须是游戏内'
    assert settings.save({'acctAvatar': 'Secretary'})['acctAvatar'] == 'secretary', \
        '大小写没归一'
    assert settings.save({'acctAvatar': '看板娘'})['acctAvatar'] == 'game', \
        '写坏的值必须回 game，不能留一个界面认不出的取值'
    settings.save({'acctAvatar': 'game'})

    # 2) 账号列表把游戏内头像带出来（前端 acctAvatarUrl 要用）
    keep_dir = accounts._accounts_dir
    acc_dir = os.path.join(tmp, 'acc-avatar')
    os.makedirs(acc_dir, exist_ok=True)
    with open(os.path.join(acc_dir, 'a.json'), 'w', encoding='utf-8') as f:
        json.dump({'account': {'uid': '1', 'nickName': '甲#0001', 'avatar':
                               'https://web.hycdn.cn/arknights/game/assets/avatar/a.png',
                               'secretary': {'charId': 'char_2025_shu'}},
                   'stats': {'charCount': 1}}, f, ensure_ascii=False)
    try:
        accounts._accounts_dir = lambda: acc_dir
        rows = accounts.list_accounts()
    finally:
        accounts._accounts_dir = keep_dir
    assert rows and rows[0]['avatar'].endswith('/avatar/a.png'), rows
    assert rows[0]['secretary']['charId'] == 'char_2025_shu', rows

    # 3) 练度表：证章不进模组列、图标地址拼得对、统计口径不混
    snap = {
        'account': {'uid': '1', 'nickName': '测试博士', 'level': 120,
                    'channelName': '官服',
                    'avatar': 'https://web.hycdn.cn/arknights/game/assets/avatar/sp.png',
                    'secretary': {'charId': 'char_2025_shu'}},
        'skd': {'data': 'x'},
        'sync': {'syncedAt': '2026-11-29T00:12:30+08:00'},
        'chars': [
            {'charId': 'char_a', 'name': '甲', 'rarity': 6, 'profession': '术师',
             'subProfession': '核心术师', 'elite': 2, 'level': 90, 'potential': 5,
             'skillLevel': 7, 'favor': 200,
             'skills': [{'id': 'skcom_atk_up[2]', 'name': '攻击力强化·β型', 'mastery': 3},
                        {'id': 'skchr_a_2', 'name': '爆发', 'mastery': 0}],
             'modules': [{'id': 'uniequip_002_a', 'name': '模组甲', 'level': 3, 'kind': '模组'},
                         {'id': 'uniequip_003_a', 'name': '模组乙', 'level': 1, 'kind': '模组'},
                         {'id': 'uniequip_001_a', 'name': '甲证章', 'level': 1, 'kind': '证章'}]},
            {'charId': 'char_b', 'name': '乙', 'rarity': 4, 'profession': '医疗',
             'elite': 1, 'level': 60, 'favor': 120,
             'skills': [{'id': 'skchr_b_1', 'name': '回血', 'mastery': 1}],
             'modules': []},
        ],
    }
    keep_acc = accounts.get_account
    try:
        accounts.get_account = lambda f: snap
        v = training.view('x.json')
    finally:
        accounts.get_account = keep_acc

    st = v['stats']
    assert (st['total'], st['sixStar'], st['e2']) == (2, 1, 1), st
    assert st['mastery3'] == 1 and st['favorMax'] == 1, st
    # 证章不算模组：甲只有 2 个真模组，全账号 2 个，满级 1 个
    assert (st['moduleCount'], st['module3']) == (2, 1), st
    a = v['chars'][0]
    assert a['name'] == '甲', '默认序必须是星级优先：%r' % a['name']
    assert a['avatar'].endswith('/char/avatar/char_a.png'), a['avatar']
    # 方括号技能 id 必须转义，否则 CDN 直接 404
    assert 'char_skill/skcom_atk_up%5B2%5D.png' in a['skills'][0]['icon'], a['skills'][0]['icon']
    assert a['skills'][0]['mastery'] == 3
    # 模组：证章被滤掉、按等级降序
    assert [m['name'] for m in a['modules']] == ['模组甲', '模组乙'], a['modules']
    assert 'uniequip/uniequip_002_a.png' in a['modules'][0]['icon']
    assert v['hasToken'] is True and v['syncedAt'].startswith('2026-11-29')
    assert v['account']['avatar'].endswith('/avatar/sp.png')

    # 3.1) 公共技能：快照里是被剥掉等级后缀的裸 id（skcom_heal_up），而官方 CDN
    #      上只有 skcom_heal_up[1]/[2]/[3].png——裸 id 拼地址必 404，整格空着
    #      （2026-11-29 用户报的「部分图标丢失」）。资源包 chars[].skills 是
    #      character_table 原样 id，用它补图标，顺带把技能正式名补回来。
    snap2 = {'account': {'uid': '2', 'nickName': '丙号'},
             'chars': [{'charId': 'char_c', 'name': '丙', 'rarity': 5, 'elite': 2,
                        'level': 80,
                        'skills': [{'id': 'skcom_heal_up', 'name': 'skcom_heal_up',
                                    'mastery': 0}]}]}
    keep_ct, keep_stt = resources.char_table, resources.skill_table
    try:
        resources.char_table = lambda: {'char_c': {'name': '丙',
                                                   'skills': ['skcom_heal_up[3]']}}
        resources.skill_table = lambda: {'skcom_heal_up[3]': '治疗强化·γ型'}
        accounts.get_account = lambda f: snap2
        v2 = training.view('y.json')
    finally:
        resources.char_table, resources.skill_table = keep_ct, keep_stt
        accounts.get_account = keep_acc
    s2 = v2['chars'][0]['skills'][0]
    assert s2['id'] == 'skcom_heal_up[3]', '没按资源包补全等级后缀：%r' % s2['id']
    assert 'char_skill/skcom_heal_up%5B3%5D.png' in s2['icon'], s2['icon']
    assert s2['name'] == '治疗强化·γ型', '技能名还停在裸 id：%r' % s2['name']
    # 资源包里确实带着带后缀的技能 id（make_pack 生成、随包发布）
    _ids = [s for c in resources.char_table().values()
            for s in (c.get('skills') or []) if isinstance(s, str)]
    assert _ids, '资源包没带干员技能 id（重跑 make_pack / sync_pack）'
    assert any('[' in s for s in _ids), '资源包里没有 skcom_xxx[n] 这种带后缀的 id'
    assert "'skills': [str(s.get('skillId')" in pack_src, \
        'make_pack 没把干员技能 id 写进资源包'

    # 4) 界面与接口：tab / 面板 / 刷新按钮 / 两个接口 / 通用图标代理
    assert 'data-mod="training"' in html and 'id="mod-training"' in html, '干员练度 tab 没接上'
    assert 'id="btn-tr-refresh"' in html, '练度页缺刷新按钮'
    assert 'id="tr-search"' in html and 'id="tr-prof"' in html and 'id="tr-rar"' in html
    assert "'/api/training'" in api_src and "'/api/training/refresh'" in api_src, '练度接口没注册'
    assert "'/api/gasset/img'" in main_src, '通用图标代理路径没注册'
    assert '#mod-training' in css, '练度页样式没挂到面板上'
    assert 'function acctAvatarUrl' in js and "=== 'secretary'" in js, '头像没按设置取图'
    # 默认值钉在 js 里：设置里没这个键（老用户）时也得走游戏内头像
    assert "'game')" in js and 'acctAvatar' in js
    # 图标偶发失败要重试一次再放弃：直接 remove 会让「偶尔超时」变成「永久缺一格」
    assert 'function trImgFail' in js and 'onerror="trImgFail(this)"' in js, \
        '练度图标失败没重试，偶发断流就永久少一张'
    assert "m.get('kind') == '证章'" in tr_src, '证章没被挡在模组列外'
    assert '.tr-skill' in css and '.tr-mod' in css and '--tr-cols' in css

    # 5) 精英化 / 专精图标（2026-11-29 换的 PRTS 那套）
    #   剑形三档是本地素材（约 2~3KB，跟包走，不走 CDN）；专精是内联 SVG 三圆花,
    #   不能再退回 M1/M2/M3 文字角标——用户就是嫌那三个字母占地方。
    for _lv in (0, 1, 2):
        _p = os.path.join(repo, 'frontend', 'img', 'elite-%d.png' % _lv)
        assert os.path.isfile(_p) and os.path.getsize(_p) > 500, '缺精英化图标素材：%s' % _p
    assert 'function eliteIco' in js and 'const ELITE_COLOR' in js, '精英化图标生成函数没了'
    assert 'function masteryIco' in js and 'TR_MK_DOT' in js, '专精花没了'
    assert 'TR_MARK' not in js, '专精还留着 M1/M2/M3 文字角标'
    for _lv in (0, 1, 2):
        assert 'url(img/elite-%d.png)' % _lv in css, 'E%d 剑形没挂到样式上' % _lv
    assert '-webkit-mask-image' in css, 'Chromium 还要 -webkit-mask-image'
    assert '.tr-mk .on' in css and '.tr-mk .off' in css, '专精点亮/未点亮没分色'
    # 头像角标必须压过 .tr-avimg img 的 z-index，否则只露出外面那一角（本次踩过）
    assert '.tr-tier {' in css and 'z-index: 3' in css, '精英角标会被头像图盖住'

    # 6) 半透明薄荷：--mint 是十六进制，套进 rgba() 是非法值（分页高亮曾经因此失效）
    assert '--mint-rgb' in css and '--mint-rgb' in themes, '缺 --mint-rgb 三元组'
    assert 'rgba(var(--mint),' not in css, '还有非法的 rgba(var(--mint)) 写法'
    assert '.gs-page-btn.active' in css and 'rgba(var(--mint-rgb)' in css


def check_event_ur(tmp):
    """B100 未许之地复刻（UR）导航 + DS 结束态收尾（2026-12-16）

    用户 2026-12-16：「最新活动已经结束了，最新活动为未许之地复刻」，
    要普通关 / EX 关 / 活动奖励 / 活动商店四套导航。真机（5554）逐项点过：

      · 入口：终端页左下横幅「<未许之地>活动已开放」（主页右下「作战结束时间
        2026/12/26 03:59」，商店页「关闭时间 2026/12/30 03:59」）；
      · 活动主页五个节点：平流层售楼处（商店）、浮空舱检修单（任务奖励）、
        逃离哥伦比亚（EX 图）、天空生活展会（普通图）、情报凭证（里程碑）；
      · 资源包 act47side 已有 17 关（UR-1~8 / UR-EX-1~8 / UR-TR-1 / UR-ST-1~3），
        复刻沿用原活动 id，不加 RERUN_ACTS 会被按原版时间排到十几条之外。
    """
    _reset_config(tmp)
    import datetime

    from core import eventnav, resources, skills

    ent = eventnav.ENTRIES.get('UR') or {}
    # ---- ① 条目与取值 ----
    assert ent, '缺 UR（未许之地）活动导航配置'
    assert ent.get('name') == '未许之地', ent.get('name')
    assert ent.get('until') == '2026-12-26', ent.get('until')
    assert ent.get('reprint') is True, 'UR 是复刻活动（前端挂「复刻」、助手先问去年打过吗）'
    assert not ent.get('closed'), 'UR 正在开，不能标 closed'
    assert set(ent.get('zones') or {}) == {'base', 'ex'}, ent.get('zones')
    assert set(ent.get('tools') or {}) == {'shop', 'reward'}, ent.get('tools')
    assert not ent.get('claim'), '奖励页没有一键领取，不能瞎写 claim'
    assert not ent.get('map'), '两张图右下都有同名切换按钮，不能写 map 锚'

    # ---- ② 模板齐全 + roi/tap 对得上 ----
    from PIL import Image as _I
    specs = ([('entry', ent['entry'])] + list(ent['zones'].items())
             + list(ent['tools'].items()))
    for nm, spec in specs:
        p = eventnav._tpl_path(spec['tpl'])
        assert p and os.path.isfile(p), ('缺模板', nm, spec)
        cx = spec['roi'][0] + spec['roi'][2] / 2.0
        cy = spec['roi'][1] + spec['roi'][3] / 2.0
        assert abs(cx - spec['tap'][0]) <= 6 and abs(cy - spec['tap'][1]) <= 6, \
            ('roi 与 tap 对不上', nm, spec)
        iw, ih = _I.open(p).size
        assert abs(spec['roi'][2] * 1.5 - iw) <= 4, ('roi 宽与模板不符', nm, spec, iw)
        assert abs(spec['roi'][3] * 1.5 - ih) <= 4, ('roi 高与模板不符', nm, spec, ih)

    # ---- ③ 指代 / 有效期 / 资源 ----
    assert eventnav.has('UR-EX-1') and eventnav.has('UR-1')
    assert not eventnav.is_expired('UR', datetime.date(2026, 12, 26))
    assert eventnav.is_expired('UR', datetime.date(2026, 12, 27))
    assert eventnav.match_name('未许之地') == 'UR-1'
    assert eventnav.match_name('未许之地复刻') == 'UR-1'
    assert eventnav.match_name('最新活动') == 'UR-1'
    assert skills.norm_stage('最新活动')[0] == 'UR-1'
    assert eventnav.active()[0]['prefix'] == 'UR', eventnav.active()
    assert eventnav.active()[0].get('reprint') is True
    # DS 已被 UR 顶下去：结束态只留商店 / 奖励
    ds = eventnav.ENTRIES['DS']
    assert ds.get('closed') and not ds.get('zones') and ds.get('until') == '2026-12-23'
    ok, why = eventnav.run(None, 'DS-1')
    assert not ok and '结束' in why, why

    # ---- ④ 快捷栏：RERUN_ACTS 顶到最前 + 复刻标记 ----
    assert resources.RERUN_ACTS.get('act47side') == 'UR', resources.RERUN_ACTS
    assert 'act46side' not in resources.RERUN_ACTS, 'OS 已结束，别再把 OS 顶前面'
    acts = resources.activity_list(40)
    assert acts and acts[0].get('prefix') == 'UR', acts[:3]
    assert acts[0].get('id') == 'act47side' and acts[0].get('reprint') is True, acts[0]
    assert acts[0].get('count') == 17, ('UR 关数', acts[0])
    assert not any(r.get('reprint') and r.get('prefix') != 'UR' for r in acts[:3]), \
        '复刻标记只给当下这一期（UR），否则会顶占快捷栏'



def check_event_reprint_rule(tmp):
    """B101 复刻活动「去年打过 / 没打过」排单口径（2026-12-17 用户口径）

    用户 2026-12-17 截图反馈：助手以为打过只需要打 UR-EX-8 的突袭，实际——
      · 打过：UR-1~UR-8 普通 + UR-EX-1~UR-EX-7 普通 + UR-EX-8 普通+突袭；
      · 没打过：UR-1、UR-TR-1、UR-2~8 + UR-EX-1~UR-EX-8 普通+突袭。
    旧口径「打过 → 只补最后一关 EX 的突袭」作废（2026-12-10 那条只有后半句
    「EX-8 补突袭」对，普通关和 EX 普通全被误删了）。
    """
    _reset_config(tmp)
    from core import skills

    log = []
    # ---- ① 没打过（默认 / 新活动）：普通关含 TR 教学关，EX 全部普通+突袭 ----
    segs, title = skills._sweep_segments('UR', log.append)
    assert title.startswith('未许之地'), title
    assert [(s['name'], s['variant'], s['codes']) for s in segs] == [
        ('普通关', 'normal',
         ['UR-1', 'UR-TR-1', 'UR-2', 'UR-3', 'UR-4', 'UR-5', 'UR-6', 'UR-7',
          'UR-8']),
        ('EX 关·普通+突袭', 'both',
         ['UR-EX-%d' % i for i in range(1, 9)])], segs

    # ---- ② 去年打过：普通照打（不含 TR）+ EX 全部普通 + UR-EX-8 普通+突袭 ----
    log2 = []
    segs2, _ = skills._sweep_segments('UR', log2.append, reprint_done=True)
    assert [(s['name'], s['variant'], s['codes']) for s in segs2] == [
        ('普通关', 'normal', ['UR-%d' % i for i in range(1, 9)]),
        ('EX 关', 'normal', ['UR-EX-%d' % i for i in range(1, 8)]),
        ('EX 关·末关普通+突袭', 'both', ['UR-EX-8'])], segs2
    assert any('去年打过' in x and 'UR-EX-8' in x for x in log2), log2
    assert all('UR-TR-1' not in c for s in segs2 for c in s['codes']), segs2

    # ---- ③ 打过 + 用户明说只要普通：最后一关的突袭也不补 ----
    segs3, _ = skills._sweep_segments('UR', lambda *_: None,
                                      reprint_done=True, raid='normal')
    assert [(s['variant'], s['codes'][0], len(s['codes'])) for s in segs3] == [
        ('normal', 'UR-1', 8), ('normal', 'UR-EX-1', 8)], segs3

    # ---- ④ 打过 + 只挑 EX 段：仍只补最后一关突袭 ----
    segs4, _ = skills._sweep_segments('UR', lambda *_: None,
                                      reprint_done=True, tiers=['ex'])
    assert [(s['name'], s['variant'], s['codes']) for s in segs4] == [
        ('EX 关', 'normal', ['UR-EX-%d' % i for i in range(1, 8)]),
        ('EX 关·末关普通+突袭', 'both', ['UR-EX-8'])], segs4

    # ---- ⑤ 助手提示词 / 前端文案同步（旧口径「只补最后一关 EX 突袭」清干净）----
    base = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    agent_src = open(os.path.join(base, 'backend', 'core', 'agent.py'),
                     encoding='utf-8').read()
    assert '只补最后一关' not in agent_src and '只补 **最后一关' not in agent_src
    assert '只补 **EX-8 的突袭**' not in agent_src
    assert 'UR-1、UR-TR-1、UR-2~8' in agent_src, '没写清没打过要含 TR-1'
    assert 'UR-EX-8 普通+突袭' in agent_src, '没写清打过要打 UR-EX-8 普通+突袭'
    js = open(os.path.join(base, 'frontend', 'app.js'),
              encoding='utf-8').read()
    assert '只补 UR-EX-8 的突袭' not in js, '前端空态还写着旧口径'
    assert 'UR-TR-1' in js and 'UR-EX-8' in js, '前端空态没把两种口径写清'


def check_retry_and_all_progress(tmp):
    """B102 翻车只重挂翻车分区 + 所有任务都有进度节点（2026-12-17）

    用户截图反馈两件事：
      ① UR-7 翻车后脚本没换作业重挂 UR-7，反而重新导航去 EX 区挂 EX 了；
      ② 右栏「任务进度」链路图时有时没有——他要所有任务都有进度。
    钉住：
      · ``_run_tail`` 第一段链报错就停，绝不接着导航去下一个分区；
      · ``_retry_failed`` 首段也按它自己的分区导航，且这一段又报错就停，
        不往下一个分区跑；
      · tasks 命名空间 / step_factory / mirror 合并在多账号与多开下都生效；
      · finish 正常收尾不留转圈的 run 节点；一个节点都没有也补一条兜底；
      · 各任务入口（刷新练度 / 抽卡同步 / 签到 / 一键长草 / 多账号 /
        助手建号）都有打点；前端轮询任何任务都会挂进右栏链路图。
    """
    _reset_config(tmp)
    sys.path.insert(0, os.path.join(REPO, 'backend'))
    from core import maaplan, maaplan as _mp, tasks, skills
    import time as _t

    # ---- ① 首轮分段：第一段翻车就停手，不许再去导航 EX 区 ----
    class FlakyEng:
        def __init__(self):
            self.appended, self.chains = [], []

        def append(self, typ, params):
            self.appended.append((typ, params))
            self.chains.append({'chain': typ, 'ok': False,
                                'why': '不是三星（漏怪）'})

        def start(self):
            return True

    rows = [{'stage_name': 'UR-7', 'filename': 'UR-7_1.json',
             'is_raid': False},
            {'stage_name': 'UR-EX-1', 'filename': 'UR-EX-1_1.json',
             'is_raid': False}]
    spec = {'copilotList': rows}
    naved, left = [], []
    old = (maaplan._navigate, maaplan._leave_result, maaplan._wait_run,
           maaplan._copilot_params)
    maaplan._navigate = lambda c, st, log, client=None, strict=False, **kw: (
        naved.append(st) or (True, 'ok'))
    maaplan._leave_result = lambda c, sp, st, log: (left.append(st) or True)
    maaplan._wait_run = lambda eng, total, log, state: True
    maaplan._copilot_params = lambda rs, sp: {'copilot_list': rs}
    try:
        eng = FlakyEng()
        state0 = {}
        talk = []
        ok = maaplan._run_tail(
            eng, [('Copilot', maaplan._copilot_params(rows, spec))],
            spec, state0, talk.append, {'adb_path': 'x', 'address': 'y'},
            'dir', _t.time() + 3600, can_reuse_nav=True)
        assert ok, '段循环提前停了，返回值不该是 False'
        assert len(eng.appended) == 1, ('UR-7 翻车后还去挂了 EX 段', eng.appended)
        assert 'UR-EX-1' not in naved, ('不该导航去 EX 区', naved)
        assert state0.get('seg_aborted') is True, state0
        assert any('后面的段先不跑' in x for x in talk), talk

        # ---- ② 换作业重挂：首段也导航到翻车关自己的分区，且又失败就停 ----
        naved.clear()
        left.clear()
        state = {
            'stage': 'UR-7',
            'results': [{'stage': 'UR-7', 'ok': False, 'why': '不是三星',
                         'at': 0, 'cid': 1}],
            'tried': {'UR-7@normal': 1, 'UR-EX-1@normal': 2},
            'by_file': {}, 'cid_of': {}, 'last_log': 0,
        }
        spec2 = {
            'copilotList': [
                {'filename': 'UR-7_1.json', 'stage_name': 'UR-7'},
                {'filename': 'UR-EX-1_2.json', 'stage_name': 'UR-EX-1'}],
            'retry': {'maxRounds': 1,
                      'pool': {'UR-7@normal': [1, 11],
                               'UR-EX-1@normal': [2, 22]}},
        }
        new_rows = [{'stage_name': 'UR-7', 'filename': 'UR-7_11.json',
                     'is_raid': False},
                    {'stage_name': 'UR-EX-1',
                     'filename': 'UR-EX-1_22.json', 'is_raid': False}]
        old_prep = maaplan.prepare_copilot
        old_conn = maaplan._nav_step
        nav_calls = []

        def fake_nav(st, conn, stage, log, **kw):
            nav_calls.append(stage)
            return True, 'ok'

        maaplan.prepare_copilot = lambda ops, d, **k: new_rows
        maaplan._nav_step = fake_nav
        try:
            eng2 = FlakyEng()
            logs = []
            maaplan._retry_failed(eng2, spec2, state, logs.append, tmp,
                                  _t.time() + 600, conn={'adb_path': 'x'})
            # 第一段（UR-7）重挂前要导航到 UR-7 所在分区，而不是停在 EX 地图
            assert nav_calls and nav_calls[0] == 'UR-7', \
                ('重挂首段没导航回 UR-7 分区', nav_calls)
            assert 'UR-EX-1' not in nav_calls, \
                ('UR-7 又失败后还往 EX 分区跑', nav_calls)
            assert len(eng2.appended) == 1, eng2.appended
            assert any('后面的段先不跑' in x for x in logs), logs
        finally:
            maaplan.prepare_copilot = old_prep
            maaplan._nav_step = old_conn
    finally:
        (maaplan._navigate, maaplan._leave_result, maaplan._wait_run,
         maaplan._copilot_params) = old

    # ---- ③ 链路节点：命名空间 / step_factory 捕获 / 镜像合并 ----
    tid = tasks.create('进度测试')
    try:
        assert (tasks.get(tid) or {}).get('steps') == []
        with tasks.namespace('acct:a.json', '[A号] '):
            fac = tasks.step_factory(tid)
            tasks.step(tid, 'plan', '排计划', 'run')
            fac('st:UR-7:normal', 'UR-7', 'ok', '打完')
            with tasks.namespace('sub', '·'):
                tasks.step(tid, 'x', '嵌套', 'ok')
        tasks.step(tid, 'g', '外面', 'ok')
        by_key = {x['key']: x for x in tasks.get(tid)['steps']}
        assert 'acct:a.json/plan' in by_key, by_key
        assert by_key['acct:a.json/plan']['label'] == '[A号] 排计划', by_key
        # step_factory 在创建时把命名空间记死，别的线程照样带前缀
        assert 'acct:a.json/st:UR-7:normal' in by_key, by_key
        assert 'acct:a.json/sub/x' in by_key, by_key
        assert by_key['acct:a.json/sub/x']['label'].startswith('[A号] '), by_key
        assert 'g' in by_key, by_key
        tasks.finish(tid, result={})
        st = {x['key']: x['status'] for x in tasks.get(tid)['steps']}
        assert all(v != 'run' for v in st.values()), st
    finally:
        pass

    # ---- ④ finish 收尾：正常不给转圈 / 失败染红并中断更早的 / 空任务兜底 ----
    t2 = tasks.create('收尾测试')
    tasks.step(t2, 'a', '第一步', 'run')
    tasks.step(t2, 'b', '第二步', 'run')
    tasks.finish(t2, result={'ok': True})
    st2 = {x['key']: x['status'] for x in tasks.get(t2)['steps']}
    assert st2 == {'a': 'ok', 'b': 'ok'}, st2

    t3 = tasks.create('失败测试')
    tasks.step(t3, 'a', '第一步', 'run')
    tasks.step(t3, 'b', '第二步', 'run')
    tasks.finish(t3, error='RuntimeError: 炸了')
    by3 = {x['key']: x for x in tasks.get(t3)['steps']}
    assert by3['b']['status'] == 'fail' and '炸了' in by3['b']['detail'], by3
    assert by3['a']['status'] == 'skip', by3

    t4 = tasks.create('空任务')
    tasks.finish(t4, result={'ok': True})
    assert tasks.get(t4)['steps'][0]['key'] == 'task', tasks.get(t4)['steps']
    t5 = tasks.create('空失败任务')
    tasks.finish(t5, error='ValueError: 没跑起来')
    n5 = tasks.get(t5)['steps'][0]
    assert n5['key'] == 'task' and n5['status'] == 'fail', n5
    assert '没跑起来' in n5['detail'], n5

    # ---- ⑤ 多开子进程节点镜像合并进父任务 ----
    tp = tasks.create('父任务')
    tc = tasks.create('子任务')
    mp = os.path.join(tmp, 'mirror-%s.steps' % tp)
    try:
        tasks.set_mirror(tc, mp)
        with tasks.namespace('acct:child.json', '[子号] '):
            tasks.step(tc, 'acct', '开跑', 'run')
            tasks.step(tc, 'acct', None, 'ok', '跑了 3 步')
        n = tasks.mirror_steps(mp, tp)
        assert n >= 1, n
        byp = {x['key']: x for x in tasks.get(tp)['steps']}
        assert 'acct:child.json/acct' in byp, byp
        assert byp['acct:child.json/acct']['status'] == 'ok', byp
        assert byp['acct:child.json/acct']['label'].startswith('[子号] '), byp
        tasks.finish(tp, result={})
        tasks.finish(tc, result={})
    except Exception:
        raise

    # ---- ⑥ 每个 skill 至少一个 sk: 节点（哪怕内部没有细节点）----
    ts = tasks.create('技能节点测试')
    skills.SKILLS['_b102'] = ('测试技能：打个招呼',
                              lambda p, l, tid=None: {'ok': True})
    try:
        r = skills._call_skill('_b102', {}, lambda *_: None, ts)
        assert r.get('ok') is True, r
        bys = {x['key']: x for x in tasks.get(ts)['steps']}
        assert 'sk:_b102' in bys and bys['sk:_b102']['status'] == 'ok', bys
    finally:
        skills.SKILLS.pop('_b102', None)
        tasks.finish(ts, result={})

    # ---- ⑦ 各任务入口 / 多开接线都有打点（源码钉住，防以后新入口忘打）----
    def src_of(*parts):
        return open(os.path.join(REPO, *parts), encoding='utf-8').read()

    checks = [
        (('backend', 'core', 'skills.py'), ("skey = 'sk:%s' % name",
                                            "tasks.step(tid2, 'batch'",
                                            "tasks.step(tid, 'acct'",
                                            "tasks.step(tid, 'skill'")),
        (('backend', 'core', 'maaplan.py'), ("tasks.step(tid, 'run_plan'",
                                             "tasks.step(tid, 'apply'",
                                             "tasks.step(tid, 'tool:connect'",
                                             "tasks.step(tid, 'tool:run'")),
        (('backend', 'core', 'maa.py'), ("'maa:apply'",
                                         "tasks.step(tid, 'maa:write'")),
        (('backend', 'core', 'accounts.py'), ("tasks.step(tid, 'refresh'",)),
        (('backend', 'core', 'updater.py'), ("tasks.step(tid, skey",
                                             "tasks.step(tid, rkey")),
        (('backend', 'core', 'gacha.py'), ("tasks.step(tid, 'gacha'",)),
        (('backend', 'core', 'signin.py'), ("tasks.step(tid, 'signin'",)),
        (('backend', 'core', 'daily.py'), ("tasks.step(tid, 'daily'",)),
        (('backend', 'core', 'multiacct.py'), ("tasks.step(tid, 'mapply'",
                                               "tasks.step(tid, 'mrun'")),
        (('backend', 'core', 'agent.py'), ("tasks.step(tid, 'tool:apply'",
                                          "tasks.step(tid, 'build'")),
        (('backend', 'core', 'api.py'), ("tasks.step(tid, 'multi'",)),
        (('backend', 'core', 'multiproc.py'), ("'mirror': stepsp",
                                               "tasks.mirror_steps(path, tid)")),
        (('backend', 'core', 'skillworker.py'), ("tasks.set_mirror(wtid",
                                                 "payload.get('mirror')")),
        (('frontend', 'app.js'), ("sideTaskWatch(tid);",
                                  "const steps = (t) => {")),
    ]
    for parts, needles in checks:
        src = src_of(*parts)
        for nd in needles:
            assert nd in src, (parts, nd)


def check_char_blacklist_filter(tmp):
    """B103 干员黑名单真正过滤作业（2026-12-24）

    群友反馈：把煌加进干员黑名单后搜 14-2，单煌的 v1 老作业 maa://36651
    还在结果里；点进详情因为黑名单把煌那行隐藏掉，显示成「无干员信息」。
    根因不是 v1 解析失败（opers 仍是 [{name, skill}]，detail_opers 能正常
    给出默认练度），而是干员黑名单只在显示层藏名字、后端 _unban 没滤作业。
    钉住：
      · 整名拉黑：要求该干员的作业从 fetch_ops / _unban 出口消失（含 v1
        无 requirements 的单煌作业），但 groups「任一即可」还有别人时保留；
      · 只拉黑某技能：只滤要求该技能号的作业，没写技能按 1 技能算；
      · detail_opers 对 v1 作业仍能给出干员 + implied 默认练度（不是解析坏了）；
      · 前端：黑名单关闭时重搜；详情全被隐藏时给「已在黑名单中隐藏」，不再说无干员信息。
    """
    from core import copilot, settings
    _reset_config(tmp)

    v1 = {
        'minimum_required': 'v4.0.0',
        'stage_name': 'tough_14-01',
        'actions': [{'type': 'Deploy', 'name': '煌', 'location': [9, 5],
                     'direction': 'Up'}],
        'doc': {'title': '第十四章 慈悲灯塔 - 14-2（磨难） - 作战对策会议'},
        'groups': [],
        'opers': [{'name': '煌', 'skill': 2, 'skill_usage': 0}],
    }
    ops = copilot.detail_opers(v1)
    assert len(ops) == 1 and ops[0]['name'] == '煌', ops
    assert ops[0]['req'].get('implied') is True, ops[0]['req']

    fake = [
        {'meta': {'id': 36651, 'uploader_id': '7661'}, 'content': v1},
        {'meta': {'id': 1, 'uploader_id': '1'}, 'content': {
            'stage_name': 'tough_14-01', 'groups': [],
            'opers': [{'name': '银灰', 'skill': 3}]}},
        {'meta': {'id': 2, 'uploader_id': '2'}, 'content': {
            'stage_name': 'tough_14-01', 'groups': [],
            'opers': [{'name': '煌', 'skill': 1}, {'name': '银灰', 'skill': 3}]}},
        {'meta': {'id': 3, 'uploader_id': '3'}, 'content': {
            'stage_name': 'tough_14-01', 'groups': [
                {'name': '二选一', 'opers': [{'name': '煌', 'skill': 2},
                                             {'name': '史尔特尔', 'skill': 3}]}],
            'opers': []}},
        {'meta': {'id': 4, 'uploader_id': '4'}, 'content': {
            'stage_name': 'tough_14-01', 'groups': [
                {'name': '单煌组', 'opers': [{'name': '煌', 'skill': 2}]}],
            'opers': []}},
    ]
    orig = copilot._fetch_ops_raw
    copilot._fetch_ops_raw = lambda stage, pages=2, min_rating=0, force=False: list(fake)
    try:
        stage = {'stageId': 'tough_14-01', 'code': '14-2'}
        ids = lambda: [i['meta']['id'] for i in copilot.fetch_ops(stage)]
        assert ids() == [36651, 1, 2, 3, 4], ids()

        settings.save({'charBlacklist': [{'name': '煌', 'skills': []}]})
        assert ids() == [1, 3], ids()          # 单煌/含煌/全煌组都滤掉

        settings.save({'charBlacklist': [{'name': '煌', 'skills': [1]}]})
        assert ids() == [36651, 1, 3, 4], ids()  # 只滤要求一技能的

        settings.save({'charBlacklist': [{'name': '煌', 'skills': [2]}]})
        assert ids() == [1, 2, 3], ids()        # 36651 要求 2 技能被滤

        settings.save({'charBlacklist': [{'name': '煌', 'skills': [1, 2]}]})
        assert ids() == [1, 3], ids()

        # 没写技能号按 1 技能算（与前端 operHidden 一致）
        settings.save({'charBlacklist': [{'name': '煌', 'skills': [1]}]})
        z = {'meta': {'id': 9, 'uploader_id': '9'},
             'content': {'stage_name': 's', 'opers': [{'name': '煌'}]}}
        assert copilot._unban([z]) == [], '没写 skill 应按 1 技能命中'
    finally:
        copilot._fetch_ops_raw = orig
        settings.save({'charBlacklist': []})

    js = open(os.path.join(REPO, 'frontend', 'app.js'), encoding='utf-8').read()
    assert '需要该干员的作业不再出现在搜索结果里' in js
    assert '干员信息已在黑名单中隐藏' in js
    assert "if (dirty && S.result && $('#search-input').value.trim()) doSearch();" in js
    py = open(os.path.join(REPO, 'backend', 'core', 'copilot.py'),
              encoding='utf-8').read()
    assert '_content_char_banned' in py

if __name__ == '__main__':
    sys.exit(main())