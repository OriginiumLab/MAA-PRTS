# -*- coding: utf-8 -*-
"""终末地素材：干员头像 / 高清头像 / 武器图标，用到哪张下哪张

为什么不在包里：终末地现在 30+ 干员、300+ 武器，全图压进安装包等于给每个
用户塞一份他只看得见几十张的图。这里按需下载、压成 WebP 落到
``config/cache/ef/``——和方舟头像（:mod:`avatarcache`）同一套思路，
清缓存也只是删这一层目录。

来源：``lulush.microgg.cn`` 的 BeyondUID 资源镜像（社区从客户端解出来的
原始资源，开放目录索引、国内可直连，不需要 token）。三个目录的命名规则：

  ==================  =========================  ==========  ==================
  目录                文件名                      原始尺寸    用在哪
  ==================  =========================  ==========  ==================
  charicon/           ``icon_<charId>.png``      152×212     抽卡列表 30px 小头像
  charremoteicon700/  ``icon_<charId>.png``      700×652     六星卡 / 大图预览
  itemiconbig/        ``<weaponId>.png``         254×254     武器图标（方形）
  ==================  =========================  ==========  ==================

charId 形如 ``chr_0004_pelica``、weaponId 形如 ``wpn_lance_0017``，和抽卡
记录里的 id 是同一套，所以不需要额外维护映射表（2026-12-09 实测：本地 22
个干员、37 把武器里只有 ``wpn_lance_0017`` 这个新六星还没进镜像，其余全有）。

取不到就抛 ``KeyError``，前端 ``img onerror`` 回落首字母块——列表页一屏会同时
发十几张请求，一张失败不能把整页拖出水花。
"""
from __future__ import annotations

import io
import os
import re
import threading
import time
import urllib.request

from . import net, settings

BASE = 'https://lulush.microgg.cn/BeyondUID/resource/'

# kind → (目录, 文件名模板, 目标宽度)。宽度按实际显示尺寸 ×2~3 给，
# 再大只是徒增缓存体积（config/cache 是要被用户看到的）
KINDS = {
    'char': ('charicon/', 'icon_%s.png', 96),
    'splash': ('charremoteicon700/', 'icon_%s.png', 256),
    'weapon': ('itemiconbig/', '%s.png', 96),
}

_ID_RE = re.compile(r'^[A-Za-z0-9_]{3,64}$')
TIMEOUT = 10
MIN_BYTES = 512
MAX_BYTES = 2 * 1024 * 1024      # 700 版原图接近 1MB，别按方舟头像那套卡 400KB
NEG_TTL = 300                    # 下不到的 id 记 5 分钟，别每次刷新都重打一遍

_locks = {}
_guard = threading.Lock()
_neg = {}                        # (kind, cid) -> 到期时间戳


def cache_dir() -> str:
    return os.path.join(settings.CONFIG_DIR, 'cache', 'ef')


def _spec(kind: str) -> tuple:
    spec = KINDS.get(str(kind or '').strip().lower())
    if not spec:
        raise KeyError('素材类型不认识')
    return spec


def _safe(cid: str) -> str:
    """id 只允许字母数字下划线：拼进 URL 前必须卡死，防目录穿越"""
    cid = str(cid or '').strip()
    if not _ID_RE.match(cid):
        raise KeyError('素材 id 不合法')
    return cid


def url_of(kind: str, cid: str) -> str:
    dir_, tpl, _ = _spec(kind)
    return BASE + dir_ + (tpl % _safe(cid))


def _path_of(kind: str, cid: str) -> tuple:
    """本地已有的缓存文件：(路径, 扩展名)；没有返回 ('', '')"""
    base = os.path.join(cache_dir(), '%s_%s' % (kind, cid))
    for ext in ('webp', 'png'):
        p = base + '.' + ext
        if os.path.isfile(p) and os.path.getsize(p) >= MIN_BYTES:
            return p, ext
    return '', ''


def _kind_of(data: bytes) -> str:
    if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'webp'
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        return 'png'
    return ''


def _ok(data: bytes) -> str:
    if not data or len(data) < MIN_BYTES or len(data) > MAX_BYTES:
        return ''
    return _kind_of(data)


def _get(url: str) -> bytes:
    from .version import app_version
    req = urllib.request.Request(url, headers={
        'User-Agent': 'MAA-PRTS/%s' % app_version(),
        'Accept': 'image/webp,image/png,*/*',
    })
    with net.open(req, timeout=TIMEOUT) as r:
        return r.read(MAX_BYTES + 1)


def _to_webp(raw: bytes, width: int) -> bytes:
    """按比例缩到 width 宽，转 WebP；Pillow 缺 webp 支持时返回空字节

    不裁成正方形：干员头像是 152×212 的竖版，裁方会把下巴切掉。前端
    ``.op-av img`` 本来就是 ``object-fit: cover``，圆角方块里自然居中裁。
    """
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw)).convert('RGBA')
        w, h = im.size
        if not w or not h:
            return b''
        nw = max(16, int(width))
        nh = max(16, int(round(h * nw / float(w))))
        if (w, h) != (nw, nh):
            im = im.resize((nw, nh), Image.LANCZOS)
        out = io.BytesIO()
        im.save(out, 'WEBP', quality=82, method=4)
        data = out.getvalue()
        return data if _kind_of(data) == 'webp' else b''
    except Exception:
        return b''


def _save(kind: str, cid: str, data: bytes, ext: str) -> None:
    d = cache_dir()
    os.makedirs(d, exist_ok=True)
    dst = os.path.join(d, '%s_%s.%s' % (kind, cid, ext))
    tmp = dst + '.tmp'
    with open(tmp, 'wb') as f:
        f.write(data)
    os.replace(tmp, dst)


def _read(path: str) -> bytes:
    with open(path, 'rb') as f:
        return f.read()


def fetch(kind: str, cid: str) -> tuple:
    """取一张素材：返回 (字节, 扩展名)。哪儿都拿不到就抛 KeyError

    同一个 (kind, id) 的并发请求只下一次：抽卡页一屏会同时发十几张。
    """
    _, _, width = _spec(kind)
    cid = _safe(cid)
    kind = kind.strip().lower()

    p, ext = _path_of(kind, cid)
    if p:
        return _read(p), ext

    with _guard:
        lock = _locks.setdefault((kind, cid), threading.Lock())

    acquired = lock.acquire(timeout=20)
    try:
        p, ext = _path_of(kind, cid)      # 等锁期间别人可能已经下好了
        if p:
            return _read(p), ext
        until = _neg.get((kind, cid)) or 0
        if until > time.time():
            raise KeyError('素材暂时拿不到')
        try:
            raw = _get(url_of(kind, cid))
        except Exception:
            raw = b''
        if _ok(raw) == '':
            _neg[(kind, cid)] = time.time() + NEG_TTL
            raise KeyError('素材拿不到')
        webp = _to_webp(raw, width)
        data, ext = (webp, 'webp') if webp else (raw, 'png')
        try:
            _save(kind, cid, data, ext)
        except OSError:
            pass                          # 落盘失败也先把这张发出去
        _neg.pop((kind, cid), None)
        return data, ext
    finally:
        if acquired:
            lock.release()


def stats() -> dict:
    """缓存占用（设置页 / 以后做「清理素材缓存」用）"""
    d = cache_dir()
    files, size = 0, 0
    try:
        for name in os.listdir(d):
            if name.endswith('.tmp'):
                continue
            p = os.path.join(d, name)
            if os.path.isfile(p):
                files += 1
                size += os.path.getsize(p)
    except OSError:
        pass
    return {'dir': d, 'files': files, 'bytes': size}


def clear() -> dict:
    """清空缓存；返回删掉的数量（下次显示会重新下）"""
    d = cache_dir()
    n = 0
    try:
        for name in os.listdir(d):
            p = os.path.join(d, name)
            try:
                if os.path.isfile(p):
                    os.remove(p)
                    n += 1
            except OSError:
                pass
    except OSError:
        pass
    with _guard:
        _neg.clear()
    return {'removed': n}
