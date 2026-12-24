# -*- coding: utf-8 -*-
"""账号配置：读取 config/*.json 账号文件、内置 token 同步"""
from __future__ import annotations

import base64
import io
import json
import os
import threading

from . import settings, tasks, updater
from . import atomicio, paradox, progress

ELITE_CN = {0: '精零', 1: '精一', 2: '精二'}


def _accounts_dir():
    return settings.accounts_dir()


def _load(path):
    """读账号 json；读不了或不是 dict（顶层数组/字符串等）一律返回 None

    config/ 明示可手动放文件，`or {}` 式兜底挡不住「合法 JSON 的其他
    形态」——数组形的 snap.get 会让 list_accounts 整体崩掉、应用不可用（#57）
    """
    try:
        with io.open(path, encoding='utf-8') as f:
            snap = json.load(f)
        return snap if isinstance(snap, dict) else None
    except Exception:
        return None


def _dict(v):
    """取子段：不是 dict（字符串/数组/null）一律当空对象，别让 `or {}` 骗过去"""
    return v if isinstance(v, dict) else {}


def list_accounts():
    out = []
    d = _accounts_dir()
    if not os.path.isdir(d):
        return out
    for name in sorted(os.listdir(d)):
        if not name.endswith('.json') or name.startswith(('_', '作业站')):
            continue
        if name in updater.NON_ACCOUNT_JSON:      # 同层的全局文件，不是账号
            continue
        snap = _load(os.path.join(d, name))
        # account 段必须真的是对象：config/ 下还有我们自己的全局文件
        # （train-plan.json 的 account 是**文件名字符串**），`or {}` 挡不住
        # 字符串，.get 直接把整个账号列表炸掉——所有 skill 一起挂
        # （2026-11-19 01:24 用户实测：培养暂停落盘 train-plan.json 之后，
        # 连「开始唤醒」「自动战斗」都报 'str' object has no attribute 'get'）
        a = snap.get('account') if snap else None
        if not isinstance(a, dict) or not a.get('uid'):
            continue
        s = snap.get('stats')
        s = s if isinstance(s, dict) else {}
        out.append({
            'file': name,
            'uid': str(a.get('uid')),
            'game': a.get('game') or 'arknights',   # 终末地账号没有练度段，界面要分开渲染
            'nickName': a.get('nickName') or name,
            'alias': a.get('alias') or '',
            'channelName': a.get('channelName') or '',
            'roleId': a.get('roleId') or '',
            'serverId': a.get('serverId') or '',   # 终末地签到要 gameId_roleId_serverId 三件套
            'level': a.get('level'),
            # 有没有可用的森空岛 token：抽卡统计/签到都要它，MAA 导入的账号没有
            'hasToken': bool(_dict(snap.get('skd')).get('data')),
            'secretary': a.get('secretary') or {},
            # 游戏内头像（森空岛 player/info 的 status.avatar.url，官方 CDN 直链）。
            # 设置里选「游戏内」时界面用它；拿不到（MAA 导入的号）就退首字。
            'avatar': a.get('avatar') or '',
            'maaProfile': _dict(snap.get('maa')).get('profile') or '',
            # MAA 切号名：官服是手机号掩码（181****5505），B 服是游戏内用户名。
            # 存下来就不用每次挂机都问一遍——这是唯一必须问用户的字段，
            # 猜错的表现是切号死循环（MAA 找不到账号名，重试到超时）。
            'maaAccountName': _dict(snap.get('maa')).get('accountName') or '',
            # 切号名的来源：manual=用户手填过（以他为准）/ profile=跟着配置文件走
            # （读那份档案 StartUp 的 AccountName）。规则在 acctbind.py。
            'maaAccountNameFrom': _dict(snap.get('maa')).get('accountNameFrom') or '',
            'maaDir': _dict(snap.get('maa')).get('dir') or '',
            # 这个号钉在哪台模拟器（emulator-5556）：多开时靠它分流，不靠
            # 聊天里临时点名——助手忘一次就会串到隔壁那台（2026-11-23 用户报）
            'maaAdbAddress': _dict(snap.get('maa')).get('adbAddress') or '',
            'syncedAt': _dict(snap.get('sync')).get('syncedAt'),
            # 关卡进度摘要（主线还差几关、活动几个区、剿灭几张没满）；
            # 明细在 account_detail 里，列表页只放这几个数字
            'progress': progress.summary(snap.get('progress')),
            'stats': {
                'charCount': s.get('charCount'),
                'charTotal': s.get('charTotal'),
                'missingCount': s.get('missingCount'),
                'sixStarCount': s.get('sixStarCount'),
                'sixStarTotal': s.get('sixStarTotal'),
                'e2Count': s.get('e2Count'),
                'mastery3Count': s.get('mastery3Count'),
                'moduleCount': s.get('moduleCount'),
                'byRarity': s.get('byRarity') or {},
            },
        })
    # 排序：settings.accountOrder（长按拖动保存的手动序）里的按其顺序在前，
    # 没排过的按默认序（干员数降序、昵称）跟在后面；排序列表里的幽灵文件名忽略
    order = {f: i for i, f in enumerate(settings.load().get('accountOrder') or [])}
    out.sort(key=lambda r: (order.get(r['file'], 1 << 30),
                            -(r['stats']['charCount'] or 0), r['nickName']))
    return out


def get_account(file: str) -> dict:
    path = os.path.join(_accounts_dir(), os.path.basename(file))
    if not os.path.isfile(path):
        raise FileNotFoundError('账号文件不存在：%s' % file)
    snap = _load(path)
    if not snap:
        # 文件在但读不了（坏 JSON/非对象形）：跟「不存在」分开说，
        # 不然用户被误导去重新添加账号（#61）
        raise ValueError('账号文件读不了（可能损坏）：%s' % file)
    return snap


def account_detail(file: str) -> dict:
    snap = get_account(file)
    a, s = snap.get('account') or {}, snap.get('stats') or {}
    chars = []
    for c in snap.get('chars') or []:
        chars.append({
            'charId': c.get('charId'),
            'name': c.get('name'),
            'rarity': c.get('rarity'),
            'profession': c.get('profession'),
            'subProfession': c.get('subProfession'),
            'elite': c.get('elite'),
            'level': c.get('level'),
            'potential': c.get('potential'),
            'skillLevel': c.get('skillLevel'),
            'mastery': max([int(x.get('mastery') or 0) for x in (c.get('skills') or [])] or [0]),
            'modules': len(c.get('modules') or []),
            'favor': c.get('favor'),
        })
    chars.sort(key=lambda r: (-(r['rarity'] or 0), -(r['elite'] or 0), -(r['level'] or 0), r['name'] or ''))
    return {
        'file': file,
        'account': a,
        'game': a.get('game') or 'arknights',
        'hasToken': bool((snap.get('skd') or {}).get('data')),
        'stats': s,
        'preferAlgo': snap.get('preferAlgo') or 'rating',
        'missing': snap.get('missing') or [],
        'chars': chars,
        'maa': snap.get('maa') or {},
        'sync': snap.get('sync') or {},
        'paradox': paradox.plan(snap)['stats'],
        # 完整关卡进度（主线明细、活动 zone、剿灭每张图）：给「还差哪几关」
        # 这类界面和后面的助手工具用
        'progress': snap.get('progress') or {},
    }


def save_account(file: str, snap: dict) -> None:
    """把整份账号快照写回磁盘（原子替换，锁内串行）"""
    settings.ensure_dirs()
    path = os.path.join(_accounts_dir(), os.path.basename(file))
    atomicio.dump_json(path, snap)


def update(file: str, mutator) -> dict:
    """锁内读-改-写：跨函数/跨模块的多步账号更新走这里（#47）

    HTTP 请求线程、后台同步线程会并发写同一批账号文件，先 load 改完再
    save_account 的两段式在没有锁时会丢后写方；这个入口把「读→mutator→写」
    整段圈进 atomicio.lock()。返回落盘后的快照。
    """
    settings.ensure_dirs()
    path = os.path.join(_accounts_dir(), os.path.basename(file))
    with atomicio.lock():
        snap = _load(path)
        if not snap:
            raise FileNotFoundError(file)
        mutator(snap)
        atomicio.dump_json(path, snap)
        return snap


def save_maa_meta(file: str, patch: dict) -> dict:
    """把 MAA 配置名等用户字段写回账号 json"""
    settings.ensure_dirs()
    path = os.path.join(_accounts_dir(), os.path.basename(file))
    with atomicio.lock():
        snap = _load(path)
        if not snap:
            raise FileNotFoundError(file)
        maa = snap.setdefault('maa', {})
        for k, v in (patch or {}).items():
            maa[k] = v
        atomicio.dump_json(path, snap)
    return maa


def save_pref(file: str, patch: dict) -> dict:
    """把用户偏好字段（如推荐算法 preferAlgo）合并写回账号 json 顶层"""
    settings.ensure_dirs()
    path = os.path.join(_accounts_dir(), os.path.basename(file))
    with atomicio.lock():
        snap = _load(path)
        if not snap:
            raise FileNotFoundError(file)
        for k, v in (patch or {}).items():
            snap[k] = v
        atomicio.dump_json(path, snap)
        out = {k: snap.get(k) for k in (patch or {})}
    return out


# ---------------------------------------------------------------- token 存储
# R4/R5：token 密文随各账号 json 的 skd 段存放（{alias, addedAt, data}，
# data = base64(DPAPI(token))，与该账号绑定的 maa.dir 同处一个文件），
# 密钥绑定本机 + 当前 Windows 用户，拷到别的电脑无法解密。
# 旧版全局 config/tokens.json 只读兜底，不再写入；密文格式与迁移说明见
# docs/config.md。

from . import vault  # noqa: E402


def _migrate_txt_if_any():
    """旧版明文 tokens.txt（现落 config/ 本层）→ 加密 tokens.json

    先写 tokens.json 成功、再把原 txt 改名 .bak——中途任何一步失败，
    原数据都还在；txt 读不了（编码坏等）则改名 .broken 留证并报错。
    """
    txt = os.path.join(settings.CONFIG_DIR, 'tokens.txt')
    path = settings.tokens_file()
    if not os.path.isfile(txt) or os.path.isfile(path):
        return
    try:
        items = [{'alias': alias or '', 'token': token}
                 for alias, token, _out, _line in updater.parse_tokens_file(txt)
                 if token]
    except Exception:
        os.replace(txt, txt + '.broken')
        raise ValueError('旧 tokens.txt 读取失败（编码损坏？），已改名为 %s，'
                         '请手动检查。' % os.path.basename(txt + '.broken'))
    _save_tokens(items)
    os.replace(txt, txt + '.bak')


def _save_tokens(items: list):
    """逐条加密落盘：文件里能看到有几条、备注是什么，token 本身是密文。

    新布局下只在 tokens.txt 迁移时写 config/tokens.json（迁移产物），
    平时不再有别的写它的地方。
    """
    path = settings.tokens_file()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    env = {
        'version': 2,
        'cipher': 'dpapi',
        'note': 'Windows DPAPI(CurrentUser) 逐条加密：仅本机当前 Windows 用户可解，拷到别的电脑无效。',
        'tokens': [
            {
                'alias': (e.get('alias') or '').strip(),
                'addedAt': e.get('addedAt') or '',
                'data': base64.b64encode(
                    vault.protect((e.get('token') or '').strip().encode('utf-8'))
                ).decode('ascii'),
            }
            for e in items if (e.get('token') or '').strip()
        ],
    }
    tmp = path + '.tmp'
    with io.open(tmp, 'w', encoding='utf-8') as f:
        json.dump(env, f, ensure_ascii=False, indent=2)
        f.write('\n')
    os.replace(tmp, path)


def load_tokens() -> list:
    """读出 token 条目 [{"alias","token","addedAt","data"}]。

    来源 = 各账号 json 的 skd 段 ∪ 旧版 config/tokens.json 兜底，
    按明文 token 去重（账号文件优先）。单条解不开只跳过并把受影响的
    文件记进 TOKENS_WARNINGS，不让整库失败——密文绑定本机当前用户，
    换电脑后旧条目解不开是常态，不能拖死其他账号的同步。
    """
    global TOKENS_WARNINGS
    items, seen, warns = [], set(), []

    def add(alias, token, added_at, data):
        t = (token or '').strip()
        if t and t not in seen:
            seen.add(t)
            items.append({'alias': (alias or '').strip(), 'token': t,
                          'addedAt': added_at or '', 'data': data or ''})

    d = _accounts_dir()
    if os.path.isdir(d):
        for name in sorted(os.listdir(d)):
            if not name.endswith('.json') or name.startswith(('_', '作业站')):
                continue
            if name in updater.NON_ACCOUNT_JSON:
                continue
            skd = (_load(os.path.join(d, name)) or {}).get('skd')
            if not isinstance(skd, dict) or not skd.get('data'):
                continue
            try:
                token = vault.unprotect(
                    base64.b64decode(skd.get('data') or '')).decode('utf-8')
            except Exception:
                warns.append('%s 里的 token 密文无法解密（换电脑/换用户后需重新粘贴）' % name)
                continue
            add(skd.get('alias'), token, skd.get('addedAt'), skd.get('data'))

    _migrate_txt_if_any()
    path = settings.tokens_file()
    txt = os.path.join(settings.CONFIG_DIR, 'tokens.txt')
    if os.path.isfile(txt) and os.path.isfile(path):
        # 并存时迁移按「json 已在就不动」跳过，txt 里的 token 永不参与同步
        # ——必须点名警告让用户知道少同步了，不能静默
        warns.append('tokens.txt 与 tokens.json 并存：txt 未迁移、里面的 token '
                     '不参与同步（文件原样保留未动）；如需并入请在界面重新添加，'
                     '确认后删除 txt')
    if os.path.isfile(path):
        env = _load(path) or {}
        if env.get('cipher') == 'dpapi' and isinstance(env.get('tokens'), list):
            for i, ent in enumerate(env['tokens'], 1):
                try:
                    token = vault.unprotect(
                        base64.b64decode(ent.get('data') or '')).decode('utf-8')
                except Exception:
                    warns.append('tokens.json 第 %d 条无法解密：密钥绑定本机与当前 '
                                 'Windows 用户，换电脑 / 换用户后需要重新粘贴 token。' % i)
                    continue
                add(ent.get('alias'), token, ent.get('addedAt'), ent.get('data'))
        else:
            warns.append('%s 不是有效的加密 token 文件，已忽略' % os.path.basename(path))
    TOKENS_WARNINGS = warns
    return items


def token_for(file: str) -> str:
    """取该账号文件里保存的森空岛 token（明文）；没有/解不开返回 ''

    抽卡统计、签到这类「按账号发请求」的功能要它。密文是本机 DPAPI 加密的，
    换电脑后解不开是常态，调用方按「没有 token」处理并提示重新粘贴。
    """
    try:
        snap = get_account(file)
    except Exception:
        return ''
    skd = snap.get('skd') or {}
    if not isinstance(skd, dict) or not skd.get('data'):
        return ''
    try:
        return vault.unprotect(base64.b64decode(skd.get('data'))).decode('utf-8')
    except Exception:
        return ''


def token_state(file: str) -> dict:
    """设置页「账号管理」用：这个账号的 token 到底有没有、能不能解

    与 :func:`token_for` 的区别是**分得清三种状态**：没存过 / 存了但解不开
    （换电脑、换 Windows 用户）/ 解开了。界面要按这三种给不同的话术，
    「没 token」和「token 坏了」混成一句会让人以为重新登录一遍就行——
    前者要粘 token，后者才是重新登录。
    """
    try:
        snap = get_account(file)
    except Exception as e:
        return {'has': False, 'token': '', 'broken': False, 'error': str(e)}
    skd = snap.get('skd') or {}
    if not isinstance(skd, dict) or not skd.get('data'):
        return {'has': False, 'token': '', 'broken': False, 'error': ''}
    try:
        token = vault.unprotect(base64.b64decode(skd.get('data'))).decode('utf-8')
    except Exception:
        return {'has': True, 'token': '', 'broken': True,
                'error': '本机解不开这份密文（换电脑 / 换 Windows 用户后会这样），重新粘贴一次 token 即可'}
    return {'has': True, 'token': token, 'broken': False, 'error': ''}


def set_token(file: str, token: str) -> dict:
    """把新的森空岛 token 加密写进账号文件（token 失效后重新粘贴用）

    只动 ``skd`` 段，练度 / 进度 / MAA 绑定一律原样保留——用户是来换凭证的，
    不是来重新同步账号的。调用方负责先验 token 与 uid 是否对得上。
    """
    token = (token or '').strip()
    if not token:
        raise ValueError('token 不能为空')
    data = base64.b64encode(vault.protect(token.encode('utf-8'))).decode('ascii')
    meta = {'alias': '', 'addedAt': updater.now_iso(), 'data': data}

    def mut(snap):
        old = snap.get('skd') if isinstance(snap.get('skd'), dict) else {}
        meta['alias'] = old.get('alias') or ''
        snap['skd'] = dict(meta)

    update(file, mut)
    return meta


# 启动自检把读不开的条目原因存这里，main 起来后写进 app.log
TOKENS_WARNING = ''
# load_tokens 每次重算：单条解密失败被跳过的受影响文件列表
TOKENS_WARNINGS = []


def ensure_tokens() -> list:
    """启动自检：读出全部可用 token。

    坏条目逐个跳过（TOKENS_WARNING 点名受影响文件），不再改名/重建
    任何文件——账号数据本身还在，重新同步一次就恢复了。
    """
    global TOKENS_WARNING
    TOKENS_WARNING = ''
    try:
        items = load_tokens()
    except ValueError as e:
        # 只剩 tokens.txt 迁移失败的留证报错（文件已改名 .broken，数据不丢）
        items = []
        TOKENS_WARNING = '%s。请手动检查后，在界面里重新添加账号。' % e
    if TOKENS_WARNINGS:
        TOKENS_WARNING = (TOKENS_WARNING + '；' if TOKENS_WARNING else '') + '；'.join(TOKENS_WARNINGS)
    return items


# ---------------------------------------------------------------- 刷新
def _run_updater(tid, token=None, alias=None, with_skins=False):
    """内置同步（不依赖外部 python 脚本，可直接打包进 exe）"""
    log = tasks.log_factory(tid)

    # 让 skland 把重试提示也打到界面日志里
    updater.skland.set_logger(log)

    tasks.step(tid, 'refresh', '同步账号练度', 'run',
               alias or ('全部 token' if not token else '单个 token'))
    if token:
        # token 密文随同步成功的账号文件落盘（R4）。DPAPI 不可用（罕见）
        # 就跳过加密，不影响同步本身——失败时 token 不落盘，界面里还能重试
        skd_meta = None
        try:
            skd_meta = {
                'alias': alias or '',
                'addedAt': updater.now_iso(),
                'data': base64.b64encode(
                    vault.protect(token.encode('utf-8'))).decode('ascii'),
            }
        except Exception as e:
            log('[提示] token 无法加密保存（%s），本次同步结果里不携带 token' % e)
        return updater.sync_one(token, alias or '', settings.accounts_dir(),
                                log, with_skins=with_skins,
                                cache_path=settings.subprof_cache(),
                                skd_meta=skd_meta, tid=tid)
    return updater.sync_many(load_tokens(), settings.accounts_dir(),
                             log, with_skins=with_skins,
                             cache_path=settings.subprof_cache(), tid=tid)


def start_refresh(token=None, alias=None, with_skins=False, title=None):
    """启动后台同步，返回任务 id（前端轮询 /api/task）"""
    # token 痕迹只留 mask()（尾 4 位）：前缀进任务标题属于凭证泄露面（#61）
    title = title or ('同步账号 ' + (updater.mask(token) if token else '（全部）'))
    holder = {}

    def go():
        try:
            res = _run_updater(holder['tid'], token, alias, with_skins)
            rows = list_accounts()
            if isinstance(res, dict) and res.get('fail'):
                tasks.step(holder['tid'], 'refresh', None, 'fail',
                           '%d 个 token 同步失败' % res['fail'])
                tasks.finish(holder['tid'], result={'accountCount': len(rows)},
                             error='%d 个 token 同步失败（看日志）' % res['fail'])
                return
            tasks.step(holder['tid'], 'refresh', None, 'ok',
                       '同步完成 %d 个账号' % len(rows))
            newest = None
            if token and isinstance(res, dict) and res.get('files'):
                newest = res['files'][0]['file']
            elif rows:
                newest = max(rows, key=lambda r: r.get('syncedAt') or '')['file']
            tasks.finish(holder['tid'], result={'accountCount': len(rows), 'newest': newest})
        except Exception as e:
            import traceback
            tasks.finish(holder['tid'], error='%s: %s' % (type(e).__name__, e),
                         result={'traceback': traceback.format_exc()})

    tid = tasks.create(title, None)
    holder['tid'] = tid
    threading.Thread(target=go, daemon=True, name='sync').start()
    return tid


def remove_account(file: str):
    path = os.path.join(_accounts_dir(), os.path.basename(file))
    if not os.path.isfile(path):
        raise FileNotFoundError(file)
    os.remove(path)
    return True
