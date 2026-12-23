#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
会员会话中转服务 (member relay)
目标：一个账号会话 + 一套固定设备身份，服务多个客户端，服务端始终只看到 1 台设备。

零第三方依赖，Python 3.9+。
启动: python server.py [--config config.json] [--mock]

路由:
  GET  /health                 健康检查
  GET  /bootstrap              客户端拉取：设备身份 + 会话 cookie（LSPosed 模块用）
  GET  /admin/session          查看当前会话状态（脱敏）
  POST /admin/session          注入会话 cookie 字符串
  GET  /play?vid=&defn=&fmt=   申请播放：relay 用自己的身份取流，返回本地 m3u8
  GET  /s/{sid}/index.m3u8     播放列表（已重写分片地址）
  GET  /s/{sid}/seg/{name}     分片透传
  ANY  /api/{path}             上游 API 反向代理（自动注入 cookie 与统一设备头）
"""
from __future__ import annotations

import argparse
import glob
import gzip
import json
import os
import platform
import re
import secrets
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from admin_core import Panel, mask_cookie
import pool as pool_mod
import qr as qr_mod
import resolver as rsv
import session_refresh as sess_refresh

HERE = os.path.dirname(os.path.abspath(__file__))
# 广告素材黑洞的应答：1x1 透明 GIF（43 字节）。
#
# 为什么不是 204 / 空 200：图片类请求拿到 204 时，广点通 SDK 会判成「下载失败」
# 并重试，反而多出几次请求；给一张合法的小图，SDK 认为素材已经拿到，广告位
# 渲染成空白后自行收起。
AD_PIXEL = (b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff"
            b"!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00"
            b"\x00\x02\x02D\x01\x00;")
# 客户端登录态：机主设备上报 / 服务端自行续期都落这一份，App 启动时拉走
SESSION_BLOB = os.path.join(HERE, "session_blob.json")
SESSION_META = os.path.join(HERE, "session_meta.json")
# 状态文件可用 RELAY_STATE 覆盖：任何 import server 的脚本默认会写这份文件，
# 离线单测必须指到临时路径，否则会覆盖线上台账。
STATE_FILE = os.environ.get("RELAY_STATE") or os.path.join(HERE, "state.json")
PANEL_DIR = os.path.join(HERE, "panel")
# App 内下载产物拼好的离线片源目录（/local/<name> 对外提供，支持 Range）
MEDIA_DIR = os.environ.get("RELAY_MEDIA") or os.path.join(os.path.dirname(HERE), "media")
# 零存储片源台账：每部片只登记一条 vinfo 下发的绝对 m3u8 地址（几百字节），
# 播放时实时拉取并把相对分片补成 CDN 绝对地址，客户端自己直连，relay 不中转字节。
STREAMS_FILE = os.environ.get("RELAY_STREAMS") or os.path.join(HERE, "streams.json")
# vinfo 签发的 CDN 地址 / 分片 token 有效期实测 ≈6 小时（ttl_probe 跑满 355min 后 403 断崖失效），
# 超过这个时间 /hls 与 /p 必然 502，提前在 /health、/streams 里标出来。
STREAM_TTL_H = float(os.environ.get("RELAY_STREAM_TTL_H") or 6)

# 中转取流的 m3u8 缓存：(vid, defn) -> {text, segs, ts}；分片路由按 ("vid", vid) 取
_WATCH: dict = {}
_WATCH_LOCK = threading.Lock()
_WATCH_TTL = 20 * 60

# 媒体片单文件名 → (vid, defn)。
# 客户端被改造后会把 m3u8 请求改写成 /k/{filekey}.m3u8，但 filekey 只是 CDN 文件名，
# 中转得知道它对应哪个 vid 才能用 H5 通道重新签一份全量片单。这张表由 getvinfo
# 响应里的 hls.pname 顺手填出来（pname 就是 filekey，去掉 "0205_" 前缀和 ".m3u8" 后缀）。
_KEYMAP: dict = {}
_KEYLOCK = threading.Lock()

# ---- getvinfo 响应缓存 ----
# 目的：压掉重复请求，降低上游会员账号触发 em:94（「账号被多地登录」）的概率。
# 实测一台设备来回切集会反复打同一个 vid，上游那边就是密集的同账号请求。
#
# key 里必须带 cKey：响应里的播放 token 是按客户端 cKey 签的，跨设备复用会
# 拿到签不过的地址，播放直接失败。所以按「设备 × 集 × 档位」缓存，不做跨设备共享。
_VINFO_CACHE: dict = {}
_VINFO_CACHE_LOCK = threading.Lock()
_VINFO_CACHE_TTL = int(os.environ.get("RELAY_VINFO_TTL") or 180)
_VINFO_CACHE_MAX = 300

# ---- 设备指纹统一（治 em:94 的正面方案）----
#
# 问题：会员 Cookie 只有一份（机主账号），但每台朋友的手机都在 body 里报自己的
# 设备指纹。上游把「同一账号 + 多套指纹」判成「账号被多地登录」，于是间歇性回
#
#   {"s":"f","em":94,"msg":"账号被多地登录导致状态异常，可提交反馈"}
#
# 实测两台机（同一集、同一份 Cookie）六项全不同：
#
#   字段            机主那台            朋友那台
#   guid            <OWNER_GUID>        <FRIEND_GUID>
#   qimei           <OWNER_QIMEI>       <FRIEND_QIMEI>
#   abuserid        <OWNER_QIMEI>       <FRIEND_QIMEI>
#   devicemodel     <OWNER_MODEL>       <FRIEND_MODEL>
#   manufacturer    <OWNER_BRAND>       <FRIEND_BRAND>
#   osver           14                  15
#
# （具体值不入库，写在 relay/fp_target.json，见 fp_target()）
#
# 做法：出站前把这几项改写成机主那台的指纹，上游看到的永远是同一台设备。
# body 是明文 urlencoded，改它不需要碰任何加密；改完 Content-Length 由
# urllib 自己重算，不会像等长替换那样有隐患。
#
# 开关：文件 relay/fp_unify，内容是级别（不存在 = 关）
#   1 = 只改机型三件套（devicemodel / manufacturer / osver），不动身份
#   2 = 1 + 身份三件套（guid / qimei / abuserid）
#   3 = 2 + 出站请求头（Q-Guid / X-Device-Id）
# 分级的意义：cKey 的明文里也带 guid（见 ckey.py gen_ckey 的 E["guid"]），
# 改 body 里的 guid 而 cKey 不改，两者会不一致。上游到底查不查这个一致性，
# 只有实测知道 —— 所以留 1/2/3 三档，从最无害的开始试。
FP_LEVEL_FILE = os.path.join(HERE, "fp_unify")
# 目标指纹**不写死任何真实值** —— 仓库里不能带设备身份。
# 取值优先级：
#   1. relay/fp_target.json（同名键覆盖，运维手写，最直接）
#   2. relay/config.json 的 device 段（首次部署时填一次）
#   3. 都没有 → 该项跳过不改写（fp_rewrite 里 `if not want: continue`）
# 宁可少改，也不能把空值或别人的指纹写进表单。
FP_TARGET_DEFAULT = {
    "guid": "",
    "qimei": "",
    "abuserid": "",
    "devicemodel": "",
    "manufacturer": "",
    "osver": "",
}
_FP_L1 = ("devicemodel", "manufacturer", "osver")
_FP_L2 = ("guid", "qimei", "abuserid")


def fp_level() -> int:
    """读开关文件，返回当前级别（0 = 关闭）。坏文件按 0 处理，绝不因开关出错影响转发。"""
    try:
        with open(FP_LEVEL_FILE, "r", encoding="utf-8") as f:
            return int((f.read() or "0").strip() or 0)
    except Exception:  # noqa: BLE001
        return 0


def fp_target() -> dict:
    t = dict(FP_TARGET_DEFAULT)
    # 第二来源：config.json 的 device 段。
    # 这一段本来就要为「造 cKey / 出站头」填一次，顺手复用，省得两处维护。
    try:
        with open(os.path.join(HERE, "config.json"), "r", encoding="utf-8") as f:
            dev = (json.load(f) or {}).get("device") or {}
        _guid = str(dev.get("guid") or "").strip()
        _q36 = str(dev.get("qimei36") or "").strip()
        if _guid:
            t["guid"] = _guid
        if _q36:
            # qimei 与 abuserid 在真机上实测是同一个值（qimei36），一起填。
            t["qimei"] = _q36
            t["abuserid"] = _q36
        if str(dev.get("model") or "").strip():
            t["devicemodel"] = str(dev["model"]).strip()
        if str(dev.get("brand") or "").strip():
            t["manufacturer"] = str(dev["brand"]).strip()
    except Exception:  # noqa: BLE001
        pass
    # 最高优先级：fp_target.json 逐键覆盖
    try:
        with open(os.path.join(HERE, "fp_target.json"), "r", encoding="utf-8") as f:
            for k, v in (json.load(f) or {}).items():
                if k in t and str(v or "").strip():
                    t[k] = str(v).strip()
    except Exception:  # noqa: BLE001
        pass
    return t


def fp_rewrite(body: bytes, level: int) -> tuple:
    """把 urlencoded 表单里的设备指纹换成统一值。返回 (新 body, 改动说明列表)。"""
    if not body or level <= 0:
        return body, []
    try:
        text = body.decode("utf-8")
    except Exception:  # noqa: BLE001
        return body, []
    tgt = fp_target()
    keys = list(_FP_L1) + (list(_FP_L2) if level >= 2 else [])
    changes = []
    for k in keys:
        want = tgt.get(k) or ""
        if not want:
            continue
        # 只匹配「参数名整体相等」：前面是开头或 &，后面紧跟 =。
        # 用 [^&]* 取值，避免把 adpass 那种双重编码的长串误伤。
        pat = re.compile(r"(^|&)" + re.escape(k) + r"=([^&]*)")

        def _rep(m, _k=k, _w=want):
            old = urllib.parse.unquote_plus(m.group(2))
            if old == _w:
                return m.group(0)
            changes.append("%s:%s->%s" % (_k, old[:12] or "(空)", _w[:12]))
            return m.group(1) + _k + "=" + urllib.parse.quote_plus(_w)

        text = pat.sub(_rep, text)
    if not changes:
        return body, []
    return text.encode("utf-8"), changes


# native 层取流入口的短口令。
# libtvkplayer.so 里写死的 URL 只有 33~35 字节可写，装不下完整的 relay 地址 + 32 位
# relay_key，所以这里用一个短口令（拼进 ?k=）当轻量门禁，够用且不占长度。
NATIVE_TOKEN = "7"


def fetch_text(url: str, timeout: int = 12) -> str:
    hdr = {"User-Agent": "Mozilla/5.0", "Referer": "https://v.qq.com/"}
    with urllib.request.urlopen(urllib.request.Request(url, headers=hdr),
                                timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def fetch_bytes(url: str, rng: str | None = None, timeout: int = 15):
    hdr = {"User-Agent": "Mozilla/5.0", "Referer": "https://v.qq.com/"}
    if rng:
        hdr["Range"] = rng
    with urllib.request.urlopen(urllib.request.Request(url, headers=hdr),
                                timeout=timeout) as r:
        meta = {k: r.headers.get(k) for k in
                ("Content-Length", "Content-Range", "Accept-Ranges")}
        return r.status, meta, r.read()


def _fetch_bytes_fastest(urls: list, rng: str | None = None, timeout: int = 12):
    """并发拉所有镜像的分片，取第一个成功的。

    串行试镜像会被慢镜像拖死：首个镜像（ltsyz.gtimg.com）实测退化到 ~1KB/s，
    fetch_bytes 的 socket 超时是按单次 read 算的，慢速持续推流时永远不触发，
    整个请求就挂在那儿（实测 90 秒无响应）。并发竞速 + 整体超时才是对的。
    """
    import concurrent.futures as cf
    urls = [u for u in (urls or []) if u][:4]
    if not urls:
        raise RuntimeError("no mirror")
    ex = cf.ThreadPoolExecutor(max_workers=len(urls))
    futs = [ex.submit(fetch_bytes, u, rng, timeout) for u in urls]
    try:
        for f in cf.as_completed(futs, timeout=timeout + 3):
            try:
                st, meta, data = f.result()
            except Exception:  # noqa: BLE001
                continue
            if data and not data.startswith(b"#EXT"):
                return st, meta, data
        raise RuntimeError("all mirrors failed")
    finally:
        ex.shutdown(wait=False, cancel_futures=True)


def _open_seg_fastest(urls: list, rng: str | None = None, timeout: int = 8):
    """并发连上所有镜像，谁先吐出真 TS 就用谁，返回 (response, 已读的前 4 字节)。

    为什么不是先整段下载：单段 764KB，慢镜像上要十几秒才读完，整段缓冲会让
    播放器一直等（实测 15 秒后 502）。边下边转才能秒开。
    """
    import concurrent.futures as cf
    urls = [u for u in (urls or []) if u][:6]
    if not urls:
        raise RuntimeError("no mirror")
    hdr = {"User-Agent": "Mozilla/5.0", "Referer": "https://v.qq.com/"}
    if rng:
        hdr["Range"] = rng

    def op(u):
        r = urllib.request.urlopen(urllib.request.Request(u, headers=hdr), timeout=timeout)
        head = r.read(4)
        if head.startswith(b"#EXT"):
            # 拼错地址时 CDN 会回一份播放列表而不是 TS
            r.close()
            raise RuntimeError("playlist not ts")
        return r, head

    ex = cf.ThreadPoolExecutor(max_workers=len(urls))
    futs = [ex.submit(op, u) for u in urls]
    try:
        for f in cf.as_completed(futs, timeout=timeout + 4):
            try:
                return f.result()
            except Exception:  # noqa: BLE001
                continue
        raise RuntimeError("no mirror responded")
    finally:
        ex.shutdown(wait=False, cancel_futures=True)


def _fetch_m3u8_fastest(urls: list, timeout: int = 15):
    """并发拉所有镜像，取最快返回的那份。

    实测同一个片源的 4 个镜像速度能差 300 倍（ltsyz.gtimg.com 退化到 ~1KB/s，
    另外三个 0.1s 就回），串行试第一个会把整个取流拖到 35 秒。
    """
    import concurrent.futures as cf
    urls = [u for u in (urls or []) if u][:4]
    if not urls:
        raise RuntimeError("no mirror")
    ex = cf.ThreadPoolExecutor(max_workers=len(urls))
    futs = {ex.submit(fetch_text, u): u for u in urls}
    try:
        for f in cf.as_completed(futs, timeout=timeout):
            u = futs[f]
            try:
                t = f.result()
            except Exception:  # noqa: BLE001
                continue
            if t and "#EXTM3U" in t:
                return u, t
        raise RuntimeError("all mirrors failed")
    finally:
        ex.shutdown(wait=False, cancel_futures=True)

_WATCH_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__VID__</title>
<style>
html,body{margin:0;height:100%;background:#0b0b0f;color:#e8e8ee;
font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
#wrap{display:flex;flex-direction:column;height:100%}
video{flex:1;width:100%;background:#000;min-height:0}
#bar{padding:10px 14px;display:flex;gap:10px;align-items:center;flex-wrap:wrap;
border-top:1px solid #23232c;font-size:13px;color:#9aa}
#bar b{color:#e8e8ee;font-weight:600}
#err{color:#ff6b6b}
</style></head><body><div id="wrap">
<video id="v" controls playsinline autoplay></video>
<div id="bar"><b>__VID__</b><span id="st">加载中…</span><span id="err"></span></div>
</div>
<script src="https://cdn.jsdelivr.net/npm/hls.js@1.5.15/dist/hls.min.js"></script>
<script>
var src="__SRC__", v=document.getElementById('v'), st=document.getElementById('st'),
    er=document.getElementById('err');
function fail(m){st.textContent='失败';er.textContent=m;}
if (window.Hls && Hls.isSupported()) {
  var h=new Hls({maxBufferLength:30});
  h.loadSource(src); h.attachMedia(v);
  h.on(Hls.Events.MANIFEST_PARSED,function(){st.textContent='就绪';v.play().catch(function(){});});
  h.on(Hls.Events.ERROR,function(e,d){if(d&&d.fatal)fail(d.details||'hls error');});
} else if (v.canPlayType('application/vnd.apple.mpegurl')) {
  v.src=src; v.addEventListener('loadedmetadata',function(){st.textContent='就绪';});
  v.addEventListener('error',function(){fail('原生 HLS 播放失败');});
} else { fail('浏览器不支持 HLS'); }
</script></body></html>
"""


def load_streams() -> dict:
    try:
        with open(STREAMS_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_streams(d: dict) -> None:
    tmp = STREAMS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, STREAMS_FILE)


def vid_from_url(url: str) -> str:
    r"""从 CDN 文件名里反推真实 vid。

    实测形态：`gzc_1000102_0b53syaaeaaaumaaflkcnbrmbfwdakdaabsa.f322063.mp4.m3u8`
    —— vid 夹在最后一个 `_` 与 `.f<fn>` 之间，前面没有 `/`，
    所以老正则 `/([0-9a-z]{18,})\.` 永远落空，导致 autorelay 每条都落成 anon-<ts>。
    """
    if not url:
        return ""
    path = url.split("?")[0]
    for pat in (r"_([0-9a-z]{16,})\.f\d+",       # gzc_..._<vid>.f322063.mp4
                r"([0-9a-z]{18,})\.f\d+",        # <vid>.f322063.mp4
                r"/([0-9a-z]{18,})\.",           # /<vid>.mp4
                r"/([0-9a-z]{18,})_"):           # /<vid>_xxx
        m = re.search(pat, path)
        if m:
            return m.group(1)
    return ""


def stream_meta(v: dict) -> dict:
    """给台账条目补时效信息：age_h / expire_in（秒，负数为已过期）/ expired。"""
    ts = int(v.get("ts") or 0)
    if not ts:
        return {"age_h": None, "expire_in": None, "expired": None}
    age = max(0, int(time.time()) - ts)
    ttl = int(STREAM_TTL_H * 3600)
    return {"age_h": round(age / 3600.0, 1),
            "expire_in": ttl - age,
            "expired": age >= ttl}


def stream_kind(v: dict) -> str:
    """粗分片源类型：正片 / 短片（贴片广告、预告、花絮）。"""
    dur = float(v.get("dur") or 0)
    if dur >= 600:
        return "film"
    if dur <= 0:
        return "unknown"
    return "clip"
RELAY_VERSION = "1.1.0"
SESSION_COOKIE = "mr_sess"

# 客户端版本，需与实际 APK 对齐（腾讯视频 9.04.95.32581）
DEFAULT_APPVER = "9.04.95.32581"
UA_TEMPLATE = (
    "Mozilla/5.0 (Linux; Android {sdk}; {model} Build/{build}) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Version/4.0 Chrome/105.0.0.0 Mobile Safari/537.36 "
    "QQLiveBrowser/9.04.95.32581"
)

COOKIE_FIELDS = [
    "vqq_appid",
    "vqq_openid",
    "vqq_access_token",
    "vqq_vuserid",
    "vqq_vusession",
    "vqq_refresh_token",
    "main_login",
    "p_vuserid",
    # App 原生会话字段：上游判登录态读的是这一组，只带 vqq_* 会得到 login=-2
    "vuserid",
    "vusession",
    "v_main_login",
    "v_vuserid",
    "v_vusession",
    "video_appid",
    "video_omgid",
    "guid",
    "vdevice_qimei36",
    "app_ver",
]

# 取流接口：老接口 vv.video.qq.com/getinfo 已下线（任何参数都返回 em=85），
# 现行接口是 POST 表单 vv6.video.qq.com/getvinfo，body 里必须带 per-vid 的 cKey。
DEFAULT_VINFO_URL = "https://vv6.video.qq.com/getvinfo"


def _form_get(body, key: str) -> str:
    """从 urlencoded 表单里取一个字段，取不到返回空串。"""
    if isinstance(body, bytes):
        body = body.decode("utf-8", "replace")
    for part in (body or "").split("&"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        if urllib.parse.unquote_plus(k) == key:
            return urllib.parse.unquote_plus(v)
    return ""


def _tag(block: str, name: str) -> str:
    m = re.search(r"<%s>([\s\S]*?)</%s>" % (name, name), block)
    return m.group(1).strip() if m else ""


def parse_vinfo(text: str, video_id: str = "") -> dict:
    """解析 getvinfo 的 XML 响应，抽出清晰度档位与播放地址。

    结构：<fl><fi>档位</fi></fl> 与 <vl><vi><fn>文件</fn><ul><ui><url>地址</url>
    vkey 不单独给标签，已内嵌在 url 里。
    """
    text = (text or "").strip()
    if not text:
        return {"ok": False, "msg": "empty response"}
    if text.startswith("QZOutputJson="):
        text = text[len("QZOutputJson="):].rstrip(";")

    em = _tag(text, "em")
    msg = _tag(text, "msg")
    tiers = []
    for blk in re.findall(r"<fi>([\s\S]*?)</fi>", text):
        tiers.append({
            "name": _tag(blk, "name"),
            "cname": _tag(blk, "cname"),
            "resolution": _tag(blk, "resolution"),
            "bandwidth": _tag(blk, "bandwidth") or _tag(blk, "br"),
            "defn": _tag(blk, "formatdefn") or _tag(blk, "name"),
        })

    urls = []
    fn = ""
    dur = 0
    for blk in re.findall(r"<vi>([\s\S]*?)</vi>", text):
        fn = fn or _tag(blk, "fn")
        try:
            dur = dur or int(_tag(blk, "td") or 0)
        except ValueError:
            pass
        for ui in re.findall(r"<ui>([\s\S]*?)</ui>", blk):
            u = _tag(ui, "url")
            if not u:
                continue
            urls.append({
                "url": u,
                "br": _tag(ui, "br"),
                "vt": _tag(ui, "vt"),
                "wh": "%sx%s" % (_tag(blk, "vw"), _tag(blk, "vh")),
            })
    # 同一档位的多个 CDN 地址可能是 IPv6 不可达，优先挑 http+域名 的那条
    urls.sort(key=lambda x: (0 if ("://[" not in x["url"] and x["url"].startswith("http")) else 1))

    if not urls:
        return {"ok": False, "msg": msg or ("em=" + em if em else "no url"),
                "em": em, "tiers": tiers, "raw_text": text[:1500]}
    return {
        "ok": True,
        "em": em,
        "vid": video_id or fn,
        "fn": fn,
        "duration": dur,
        "tiers": tiers,
        "urls": urls,
        "raw_text": None,
    }


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
class Config:
    def __init__(self, path: str):
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        self.raw = raw
        net = raw.get("network", {})
        self.listen_host = net.get("listen_host", "0.0.0.0")
        self.listen_port = int(net.get("listen_port", 8080))
        self.public_base = net.get("public_base", "").rstrip("/")
        self.mock = bool(net.get("mock", False))
        self.upstream = raw.get("upstream", {})
        self.dev = raw.get("device", {})
        self.account = raw.get("account", {})
        self.admin_token = raw.get("admin_token", "")
        # 模块工作模式：
        #   inject  —— 朋友的设备：覆盖会话/设备身份，让 App 以为自己是会员本人
        #   capture —— 机主自己的设备：什么都不覆盖，只把 App 的真实新会话上报回来
        # 为什么需要 capture：机主重新登录时，如果仍在 inject 模式，h.g() 会立刻把
        # 新会话覆盖回中转里那份旧的，登录永远「不生效」。
        self.mode = (raw.get("mode") or "inject").strip().lower()
        self.agent_key = raw.get("agent_key", "")
        # 客户端接入闸：为空则不校验，兼容老部署
        self.relay_key = raw.get("relay_key", "")

    def base(self) -> str:
        if self.public_base:
            return self.public_base
        host = "127.0.0.1" if self.listen_host in ("0.0.0.0", "::") else self.listen_host
        return "http://%s:%d" % (host, self.listen_port)


# --------------------------------------------------------------------------- #
# 设备身份：全服务唯一，所有客户端共用
# --------------------------------------------------------------------------- #
class DeviceIdentity:
    """服务端只按这一套身份记账，因此无论多少客户端接入，设备位恒为 1。"""

    def __init__(self, cfg: Config, state: dict):
        d = state.setdefault("device", {})
        c = cfg.dev
        d.setdefault("guid", c.get("guid") or secrets.token_hex(16))
        d.setdefault("qimei36", c.get("qimei36") or self._gen_qimei36())
        d.setdefault("model", c.get("model", "PGT-AN10"))
        d.setdefault("brand", c.get("brand", "HUAWEI"))
        d.setdefault("build", c.get("build", "HUAWEIPGT-AN10"))
        d.setdefault("android_id", c.get("android_id") or secrets.token_hex(8))
        d.setdefault("sdk", int(c.get("sdk", 33)))
        d.setdefault("omgid", c.get("omgid") or ("omg" + secrets.token_hex(8)))
        # s4：ckey 里的 136 位设备指纹。真机抓包得来，改一个字节不报错，
        # 但它决定了 ckey 认的是哪台设备，必须与 guid/qimei 同源。
        d.setdefault("s4", c.get("s4", ""))
        self.d = d

    @staticmethod
    def _gen_qimei36() -> str:
        # qimei36 形如 6 位前缀 + 30 位，总长 36 的十六进制串
        return "".join(secrets.choice("0123456789abcdef") for _ in range(36))

    @property
    def guid(self) -> str:
        return self.d["guid"]

    @property
    def qimei36(self) -> str:
        return self.d["qimei36"]

    def ua(self) -> str:
        return UA_TEMPLATE.format(
            sdk=self.d["sdk"], model=self.d["model"], build=self.d["build"]
        )

    def public(self) -> dict:
        return {
            "guid": self.guid,
            "qimei": self.qimei36[:16],
            "qimei36": self.qimei36,
            "model": self.d["model"],
            "brand": self.d["brand"],
            "android_id": self.d["android_id"],
            "sdk": self.d["sdk"],
            "omgid": self.d["omgid"],
            "s4": self.d.get("s4", ""),
        }

    def headers(self) -> dict:
        """所有出站请求统一的设备指纹头。"""
        return {
            "User-Agent": self.ua(),
            "Q-Guid": self.guid,
            "Q-UA2": "QV=3&PL=ADR&PR=QQLive&PP=com.tencent.qqlive&PPVN=9.04.95.32581",
            "X-Device-Id": self.guid,
        }

    # ---- 控制台可编辑 ---- #
    EDITABLE = ("guid", "qimei36", "model", "brand", "build", "android_id", "sdk", "omgid", "s4")

    def update(self, patch: dict):
        for k in self.EDITABLE:
            if k not in patch:
                continue
            v = patch[k]
            if k == "sdk":
                try:
                    self.d["sdk"] = int(v)
                except Exception:
                    continue
                continue
            v = str(v or "").strip()
            if not v:
                continue
            if k in ("guid", "qimei36", "android_id") and not re.fullmatch(r"[0-9a-fA-F]{8,64}", v):
                continue
            if k == "s4" and not re.fullmatch(r"[0-9a-fA-F]{100,200}", v):
                continue
            if k == "omgid" and not v.startswith("omg"):
                v = "omg" + v
            self.d[k] = v

    def regenerate(self):
        self.d["guid"] = secrets.token_hex(16)
        self.d["qimei36"] = self._gen_qimei36()
        self.d["android_id"] = secrets.token_hex(8)
        self.d["omgid"] = "omg" + secrets.token_hex(8)


# --------------------------------------------------------------------------- #
# 会话仓库：持有主账号登录态，供所有客户端共享
# --------------------------------------------------------------------------- #
class SessionStore:
    def __init__(self, state: dict, lock: threading.Lock, pool=None):
        self.state = state
        self.lock = lock
        self.pool = pool
        s = state.setdefault("session", {})
        s.setdefault("fields", {})
        s.setdefault("updated_at", 0)
        s.setdefault("expire_at", 0)
        s.setdefault("last_error", "")

    @staticmethod
    def parse_cookie_string(raw: str) -> dict:
        """把 App 里导出的 cookie 串解析成字段。

        支持格式:
          vqq_appid=..;vqq_openid=..;vqq_access_token=..;vqq_vuserid=..;vqq_vusession=..;vqq_refresh_token=..
        """
        out = {}
        for part in raw.replace("\n", ";").split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            k, v = part.split("=", 1)
            k, v = k.strip(), v.strip()
            if k in COOKIE_FIELDS and v:
                out[k] = v
        return out

    def update(self, fields: dict, ttl_hours: int = 720) -> dict:
        # 能播放的完整凭据统一入池；残缺字段仍按旧方式并入当前会话
        if self.pool is not None and pool_mod.is_usable(pool_mod.normalize(fields)):
            self.pool.add(fields, source="manual", make_primary=True)
            return self.state["session"]
        with self.lock:
            cur = self.state["session"]
            cur["fields"].update({k: v for k, v in fields.items() if v})
            cur["updated_at"] = int(time.time())
            cur["expire_at"] = int(time.time() + ttl_hours * 3600)
            cur["last_error"] = ""
            self._persist_locked()
            return cur

    def fields(self) -> dict:
        # 有账号池时以池内主账号为准，避免镜像漂移
        if self.pool is not None and self.pool.raw():
            return self.pool.active_fields()
        with self.lock:
            return dict(self.state["session"]["fields"])

    def cookie(self) -> str:
        if self.pool is not None and self.pool.raw():
            return self.pool.active_cookie()
        f = self.fields()
        order = [
            "vqq_appid",
            "vqq_openid",
            "vqq_access_token",
            "vqq_vuserid",
            "vqq_vusession",
            "vqq_refresh_token",
        ]
        parts = ["%s=%s" % (k, f.get(k, "")) for k in order if f.get(k)]
        return ";".join(parts)

    def source(self) -> dict:
        """标明会话数据的来源层，供面板区分「池投影」与「旧镜像」。

        账号池非空时 fields()/cookie() 全部代理给池，会话层只是主账号的投影；
        池为空时才回落到 state.session.fields。两种情况下面板看到的结构一样，
        不加标注就无法判断这份数据究竟从哪来。
        """
        if self.pool is None or not self.pool.raw():
            return {
                "source": "legacy",
                "source_hint": "数据来自手动导入的会话",
                "source_id": "",
                "source_is_primary": False,
            }
        pid = self.pool.primary_id()
        act = self.pool.active()
        if not act:
            return {
                "source": "pool",
                "source_hint": "账号池已接管 · 无可用主账号",
                "source_id": "",
                "source_is_primary": False,
            }
        aid = act.get("id", "")
        short = aid.replace("acc_", "")[-5:] or aid[-5:]
        is_primary = bool(pid) and aid == pid
        return {
            "source": "pool",
            "source_hint": "数据来自账号池 · %s #%s"
                           % ("主账号" if is_primary else "回退账号", short),
            "source_id": aid,
            "source_is_primary": is_primary,
        }

    def summary(self) -> dict:
        if self.pool is not None and self.pool.raw():
            out = self.pool.summary()
            out.update(self.source())
            return out
        with self.lock:
            s = self.state["session"]
            f = s["fields"]
            out = {
                "logged_in": bool(f.get("vqq_vuserid") and f.get("vqq_vusession")),
                "vuserid": f.get("vqq_vuserid", ""),
                "openid_tail": (f.get("vqq_openid", "") or "")[-6:],
                "has_refresh_token": bool(f.get("vqq_refresh_token")),
                "updated_at": s["updated_at"],
                "expire_at": s["expire_at"],
                "last_error": s["last_error"],
            }
            out.update(self.source())
            return out

    def mark_error(self, msg: str):
        if self.pool is not None:
            act = self.pool.active()
            if act:
                self.pool.mark_ok(act["id"], False, msg)
                return
        with self.lock:
            self.state["session"]["last_error"] = msg
            self._persist_locked()

    def clear(self):
        if self.pool is not None and self.pool.raw():
            self.pool.clear_all()
            return
        with self.lock:
            cur = self.state["session"]
            cur["fields"] = {}
            cur["updated_at"] = 0
            cur["expire_at"] = 0
            cur["last_error"] = ""
            self._persist_locked()

    def _persist_locked(self):
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STATE_FILE)


# --------------------------------------------------------------------------- #
# 上游调用
# --------------------------------------------------------------------------- #
class Upstream:
    def __init__(self, cfg: Config, dev: DeviceIdentity, sess: SessionStore):
        self.cfg = cfg
        self.dev = dev
        self.sess = sess
        self.ctx = ssl.create_default_context()
        # App 在构造后才把它挂上来（Upstream 里要用账号池/面板日志）。
        # 之前 _inject_identity 直接写 self.app.* 而 Upstream 上根本没有 app 属性，
        # 每次调用都抛 AttributeError 被 except 吞掉，身份注入从未真正执行。
        self.app = None
        self.getinfo_url = cfg.upstream.get(
            "getinfo", "https://vv.video.qq.com/getinfo"
        )
        self.appver = cfg.upstream.get("appver", DEFAULT_APPVER)

    def _open(self, req: urllib.request.Request, timeout=15):
        return urllib.request.urlopen(req, timeout=timeout, context=self.ctx)

    def get(self, url: str, extra_headers: dict | None = None, timeout=15) -> bytes:
        h = self.dev.headers()
        h["Cookie"] = self.sess.cookie()
        if extra_headers:
            h.update(extra_headers)
        req = urllib.request.Request(url, headers=h, method="GET")
        with self._open(req, timeout) as r:
            return r.read()

    # ---------------- 转发模式：客户端出 cKey，服务端只注入会员 cookie ---------------- #
    # 需要强制归一化的身份字段：客户端自称什么一律覆盖成账号池里的真身。
    # 上游以表单参数优先于 Cookie，不覆盖就会出现「Cookie 是会员、返回 login=-2」。
    _IDENT_FIELDS = ("vuserid", "vusession", "openid", "access_token",
                     "is_login", "login_type", "main_login")

    def _inject_identity(self, body: bytes) -> bytes:
        """把会员身份写进 getvinfo 表单（强制归一化，不只是填空）。

        为什么必须强制：全新安装的 App 自认为未登录，表单里带 vuserid=0 / is_login=0 /
        login_type=0 这类字段；上游以表单为准，于是即使 Cookie 是会员，返回也是
        login=-2、fhd lmt=3（要付费），表现为播放时弹「开通VIP会员」。

        做法：只对身份字段做「等长文本替换或追加」，cKey 等签名相关参数一字不动，
        也不整体重新编码（避免破坏 URL 编码与签名）。
        """
        try:
            # 直接从账号池字段取，不要从 cookie 串里取：cookie() 只拼 vqq_* 六个键，
            # main_login（vqq/微信/wx）这类非 vqq_ 前缀的字段永远拿不到，
            # 导致 main_login 注入被跳过，上游按"未登录"处理，返回 login=-2。
            fld = {}
            try:
                fld = self.sess.fields() or {}
            except Exception:  # noqa: BLE001
                fld = {}
            if not fld:
                for kv in self.sess.cookie().split(";"):
                    if "=" in kv:
                        k, v = kv.strip().split("=", 1)
                        fld[k] = v
            uid = fld.get("vqq_vuserid") or fld.get("vuserid") or ""
            ses = fld.get("vqq_vusession") or fld.get("vusession") or ""
            oid = fld.get("vqq_openid") or ""
            atk = fld.get("vqq_access_token") or ""
            mln = fld.get("main_login") or ""
            # 诊断：注入前的关键字段（uid 为空就会整段跳过，上游按未登录处理）
            try:
                print("[IDENT] uid=%s ses_len=%d atk_len=%d oid=%s fld_keys=%s"
                      % (uid[:12] or "-", len(ses), len(atk), (oid[:8] or "-"),
                         ",".join(sorted(fld.keys()))[:120]), flush=True)
            except Exception:  # noqa: BLE001
                pass
            if not mln:
                # 主账号可能缺 main_login（入池时未带），同 uid 的其它账号里有就借用
                try:
                    for _a in (self.sess.pool.raw() if self.sess.pool else []):
                        _f = _a.get("fields") or {}
                        if (_f.get("vqq_vuserid") or "") == uid and _f.get("main_login"):
                            mln = _f["main_login"]
                            break
                except Exception:  # noqa: BLE001
                    pass
            if not mln:
                mln = "vqq"
            if not uid:
                return body

            want = {
                "vuserid": uid,
                "vusession": ses,
                "openid": oid,
                "access_token": atk,
                "is_login": "1",
                "login_type": "1",
                "main_login": mln,
            }
            txt = body.decode("utf-8", "replace")
            before = {}
            changed = []

            # 强制明文响应：客户端用 otype=ojson + encryptVer=4.2 请求，上游会回
            # {"anc": "..."} 这种加密信封，字段改写一条都命中不了 —— 表现为
            # 「有的剧能过试看、有的剧必停在试看结束」。实测同一客户端在 otype=json
            # 时拿到的是明文 vl/vi/ui 结构，播放器照常解析，所以这里统一降级成明文。
            # 开关：/opt/member-relay/relay/plainjson 存在时生效（默认存在）。
            if os.path.exists(os.path.join(HERE, "plainjson")):
                if "otype=ojson" in txt:
                    txt = txt.replace("otype=ojson", "otype=json")
                    changed.append("otype:ojson->json")
                # 注意：不要再删 encryptVer。实测同时删掉 encryptVer 会被上游直接
                # 判成坏请求（em=85 exem=-12「播放错误，请尝试重启应用」），
                # 只改 otype 才有机会拿到明文。

            # JSON 请求体（otype=json 时 App 会这么发）：字段名带引号，表单那套
            # `vuserid=` 的替换一条也命中不了，上游就一直按未登录返回 login=-2，
            # 表现为「能出流但播放器仍弹开通VIP」。这里按文本替换，不重新序列化，
            # 避免改动字段顺序导致 cKey 之外的校验失败。
            if txt.lstrip().startswith("{"):
                for name in self._IDENT_FIELDS:
                    val = want.get(name) or ""
                    if not val:
                        continue
                    num = name in ("is_login", "login_type")
                    lit = str(val) if num else '"%s"' % str(val).replace('"', '\\"')
                    pat = re.compile(r'"' + re.escape(name) + r'"\s*:\s*'
                                     r'("(?:[^"\\]|\\.)*"|-?\d+|null|true|false)')
                    m = pat.search(txt)
                    if m:
                        before[name] = m.group(1)[:32]
                        if m.group(1) != lit:
                            txt = txt[:m.start(1)] + lit + txt[m.end(1):]
                            changed.append(name)
                    else:
                        before[name] = "(缺失)"
                        i = txt.rstrip().rfind("}")
                        if i > 0:
                            head = txt[:i].rstrip()
                            sep = "" if head.endswith("{") else ","
                            txt = head + sep + '"%s":%s' % (name, lit) + txt[i:]
                            changed.append(name)
                if changed and self.app is not None:
                    self.app.panel.log(
                        "vinfo",
                        "身份归一化(JSON) 原[%s] -> 改[%s] uid=%s"
                        % (" ".join("%s=%s" % (k, before.get(k, "-"))
                                    for k in self._IDENT_FIELDS),
                           ",".join(changed), uid),
                        "warn")
                try:
                    print("[IDENT-JSON] len=%d changed=%d keys_hit=%s"
                          % (len(txt), len(changed),
                             ",".join(sorted(before.keys()))[:100] or "-"), flush=True)
                except Exception:  # noqa: BLE001
                    pass
                return txt.encode("utf-8")

            for name in self._IDENT_FIELDS:
                val = want.get(name) or ""
                if not val:
                    continue
                pat = re.compile(r"(?:^|&)" + re.escape(name) + r"=([^&]*)")
                m = pat.search(txt)
                enc = urllib.parse.quote(str(val), safe="")
                if m:
                    cur = m.group(1)
                    before[name] = cur[:32]
                    if cur != enc:
                        txt = txt[:m.start(1)] + enc + txt[m.end(1):]
                        changed.append(name)
                else:
                    before[name] = "(缺失)"
                    txt += "&" + name + "=" + enc
                    changed.append(name)

            if changed and self.app is not None:
                self.app.panel.log(
                    "vinfo",
                    "身份归一化 原[%s] -> 改[%s] uid=%s"
                    % (" ".join("%s=%s" % (k, before.get(k, "-")) for k in self._IDENT_FIELDS),
                       ",".join(changed), uid),
                    "warn")
            try:
                print("[IDENT-FORM] len=%d changed=%d %s"
                      % (len(txt), len(changed),
                         " ".join("%s:%s->%s" % (k, before.get(k, "-")[:14],
                                                 "set" if k in changed else "keep")
                                  for k in self._IDENT_FIELDS)), flush=True)
            except Exception:  # noqa: BLE001
                pass
            return txt.encode("utf-8")
        except Exception as _e:  # noqa: BLE001
            try:
                print("[IDENT] FAIL %s: %s" % (type(_e).__name__, _e), flush=True)
            except Exception:  # noqa: BLE001
                pass
            return body

    def getvinfo_forward(self, body: bytes | str, client_headers: dict | None = None,
                         keep_raw: bool = False) -> dict:
        """把客户端抓到的 getvinfo 表单原样转发，替换 Cookie 并补全会话身份。

        cKey 是 per-vid 的 native 签名，服务端无法预生成，只能由客户端（被 Hook 的 App）
        生成后带上来；relay 负责换成池里的会员凭据再发出去。
        """
        if isinstance(body, str):
            body = body.encode("utf-8")
        body = self._inject_identity(body)
        if self.cfg.mock:
            return self._mock_vinfo(body)

        url = self.cfg.upstream.get("getvinfo") or DEFAULT_VINFO_URL
        # 诊断：对比「账号池当前账号」与「session_blob 自动续期会话」是不是同一份凭据。
        # 两者 uid 相同但 token 可能不同（池里那份是旧快照），会员态就会不一致。
        _ck_pool = self.sess.cookie()
        _ck_blob = ""
        try:
            with open(SESSION_BLOB, "r", encoding="utf-8") as _bf:
                _ck_blob = rsv.cookie_from_blob(json.loads(_bf.read())) or ""
        except Exception:  # noqa: BLE001
            _ck_blob = ""
        if os.path.exists(os.path.join(HERE, "ckdiff")):
            def _sig(_c):
                _d = dict(_x.split("=", 1) for _x in _c.split(";") if "=" in _x)
                _v = _d.get("vqq_vusession") or _d.get("vusession") or ""
                return "%s/%s" % (_d.get("vqq_vuserid") or _d.get("vuserid") or "?",
                                  _v[:12] + ".." + _v[-6:] if len(_v) > 20 else _v)
            print("[CKDIFF] pool=%s blob=%s same=%s"
                  % (_sig(_ck_pool), _sig(_ck_blob), _ck_pool == _ck_blob), flush=True)
        if os.path.exists(os.path.join(HERE, "blobck")) and _ck_blob:
            _ck_pool = _ck_blob
        h = {
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": self.cfg.upstream.get("vinfo_ua", "qqlive"),
            "Cookie": _ck_pool,
            "Accept-Encoding": "gzip",
        }
        # 透传对端必需的身份头，避免上游按指纹拒绝
        for k in ("Q-Guid", "Q-UA2", "X-Device-Id", "User-Agent"):
            v = (client_headers or {}).get(k)
            if v and k != "User-Agent":
                h[k] = v
        t0 = time.time()
        req = urllib.request.Request(url, data=body, headers=h, method="POST")
        with self._open(req, 25) as r:
            raw = r.read()
            enc = (r.headers.get("Content-Encoding") or "").lower()
        if raw[:2] == b"\x1f\x8b" or "gzip" in enc:
            raw = gzip.decompress(raw)
        elif "deflate" in enc:
            raw = zlib.decompress(raw)
        text = raw.decode("utf-8", "replace")
        ms = int((time.time() - t0) * 1000)
        out = parse_vinfo(text, video_id=_form_get(body, "vid"))
        out["ms"] = ms
        if keep_raw:
            out["raw_text"] = text
        return out

    def getinfo(self, vid: str, defn: str = "hd", fmt: str = "m3u8") -> dict:
        if self.cfg.mock:
            return self._mock_getinfo(vid, defn, fmt)
        q = {
            "vids": vid,
            "platform": "11001",
            "charge": "0",
            "otype": "json",
            "defn": defn,
            "defnpayver": "1",
            "spsrt": "1",
            "fmt": fmt,
            "guid": self.dev.guid,
            "appver": self.appver,
            "_appver": self.appver,
            "cKey": "CKey",
            "clip": "4",
        }
        url = self.getinfo_url + "?" + urllib.parse.urlencode(q)
        raw = self.get(url).decode("utf-8", "replace")
        raw = raw.strip()
        if raw.startswith("QZOutputJson="):
            raw = raw[len("QZOutputJson="):]
        raw = raw.rstrip(";")
        data = json.loads(raw)
        return self._normalize(data, vid, fmt)

    def checktime(self) -> dict:
        """轻量探测：确认出站连通性、以及请求头/身份是否被上游接受。"""
        if self.cfg.mock:
            return {"ok": True, "msg": "mock 模式跳过探测", "ms": 0}
        t0 = time.time()
        url = ("https://vv.video.qq.com/checktime?otype=json&appver=%s&guid=%s"
               % (self.appver, self.dev.guid))
        raw = self.get(url).decode("utf-8", "replace").strip()
        ms = int((time.time() - t0) * 1000)
        if raw.startswith("QZOutputJson="):
            raw = raw[len("QZOutputJson="):]
        raw = raw.rstrip(";")
        data = json.loads(raw)
        return {"ok": bool(data.get("t") or data.get("s")), "ms": ms, "t": data.get("t")}

    @staticmethod
    def _normalize(data: dict, vid: str, fmt: str) -> dict:
        vi = (data.get("vl") or {}).get("vi") or []
        if not vi:
            return {"ok": False, "msg": data.get("em") or "no vi", "raw": data}
        item = vi[0]
        fn = item.get("fn", "")
        vkey = (item.get("vkey") or "")
        urls = []
        for ui in (item.get("ul") or {}).get("ui") or []:
            u = ui.get("url", "")
            if not u:
                continue
            full = u + fn
            if fmt == "m3u8":
                full += "?vkey=" + vkey if vkey else ""
            urls.append({"url": full, "br": ui.get("br", 0), "wh": ui.get("wh", "")})
        return {
            "ok": True,
            "vid": vid,
            "fn": fn,
            "vkey": vkey,
            "fmt": fmt,
            "urls": urls,
            "duration": item.get("td", 0),
            "raw": None,
        }

    def _mock_vinfo(self, body: bytes) -> dict:
        """转发模式的本地假数据，用于验证链路与面板统计。"""
        base = self.cfg.base()
        vid = _form_get(body, "vid") or "mockvid"
        return {
            "ok": True,
            "em": "0",
            "vid": vid,
            "fn": vid + ".ts",
            "duration": 60,
            "tiers": [
                {"name": "hd", "cname": "标清;(480P)", "resolution": "480P", "bandwidth": "747876", "defn": "hd"},
                {"name": "shd", "cname": "准高清;(720P)", "resolution": "720P", "bandwidth": "1580789", "defn": "shd"},
            ],
            "urls": [{"url": base + "/_mock/index.m3u8", "br": "204", "vt": "2780", "wh": "1280x720"}],
            "raw_text": None,
            "ms": 0,
        }

    def _mock_getinfo(self, vid: str, defn: str, fmt: str) -> dict:
        """本地自测用假数据，不联网。"""
        base = self.cfg.base()
        return {
            "ok": True,
            "vid": vid,
            "fn": vid + ".m3u8",
            "vkey": "MOCKVKEY",
            "fmt": "m3u8",
            "duration": 60,
            "urls": [{"url": base + "/_mock/index.m3u8", "br": 2000, "wh": "1920x1080"}],
            "raw": None,
        }


# --------------------------------------------------------------------------- #
# 播放会话：sid -> 上游资源
# --------------------------------------------------------------------------- #
class PlayRegistry:
    def __init__(self):
        self._m = {}
        self._lock = threading.Lock()

    def put(self, payload: dict) -> str:
        sid = secrets.token_urlsafe(9)
        payload["t"] = time.time()
        with self._lock:
            self._m[sid] = payload
            if len(self._m) > 512:
                for k in list(self._m)[:128]:
                    self._m.pop(k, None)
        return sid

    def get(self, sid: str):
        with self._lock:
            e = self._m.get(sid)
            if e is not None:
                e["t"] = time.time()      # 每次访问续期，长播放不会被判为不活跃
            return e

    def active(self, window: int = 45) -> int:
        """近窗口内仍在拉流的分片会话数，用于并发控制与在线统计。

        窗口取 45s：既大于常规分片间隔（2~10s），又不会把已停播的会话长时间算作占用。
        """
        now = time.time()
        with self._lock:
            return sum(1 for v in self._m.values() if now - float(v.get("t", 0)) < window)


# --------------------------------------------------------------------------- #
# HTTP 服务
# --------------------------------------------------------------------------- #
class App:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.lock = threading.RLock()   # 可重入：配对提交会在持锁状态下再次写入账号池
        self.state = self._load_state()
        self.dev = DeviceIdentity(cfg, self.state)
        self.pool = pool_mod.AccountPool(self.state, self.lock, self._persist)
        self.sess = SessionStore(self.state, self.lock, self.pool)
        self.panel = Panel(HERE, self.state, self._persist)
        self.up = Upstream(cfg, self.dev, self.sess)
        self.up.app = self
        self.plays = PlayRegistry()
        self._persist()
        self.panel.log("system", "服务启动 · 监听 %s:%d" % (cfg.listen_host, cfg.listen_port))

    def _load_state(self) -> dict:
        if os.path.exists(STATE_FILE):
            try:
                with open(STATE_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {"device": {}, "session": {}}

    def _persist(self):
        with self.lock:
            tmp = STATE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.state, f, ensure_ascii=False, indent=2)
            os.replace(tmp, STATE_FILE)

    # ---------------- 指标采集 ----------------
    def track(self, path: str, ok: bool = True):
        """按路由归类计数；分片流量单独统计，避免把请求数刷爆。"""
        if path.startswith("/s/"):
            self.panel.stats.bump("stream", ok)
            return
        if path.startswith("/panel") or path.startswith("/status") or path == "/health":
            return
        self.panel.stats.bump("play" if path == "/play" else "req", ok)
        # 计数变化较快，节流落盘，避免每个请求都写文件
        now = time.time()
        if now - getattr(self, "_last_flush", 0) > 5:
            self._last_flush = now
            try:
                self._persist()
            except Exception:
                pass

    def panel_overview(self) -> dict:
        o = self.panel.overview()
        o["series"] = self.panel.stats.series(24)
        sess = self.sess.summary()
        sess["cookie_masked"] = mask_cookie(self.sess.cookie())
        o["session"] = sess
        o["server"] = {
            "listen": "%s:%d" % (self.cfg.listen_host, self.cfg.listen_port),
            "base": self.cfg.base(),
            "upstream": self.cfg.upstream.get("getinfo", ""),
            "getvinfo": self.cfg.upstream.get("getvinfo", DEFAULT_VINFO_URL),
            "api_host": self.cfg.upstream.get("api_host", ""),
            "appver": self.cfg.upstream.get("appver", DEFAULT_APPVER),
            "mock": self.cfg.mock,
        }
        o["active_plays"] = self.plays.active()
        return o


class Handler(BaseHTTPRequestHandler):
    app: App = None  # type: ignore
    server_version = "member-relay/1.0"

    # ---------------- 工具 ---------------- #
    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    protocol_version = "HTTP/1.1"

    def _send(self, code: int, body: bytes, ctype="application/json; charset=utf-8",
              extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code: int, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _read_body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _admin_ok(self) -> bool:
        """未配置 admin_token 时不再默认放行，退回控制台会话鉴权。"""
        legacy = self.app.cfg.admin_token
        if legacy:
            got = self.headers.get("X-Admin-Token", "")
            return bool(got) and secrets.compare_digest(got, legacy)
        return self._panel_auth()

    # ---------------- 路由 ---------------- #
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        p = urllib.parse.urlparse(self.path)
        path, q = p.path, urllib.parse.parse_qs(p.query)
        self._qs = q
        ok = True
        try:
            # 全透明拦截：手机 hosts 把 *.video.qq.com 指到本机，native 用
            # https://vv6.video.qq.com/getvinfo 这类**原始地址**直接打过来。
            # 这条分支按 Host 还原上游，查询串、路径、方法全部原样透传，
            # native 侧观察不到任何差异（域名/SNI/端口/路径都是真的）。
            _host = (self.headers.get("Host") or "").split(":")[0].strip().lower()
            if _host.endswith(".video.qq.com") and path in (
                    "/getvinfo", "/checktime", "/batchvinfo", "/vinfocheck"):
                print("[HOSTPASS] %s %s%s" % (self.command, _host, path), flush=True)
                return self._vinfo_proxy(target=_host, rest=path,
                                         raw_only=os.path.exists(os.path.join(HERE, "nativeraw")),
                                         pass_q=True)
            if path == "/health":
                return self._json(200, self._health())
            if path == "/__session":
                # 下发客户端登录态：改造版客户端启动时拉这份 JSON，
                # 通过反射写进 App 自己的登录管理器，让原生播放器带上会员身份。
                return self._session_blob()
            if path in ("/panel", "/panel/"):
                # 支持 /panel?token=<admin_token> 直达，便于书签与脚本化访问
                legacy = self.app.cfg.admin_token
                tk = q.get("token", [""])[0]
                if legacy and tk and secrets.compare_digest(tk, legacy):
                    tok = self.app.panel.auth_store.issue("token-link")
                    # 保留 token 之外的查询参数（例如 pair=1 直达配对弹窗）
                    rest = [(k, v) for k, vs in q.items() if k != "token" for v in vs]
                    loc = "/panel" + (("?" + urllib.parse.urlencode(rest)) if rest else "")
                    return self._send(302, b"", "text/plain", {
                        "Location": loc,
                        "Set-Cookie": "%s=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d"
                                      % (SESSION_COOKIE, tok or "", 12 * 3600),
                    })
                return self._static("index.html", "text/html; charset=utf-8")
            if path in ("/app", "/app/"):
                return self._static("app/index.html", "text/html; charset=utf-8")
            if path.startswith("/app/"):
                rel = path[len("/app/"):]
                if rel and ".." not in rel and rel.count("/") == 0:
                    return self._static("app/" + rel, "text/html; charset=utf-8")
            if path in ("/status", "/status/"):
                return self._static("status.html", "text/html; charset=utf-8")
            if path == "/status-api":
                return self._status_api()
            if path.startswith("/join/"):
                return self._join(path)
            if path == "/pair/pending":
                return self._pair_pending()
            if path == "/pair/whoami":
                return self._json(200, {"ok": True, "ts": int(time.time())})
            if path.startswith("/panel-api"):
                if not self._panel_auth():
                    return self._panel_401()
                return self._panel_get(path[len("/panel-api"):], q)
            if path == "/bootstrap":
                return self._bootstrap()
            if path == "/admin/session":
                if not self._admin_ok():
                    return self._json(403, {"ok": False, "msg": "bad token"})
                return self._json(200, {"ok": True, "session": self.app.sess.summary()})
            if path in ("/v", "/c", "/b", "/n"):
                # native（libtvkplayer.so）取流入口。so 里原本写死
                # https://vv6.video.qq.com/getvinfo|checktime?|batchvinfo 等，
                # 我们把字符串改写成这几个短路径（长度不够，只能用 24~32 字节）。
                # /n = vinfocheck：取流后上游会校验片单，之前漏了这条，native
                # 校验时直连真上游、跟我们回的片单对不上，于是报网络异常。
                if (q.get("k", [""])[0] or "") != NATIVE_TOKEN:
                    return self._json(403, {"ok": False, "msg": "bad native token"})
                _tgt, _rest = {
                    "/v": ("vv6.video.qq.com", "/getvinfo"),
                    "/c": ("vv6.video.qq.com", "/checktime"),
                    "/b": ("vv6.video.qq.com", "/batchvinfo"),
                    "/n": ("svv.video.qq.com", "/vinfocheck"),
                }[path]
                return self._vinfo_proxy(
                    target=_tgt,
                    rest=_rest,
                    raw_only=os.path.exists(os.path.join(HERE, "nativeraw")))
            if path == "/play":
                # 老接口已下线：没有 cKey 一定拿不到流，直接给出可执行的指引
                if not self.app.cfg.mock:
                    return self._json(400, {
                        "ok": False,
                        "msg": "需要客户端提交含 cKey 的 getvinfo 表单",
                        "hint": "改用 POST /play，Content-Type: application/x-www-form-urlencoded，"
                                "body 为 App 生成的 getvinfo 原始表单（含 vid 与 cKey）",
                        "detail": "vv.video.qq.com/getinfo 已被上游下线（恒返回 em=85）",
                    })
                return self._play(
                    q.get("vid", [""])[0],
                    q.get("defn", [""])[0],
                    q.get("fmt", ["m3u8"])[0],
                )
            if path == "/watch":
                return self._watch_page(q.get("vid", [""])[0], q.get("key", [""])[0])
            if path.startswith("/w/") and path.endswith(".m3u8"):
                return self._watch_m3u8(path[len("/w/"):-len(".m3u8")],
                                        q.get("defn", ["fhd"])[0])
            if path.startswith("/k/") and path.endswith(".m3u8"):
                return self._key_m3u8(path[len("/k/"):-len(".m3u8")])
            if path.startswith("/d/") and path.endswith(".m3u8"):
                return self._direct_m3u8(path[len("/d/"):-len(".m3u8")],
                                         q.get("defn", ["fhd"])[0])
            if path.startswith("/w/") and "/seg/" in path:
                m = re.match(r"^/w/([^/]+)/seg/(\d+)$", path)
                if not m:
                    return self._json(404, {"ok": False, "msg": "bad seg path"})
                return self._watch_seg(m.group(1), int(m.group(2)))
            if path.startswith("/local/"):
                return self._local_media(path[len("/local/"):])
            if path in ("/local", "/local/"):
                items = []
                try:
                    for fn in sorted(os.listdir(MEDIA_DIR)):
                        fp = os.path.join(MEDIA_DIR, fn)
                        if os.path.isfile(fp) and fn.lower().endswith((".mp4", ".m4v")):
                            items.append({"name": fn, "size": os.path.getsize(fp),
                                          "url": "/local/" + urllib.parse.quote(fn)})
                except OSError:
                    pass
                return self._json(200, {"ok": True, "count": len(items), "list": items})
            if path == "/ingest":
                return self._ingest(q)
            if path in ("/streams", "/streams/"):
                return self._streams_list()
            if path.startswith("/hls/"):
                return self._serve_abs_m3u8(path)
            if path.startswith("/p/"):
                return self._serve_proxy_m3u8(path)
            if path.startswith("/s/"):
                return self._stream(path)
            if path.startswith("/ts/"):
                return self._ts_proxy(path)
            if path.startswith("/web/"):
                return self._web_static(path)
            if path == "/api/defns":
                return self._api_defns(q)
            if path.startswith("/api/"):
                return self._proxy(path[len("/api"):], q)
            if path.startswith("/__ad/"):
                return self._send(200, AD_PIXEL, "image/gif")
            if path.startswith("/__vinfo"):
                return self._vinfo_proxy()
            if path.startswith("/__pb/"):
                return self._pb_proxy()
            if path.startswith("/_mock/"):
                return self._mock_stream(path)
            return self._json(404, {"ok": False, "msg": "not found"})
        except urllib.error.HTTPError as e:
            ok = False
            return self._json(502, {"ok": False, "msg": "upstream %s" % e.code})
        except Exception as e:  # noqa: BLE001
            ok = False
            return self._json(500, {"ok": False, "msg": "%s: %s" % (type(e).__name__, e)})
        finally:
            try:
                self.app.track(path, ok)
            except Exception:
                pass

    def do_POST(self):
        p = urllib.parse.urlparse(self.path)
        path = p.path
        self._qs = urllib.parse.parse_qs(p.query)
        try:
            # 全透明拦截（POST 版）：见 do_GET 里同名分支的说明
            _host = (self.headers.get("Host") or "").split(":")[0].strip().lower()
            if _host.endswith(".video.qq.com") and path in (
                    "/getvinfo", "/checktime", "/batchvinfo", "/vinfocheck"):
                print("[HOSTPASS] %s %s%s" % (self.command, _host, path), flush=True)
                return self._vinfo_proxy(target=_host, rest=path,
                                         raw_only=os.path.exists(os.path.join(HERE, "nativeraw")),
                                         pass_q=True)
            if path.startswith("/join/") and path.endswith("/submit"):
                return self._join_submit(path)
            if path.startswith("/panel-api"):
                return self._panel_post(path[len("/panel-api"):])
            if path == "/play":
                return self._play_forward()
            if path.startswith("/__vinfo"):
                return self._vinfo_proxy()
            if path in ("/v", "/c", "/b"):
                # native（libtvkplayer.so）取流入口，POST 版
                if (self._qs.get("k", [""])[0] or "") != NATIVE_TOKEN:
                    return self._json(403, {"ok": False, "msg": "bad native token"})
                return self._vinfo_proxy(
                    target="vv6.video.qq.com",
                    rest={"/v": "/getvinfo", "/c": "/checktime", "/b": "/batchvinfo"}[path],
                    raw_only=os.path.exists(os.path.join(HERE, "nativeraw")))
            if path.startswith("/__pb/"):
                return self._pb_proxy()
            if path == "/__report":
                return self._session_report()
            if path == "/__refresh":
                # 手动强制续期（排查用）：POST /__refresh，需 X-Relay-Key
                if not self._relay_key_ok():
                    return self._json(403, {"ok": False, "msg": "bad relay key"})
                r = sess_refresh.ensure_fresh(
                    SESSION_BLOB, SESSION_META, force=True,
                    device={"guid": self.app.dev.guid, "qimei36": self.app.dev.qimei36})
                self.app.panel.log("session", "手动续期 %s %s"
                                   % (r.get("action"), r.get("msg") or ""))
                return self._json(200 if r.get("ok") else 502, r)
            if path == "/agent/session":
                # 机主设备（capture 模式）把 App 里真实的登录会话自动上报回来。
                # 用途：重新登录后中转立刻拿到新会话，不用再手动扫码/贴 cookie。
                key = self.app.cfg.agent_key
                got = self.headers.get("X-Agent-Key", "")
                if not key or not got or not secrets.compare_digest(got, key):
                    return self._json(403, {"ok": False, "msg": "bad agent key"})
                raw = self._read_body().decode("utf-8", "replace")
                fields = SessionStore.parse_cookie_string(raw)
                if not fields:
                    return self._json(400, {"ok": False, "msg": "no valid cookie fields"})
                old = self.app.sess.summary().get("vuserid", "")
                new = fields.get("vqq_vuserid") or fields.get("vuserid", "")
                self.app.sess.update(fields)
                self.app.panel.log("session",
                                   "agent 上报会话 vuserid=%s%s"
                                   % (new, "" if old in ("", new) else "（原 %s）" % old))
                return self._json(200, {"ok": True, "vuserid": new,
                                        "session": self.app.sess.summary()})
            if path == "/admin/session":
                if not self._admin_ok():
                    return self._json(403, {"ok": False, "msg": "bad token"})
                raw = self._read_body().decode("utf-8", "replace")
                fields = SessionStore.parse_cookie_string(raw)
                if not fields:
                    return self._json(400, {"ok": False, "msg": "no valid cookie fields"})
                self.app.sess.update(fields)
                self.app.panel.log("session", "会话已通过 admin 接口更新")
                return self._json(200, {"ok": True, "session": self.app.sess.summary()})
            return self._json(404, {"ok": False, "msg": "not found"})
        except Exception as e:  # noqa: BLE001
            return self._json(500, {"ok": False, "msg": str(e)})

    # ---------------- 扫码配对（手机侧，无需后台登录） ---------------- #
    def _join_base(self) -> str:
        """二维码里放的地址必须手机能访问，优先用后台当前使用的 Host。"""
        host = (self.headers.get("Host") or "").strip()
        if host:
            return "http://" + host
        return self.app.cfg.base()

    def _join(self, path: str):
        rest = path[len("/join/"):].strip("/")
        if rest.endswith("/state"):
            tok = rest[: -len("/state")]
            p = self.app.pool.pair_get(tok)
            if not p:
                return self._json(404, {"ok": False, "state": "unknown"})
            out = {"ok": True, "state": p["status"], "exp": p["exp"]}
            if p["status"] == "done":
                acc = self.app.pool.get(p.get("account_id", ""))
                out["label"] = (acc or {}).get("label", "")
            return self._json(200, out)
        return self._static("join.html", "text/html; charset=utf-8")

    def _join_submit(self, path: str):
        rest = path[len("/join/"):]
        tok = rest[: -len("/submit")].strip("/")
        raw = self._read_body().decode("utf-8", "replace")
        body = {}
        try:
            body = json.loads(raw) if raw.strip().startswith("{") else {}
        except Exception:
            body = {}
        cookie_raw = str(body.get("cookie") or "") or raw
        fields = SessionStore.parse_cookie_string(cookie_raw)
        if not fields:
            # 常见情况：App 未登录，cookie 壳在但值为空
            hint = ("cookie 字段都是空值，说明该机腾讯视频还没登录"
                    if "vqq_vusession=" in cookie_raw
                    else "没有识别到有效 cookie 字段")
            return self._json(400, {"ok": False, "msg": hint})
        dev = {
            "guid": str(body.get("guid") or self.headers.get("X-Client-Guid") or ""),
            "model": str(body.get("model") or self.headers.get("X-Client-Model") or ""),
            "brand": str(body.get("brand") or self.headers.get("X-Client-Brand") or ""),
        }
        by = str(body.get("client") or self.headers.get("X-Relay-Client") or "web")
        try:
            r = self.app.pool.pair_submit(tok, fields, dev, by)
        except ValueError as e:
            return self._json(400, {"ok": False, "msg": str(e)})
        self.app.panel.log(
            "account", "扫码入池 · %s · 来自 %s" % (r.get("label", ""), by))
        return self._json(200, {"ok": True, **r})

    def _pair_pending(self):
        """客户端轮询：有没有正在等我上报 cookie 的配对。"""
        qs = getattr(self, "_qs", {}) or {}
        code = (qs.get("code", [""])[0] or self.headers.get("X-Access-Code", "")).strip()
        ident = {
            "guid": self.headers.get("X-Client-Guid", "") or qs.get("cguid", [""])[0],
            "qimei36": self.headers.get("X-Client-Qimei", ""),
            "model": self.headers.get("X-Client-Model", ""),
            "brand": self.headers.get("X-Client-Brand", ""),
            "sdk": self.headers.get("X-Client-Sdk", ""),
        }
        allowed, _dev, reason = self.app.panel.gate_check(
            ident, code, self._client_ip(), self.headers.get("User-Agent", ""),
            self.headers.get("X-Relay-Client", ""))
        if not allowed:
            return self._json(403, {"ok": False, "msg": reason})
        return self._json(200, {
            "ok": True,
            "pending": self.app.pool.pair_pending(),
            "base": self._join_base(),
        })

    # ---------------- 面板辅助 ---------------- #
    def _cookie(self, name: str) -> str:
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return ""

    def _panel_auth(self) -> bool:
        tok = self._cookie(SESSION_COOKIE)
        if tok and self.app.panel.auth_store.auth(tok):
            return True
        legacy = self.app.cfg.admin_token
        if legacy:
            got = self.headers.get("X-Admin-Token", "")
            if got and secrets.compare_digest(got, legacy):
                return True
        return False

    def _panel_401(self):
        return self._json(401, {"ok": False, "msg": "unauthorized"})

    def _client_ip(self) -> str:
        xff = self.headers.get("X-Forwarded-For", "")
        if xff:
            return xff.split(",")[0].strip()
        return self.client_address[0] if self.client_address else ""

    def _local_media(self, name: str):
        """提供 App 内下载后落在本机 media/ 的离线片源，支持 Range 以便拖动进度。

        这些文件来自 App 内「下载」产物（逐个分片按 index 顺序拼接，见 tools/pack_download.py），
        不依赖 cKey / token / 登录态，所以可直接给未登录方向播放。
        """
        name = urllib.parse.unquote(name)
        if not name or "/" in name or "\\" in name or ".." in name:
            return self._json(400, {"ok": False, "msg": "bad name"})
        path = os.path.join(MEDIA_DIR, name)
        if not os.path.isfile(path):
            return self._json(404, {"ok": False, "msg": "media not found", "file": name})
        size = os.path.getsize(path)
        ctype = "video/mp4" if name.lower().endswith((".mp4", ".m4v")) else "application/octet-stream"
        rng = (self.headers.get("Range") or "").strip()
        start, end = 0, size - 1
        partial = False
        if rng.startswith("bytes="):
            spec = rng[6:].split(",")[0].strip()
            a, _, b = spec.partition("-")
            try:
                if a:
                    start = int(a)
                    if b:
                        end = min(int(b), size - 1)
                elif b:  # 后缀写法 bytes=-N
                    start = max(0, size - int(b))
                partial = True
            except ValueError:
                start, end, partial = 0, size - 1, False
        if start > end or start >= size:
            return self._send(416, b"", "text/plain", {"Content-Range": "bytes */%d" % size})
        length = end - start + 1
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Access-Control-Allow-Origin", "*")
        if partial:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with open(path, "rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(262144, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _static(self, rel: str, ctype: str):
        path = os.path.join(PANEL_DIR, rel)
        try:
            with open(path, "rb") as f:
                body = f.read()
        except OSError:
            return self._json(404, {"ok": False, "msg": "panel asset missing: " + rel})
        return self._send(200, body, ctype, {"Cache-Control": "no-store"})

    def _status_api(self):
        o = self.app.panel_overview()
        self._json(200, {
            "ok": True,
            "uptime": o["uptime"],
            "today": o["today"],
            "rate": o["rate"],
            "devices": {"online": o["devices"]["online"], "total": o["devices"]["total"]},
            "session": {"logged_in": o["session"]["logged_in"]},
            "ts": int(time.time()),
        })

    # ---------------- 面板 API：读 ---------------- #
    def _panel_get(self, sub: str, q: dict):
        app, panel = self.app, self.app.panel
        if sub in ("/overview", "/overview/"):
            o = app.panel_overview()
            o["ok"] = True
            return self._json(200, o)
        if sub == "/devices":
            return self._json(200, {
                "ok": True,
                "list": panel.registry.list(q.get("q", [""])[0], q.get("status", [""])[0]),
                "counts": panel.registry.counts(),
            })
        if sub == "/session":
            s = app.sess.summary()
            s["cookie_masked"] = mask_cookie(app.sess.cookie())
            return self._json(200, {"ok": True, "session": s})
        if sub == "/accounts":
            return self._json(200, {
                "ok": True,
                "list": app.pool.public(),
                "summary": app.pool.summary(),
            })
        if sub.startswith("/pair/"):
            tok = sub[len("/pair/"):].strip("/")
            p = app.pool.pair_get(tok)
            if not p:
                return self._json(404, {"ok": False, "state": "unknown"})
            out = {"ok": True, "state": p["status"], "exp": p["exp"]}
            if p["status"] == "done":
                acc = app.pool.get(p.get("account_id", ""))
                out["account"] = {"id": (acc or {}).get("id", ""),
                                  "label": (acc or {}).get("label", "")}
            return self._json(200, out)
        if sub == "/identity":
            return self._json(200, {"ok": True, "device": app.dev.public()})
        if sub == "/settings":
            return self._json(200, {"ok": True, "settings": panel.settings()})
        if sub == "/logs":
            try:
                limit = max(1, min(400, int(q.get("limit", ["200"])[0])))
            except Exception:
                limit = 200
            return self._json(200, {
                "ok": True,
                "list": panel.logs.tail(limit, q.get("cat", [""])[0]),
                "cats": panel.logs.cats(),
            })
        if sub == "/system":
            return self._json(200, {
                "ok": True,
                "version": RELAY_VERSION,
                "python": platform.python_version(),
                "platform": platform.platform(),
                "listen": "%s:%d" % (app.cfg.listen_host, app.cfg.listen_port),
                "state_path": STATE_FILE,
                "started_at": panel.stats.started_at,
            })
        if sub == "/export":
            redact = q.get("redact", ["0"])[0] in ("1", "true", "yes")
            return self._json(200, {"ok": True, "data": panel.export(redact)})
        return self._json(404, {"ok": False, "msg": "unknown api: " + sub})

    # ---------------- 面板 API：写 ---------------- #
    def _panel_post(self, sub: str):
        app, panel = self.app, self.app.panel
        body = {}
        raw = self._read_body()
        if raw:
            try:
                body = json.loads(raw.decode("utf-8", "replace")) or {}
            except Exception:
                body = {}

        # 登录：唯一免鉴权入口
        if sub == "/login":
            tok = panel.auth_store.login(str(body.get("password") or ""),
                                         self.headers.get("User-Agent", ""))
            if not tok:
                panel.log("auth", "后台登录失败 · %s" % self._client_ip(), "warn")
                return self._json(403, {"ok": False, "msg": "密码错误"})
            panel.log("auth", "后台登录成功 · %s" % self._client_ip())
            return self._send(200, json.dumps({"ok": True}).encode("utf-8"),
                              extra={"Set-Cookie": "%s=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d"
                                     % (SESSION_COOKIE, tok, 12 * 3600)})

        if not self._panel_auth():
            return self._panel_401()

        if sub == "/logout":
            panel.auth_store.logout(self._cookie(SESSION_COOKIE))
            return self._send(200, json.dumps({"ok": True}).encode("utf-8"),
                              extra={"Set-Cookie": "%s=; Path=/; HttpOnly; Max-Age=0" % SESSION_COOKIE})

        if sub == "/devices":
            action = str(body.get("action") or "")
            ids = body.get("ids") or []
            if action == "purge":
                n = len(panel.registry.devices)
                panel.registry.devices.clear()
                panel.log("device", "清空设备台账 %d 条" % n, "warn")
                app._persist()
                return self._json(200, {"ok": True, "n": n})
            if action not in ("approve", "deny", "block", "delete", "unblock",
                              "approve_all", "clear_pending"):
                return self._json(400, {"ok": False, "msg": "bad action"})
            n = panel.registry.action([str(i) for i in ids], action)
            panel.log("device", "设备批量操作 %s · %d 台" % (action, n))
            app._persist()
            return self._json(200, {"ok": True, "n": n})

        if sub == "/accounts":
            action = str(body.get("action") or "")
            aid = str(body.get("id") or "")
            if action == "primary":
                ok = app.pool.set_primary(aid)
                if not ok:
                    return self._json(400, {"ok": False, "msg": "账号不存在或凭据不完整"})
                acc = app.pool.get(aid) or {}
                panel.log("account", "切换主账号 · %s" % acc.get("label", ""))
                app._persist()
                return self._json(200, {"ok": True, "summary": app.pool.summary()})
            if action in ("enable", "disable"):
                a = app.pool.update(aid, enabled=(action == "enable"))
                if not a:
                    return self._json(404, {"ok": False, "msg": "账号不存在"})
                panel.log("account", "账号%s · %s" % (
                    "启用" if action == "enable" else "停用", a.get("label", "")))
                app._persist()
                return self._json(200, {"ok": True})
            if action == "rename":
                a = app.pool.update(aid, label=str(body.get("label") or ""))
                if not a:
                    return self._json(404, {"ok": False, "msg": "账号不存在"})
                app._persist()
                return self._json(200, {"ok": True})
            if action == "delete":
                ok = app.pool.remove(aid)
                panel.log("account", "删除账号 %s" % aid, "warn")
                app._persist()
                return self._json(200, {"ok": ok})
            if action == "purge":
                n = app.pool.clear_all()
                panel.log("account", "清空账号池 %d 个" % n, "warn")
                app._persist()
                return self._json(200, {"ok": True, "n": n})
            return self._json(400, {"ok": False, "msg": "bad action"})

        if sub == "/pair/new":
            try:
                r = app.pool.pair_new(int(body.get("ttl") or pool_mod.PAIR_TTL))
            except Exception as e:
                return self._json(500, {"ok": False, "msg": str(e)})
            url = "%s/join/%s" % (self._join_base(), r["token"])
            svg = ""
            try:
                matrix, _ver, _mk = qr_mod.make(url)
                svg = qr_mod.svg(matrix, scale=6, border=4)
            except Exception as e:
                panel.log("pair", "二维码生成失败：%s" % e, "err")
            panel.log("pair", "生成配对码 · 有效期 %ds" % r["ttl"])
            return self._json(200, {
                "ok": True, "token": r["token"], "url": url,
                "exp": r["exp"], "ttl": r["ttl"], "svg": svg,
            })

        if sub.startswith("/pair/") and sub.endswith("/cancel"):
            tok = sub[len("/pair/"): -len("/cancel")].strip("/")
            ok = app.pool.pair_cancel(tok)
            app._persist()
            return self._json(200, {"ok": ok})

        if sub == "/session":
            fields = SessionStore.parse_cookie_string(str(body.get("cookie") or ""))
            if not fields:
                return self._json(400, {"ok": False,
                                        "msg": "没解析到有效字段，需要 vqq_vuserid / vqq_vusession 等"})
            app.sess.update(fields)
            panel.log("session", "会话已更新 · vuserid=%s" % (
                (fields.get("vqq_vuserid") or "")[-6:] or "-"))
            app._persist()
            s = app.sess.summary()
            s["cookie_masked"] = mask_cookie(app.sess.cookie())
            return self._json(200, {"ok": True, "session": s})

        if sub == "/session/clear":
            app.sess.clear()
            panel.log("session", "会话已清除", "warn")
            app._persist()
            return self._json(200, {"ok": True})

        if sub == "/session/test":
            s = app.sess.summary()
            if not s["logged_in"]:
                return self._json(200, {"ok": False,
                                        "msg": "尚未导入会话（缺 vuserid / vusession）"})
            vid = str(body.get("vid") or "").strip()
            try:
                if vid:
                    info = app.up.getinfo(vid, panel.settings().get("default_defn", "hd"))
                    good = bool(info.get("ok"))
                    msg = ("取流成功 · %d 个地址" % len(info.get("urls") or [])) if good \
                        else ("上游拒绝：%s" % (info.get("msg") or "unknown"))
                else:
                    r = app.up.checktime()
                    good = bool(r.get("ok"))
                    msg = ("上游连通 %dms · 会话字段完整" % r.get("ms", 0)) if good \
                        else "上游探测失败"
            except Exception as e:  # noqa: BLE001
                good, msg = False, "探测异常：%s" % e
            panel.log("session", "会话探测 · %s" % msg, "info" if good else "warn")
            return self._json(200, {"ok": good, "msg": msg})

        if sub == "/identity":
            if body.get("regen"):
                app.dev.regenerate()
                panel.log("identity", "重新生成设备身份 · guid=%s" % app.dev.guid[:12], "warn")
            else:
                before = dict(app.dev.d)
                app.dev.update(body)
                changed = [k for k in before if before.get(k) != app.dev.d.get(k)]
                if changed:
                    panel.log("identity", "更新设备身份字段：%s" % ", ".join(changed))
            app._persist()
            return self._json(200, {"ok": True, "device": app.dev.public()})

        if sub == "/settings":
            before = panel.settings()
            after = panel.update_settings(body)
            diff = [k for k in after if before.get(k) != after.get(k)]
            if diff:
                detail = "，".join("%s=%s" % (k, after.get(k)) for k in diff)
                panel.log("settings", "策略更新：%s" % detail)
            app._persist()
            return self._json(200, {"ok": True, "settings": after})

        if sub == "/logs/clear":
            panel.logs.clear()
            app._persist()
            return self._json(200, {"ok": True})

        if sub == "/password":
            good, msg = panel.auth_store.change_password(
                str(body.get("old") or ""), str(body.get("new") or ""))
            if good:
                panel.log("auth", "后台密码已修改", "warn")
                app._persist()
                return self._send(200, json.dumps({"ok": True, "msg": msg}).encode("utf-8"),
                                  extra={"Set-Cookie": "%s=; Path=/; HttpOnly; Max-Age=0" % SESSION_COOKIE})
            return self._json(400, {"ok": False, "msg": msg})

        return self._json(404, {"ok": False, "msg": "unknown api: " + sub})

    # ---------------- 具体实现 ---------------- #
    def _bootstrap(self):
        """客户端拉取：共享设备身份 + 会话 cookie，同时登记接入设备。"""
        qs = getattr(self, "_qs", {}) or {}
        code = (qs.get("code", [""])[0] or self.headers.get("X-Access-Code", "")).strip()
        ua = self.headers.get("User-Agent", "")
        client = self.headers.get("X-Relay-Client", "") or qs.get("client", [""])[0]

        # 台账记的是「谁接入了」，下发的 identity 是「共享成谁」，两者不能混
        ident = {
            "guid": self.headers.get("X-Client-Guid", "") or qs.get("cguid", [""])[0],
            "qimei36": self.headers.get("X-Client-Qimei", ""),
            "model": self.headers.get("X-Client-Model", ""),
            "brand": self.headers.get("X-Client-Brand", ""),
            "sdk": self.headers.get("X-Client-Sdk", ""),
        }
        allowed, dev, reason = self.app.panel.gate_check(
            ident, code, self._client_ip(), ua, client)
        if not allowed:
            self.app.panel.log(
                "gate", "拒绝接入 %s · %s" % (dev.get("guid", "")[:12], reason), "warn")
            return self._json(403, {
                "ok": False,
                "msg": "device blocked" if reason == "blocked" else "device pending approval",
                "reason": reason,
                "tail": dev.get("guid", "")[-6:],
            })

        st = self.app.panel.settings()
        # mode 以前是全局配置，导致「机主设备要 capture、朋友设备要 inject」
        # 这两件事没法同时成立：切成 capture 朋友就没身份覆盖，切成 inject
        # 机主重新登录又会被立刻打回旧会话。
        # 现在允许按设备覆盖：台账里该设备记了 mode 就用它，否则回落全局。
        _dev_mode = (dev.get("mode") or "").strip().lower()
        self._json(200, {
            "ok": True,
            "device": self.app.dev.public(),
            "cookie": self.app.sess.cookie(),
            "session": self.app.sess.summary(),
            "relay": self.app.cfg.base(),
            "client_id": dev.get("guid", ""),
            "mode": _dev_mode or self.app.cfg.mode,
            "agent_key": self.app.cfg.agent_key,
            "settings": {
                "default_defn": st.get("default_defn", "hd"),
                "gate": bool(st.get("gate_on")),
            },
        })

    def _play_forward(self):
        """POST /play：客户端提交含 cKey 的 getvinfo 表单，relay 换成会员 cookie 后转发。

        返回两种形态：
        - 默认：JSON（含 sid、play_url、档位列表），供自有客户端使用
        - ?raw=1：上游原始 XML（透传给 App 播放器，relay 只做 cookie 注入）
        """
        raw = self._read_body()
        ctype = (self.headers.get("Content-Type") or "").lower()
        body = raw
        if "json" in ctype:
            try:
                j = json.loads(raw.decode("utf-8", "replace") or "{}")
            except Exception:
                return self._json(400, {"ok": False, "msg": "bad json"})
            body = (j.get("body") or j.get("form") or "").encode("utf-8")
        if not body:
            return self._json(400, {"ok": False, "msg": "empty body",
                                    "hint": "body 需为 getvinfo 的 urlencoded 表单"})

        vid = _form_get(body, "vid")
        ckey = _form_get(body, "cKey")
        if not vid:
            return self._json(400, {"ok": False, "msg": "vid missing in body"})
        if not ckey:
            return self._json(400, {
                "ok": False, "msg": "cKey missing in body",
                "hint": "cKey 由客户端 native 层按 vid 生成，服务端无法代填；"
                        "请由 LSPosed/Frida 模块把完整表单转发上来",
            })

        want_raw = (self._qs or {}).get("raw", [""])[0] in ("1", "true") \
            or self.headers.get("X-Relay-Raw") == "1"

        st = self.app.panel.settings()
        limit = int(st.get("max_plays") or 0)
        if limit and self.app.plays.active() >= limit:
            self.app.panel.log("play", "并发超限，拒绝取流 %s" % vid, "warn")
            return self._json(429, {"ok": False, "msg": "too many concurrent plays"})

        fwd_headers = {k: self.headers.get(k, "") for k in ("Q-Guid", "Q-UA2", "X-Device-Id")}
        try:
            info = self.app.up.getvinfo_forward(body, fwd_headers, keep_raw=want_raw)
        except Exception as e:  # noqa: BLE001
            self.app.panel.log("play", "转发失败 %s · %s" % (vid, e), "err")
            return self._json(502, {"ok": False, "msg": "upstream error: %s" % e})

        if not info.get("ok"):
            self.app.panel.log("play", "取流失败 %s · em=%s %s"
                               % (vid, info.get("em"), info.get("msg")), "err")
            if want_raw:
                return self._send(200, (info.get("raw_text") or "").encode("utf-8"),
                                  "text/xml; charset=utf-8")
            return self._json(502, {"ok": False, "msg": info.get("msg"),
                                    "em": info.get("em"), "tiers": info.get("tiers")})

        if want_raw:
            self.app.panel.log("play", "透传 %s · %s" % (vid, info.get("ms")))
            return self._send(200, (info.get("raw_text") or "").encode("utf-8"),
                              "text/xml; charset=utf-8")

        sid = self.app.plays.put({
            "vid": vid, "fmt": "m3u8",
            "urls": info["urls"], "fn": info["fn"],
        })
        cguid = ((getattr(self, "_qs", {}) or {}).get("cguid", [""])[0]
                 or self.headers.get("X-Client-Guid", ""))
        dev = self.app.panel.registry.devices.get(cguid) if cguid else None
        if dev:
            dev["plays"] = int(dev.get("plays", 0)) + 1
            dev["last_seen"] = int(time.time())
        self.app.panel.log("play", "转发取流 %s · %d 档 · 设备 %s"
                           % (vid, len(info.get("tiers") or []), (cguid[:12] or "relay")))
        base = self.app.cfg.base()
        return self._json(200, {
            "ok": True,
            "sid": sid,
            "vid": vid,
            "play_url": "%s/s/%s/index.m3u8" % (base, sid),
            "duration": info.get("duration") or 0,
            "tiers": info.get("tiers") or [],
            "variants": [{"br": u.get("br"), "wh": u.get("wh")} for u in info["urls"]],
        })

    def _play(self, vid: str, defn: str, fmt: str):
        if not vid:
            return self._json(400, {"ok": False, "msg": "vid required"})
        st = self.app.panel.settings()
        if not defn:
            defn = st.get("default_defn", "hd")
        limit = int(st.get("max_plays") or 0)
        if limit and self.app.plays.active() >= limit:
            self.app.panel.log("play", "并发超限，拒绝取流 %s" % vid, "warn")
            return self._json(429, {"ok": False, "msg": "too many concurrent plays"})
        info = self.app.up.getinfo(vid, defn, fmt)
        if not info.get("ok"):
            self.app.panel.log("play", "取流失败 %s · %s" % (vid, info.get("msg")), "err")
            return self._json(502, {"ok": False, "msg": info.get("msg"), "detail": info.get("raw")})
        sid = self.app.plays.put({
            "vid": vid, "defn": defn, "fmt": fmt,
            "urls": info["urls"], "fn": info["fn"],
        })
        # 播放次数按发起方设备归属，面板上的「请求 / 播放」才有意义
        cguid = ((getattr(self, "_qs", {}) or {}).get("cguid", [""])[0]
                 or self.headers.get("X-Client-Guid", ""))
        dev = self.app.panel.registry.devices.get(cguid) if cguid else None
        if dev:
            dev["plays"] = int(dev.get("plays", 0)) + 1
            dev["last_seen"] = int(time.time())
        self.app.panel.log("play", "取流 %s · %s · 设备 %s" % (
            vid, defn, (cguid[:12] or "relay")))
        base = self.app.cfg.base()
        self._json(200, {
            "ok": True,
            "sid": sid,
            # 客户端只播 relay 的地址，服务端只看到 relay 这一个播放端
            "play_url": "%s/s/%s/index.m3u8" % (base, sid),
            "duration": info["duration"],
            "variants": [{"br": u["br"], "wh": u["wh"]} for u in info["urls"]],
        })

    # ---------------- 中转取流：服务端自造 cKey，走 H5 通道 ----------------
    # 与 /play 的区别：/play 要求客户端提交含 cKey 的 getvinfo 表单（APK 时代设计），
    # 这里服务端自己造 cKey，所以**浏览器/任意客户端只给 vid 就能取流**，不需要装任何东西。
    def _watch_key_ok(self) -> bool:
        want = (self.app.cfg.relay_key or "").strip()
        if not want:
            return True
        got = (self.headers.get("X-Relay-Key") or "").strip()
        if not got:
            got = (((getattr(self, "_qs", {}) or {}).get("key") or [""])[0] or "").strip()
        return bool(got) and secrets.compare_digest(got, want)

    def _watch_cookie(self) -> str:
        """优先用 session_blob（服务端会自动续期，最新）；拿不到再退账号池。"""
        try:
            with open(SESSION_BLOB, "r", encoding="utf-8") as f:
                c = rsv.cookie_from_blob(json.loads(f.read()))
            if c:
                return c
        except Exception:  # noqa: BLE001
            pass
        return self.app.sess.cookie()

    def _watch_m3u8(self, vid: str, defn: str):
        if not self._watch_key_ok():
            return self._json(403, {"ok": False, "msg": "bad relay key"})
        if not vid:
            return self._json(400, {"ok": False, "msg": "vid required"})
        ck = (vid, defn or "fhd")
        now = time.time()
        _t0 = now
        with _WATCH_LOCK:
            ent = _WATCH.get(ck)
            if ent and now - ent["ts"] < _WATCH_TTL and ent.get("text"):
                return self._send(200, ent["text"].encode("utf-8"),
                                  "application/vnd.apple.mpegurl",
                                  {"Cache-Control": "no-cache"})
        r = rsv.resolve(vid, self.app.dev.guid, self._watch_cookie(), defn or "fhd")
        if not r.get("ok"):
            self.app.panel.log("watch", "取流失败 %s · %s" % (vid, r.get("err")), "err")
            return self._json(502, {"ok": False, "msg": r.get("err"), "vid": vid})
        base = r["url"]
        try:
            base, text = _fetch_m3u8_fastest(r["urls"] or [base])
        except Exception as e:  # noqa: BLE001
            return self._json(502, {"ok": False, "msg": "m3u8: %s" % e})
        segs = []
        entries = []
        out = []
        # base 是 tokenized 路径（没有 .m3u8 后缀），必须当成「目录」来拼相对地址：
        # urljoin(base, entry) 会把最后一段整个替换掉，拿回来的是另一份播放列表
        # （实测 35221 字节、开头是 #EXTM3U，不是 TS）。
        base_dir = base if base.endswith("/") else base + "/"
        for line in text.splitlines():
            s = line.strip()
            if not s:
                continue
            if s.startswith("#"):
                out.append(s)
                continue
            # 分片是相对路径 + token，必须按 m3u8 基址解析；改写成 relay 自己的地址，
            # 这样浏览器同源、不受 CDN 的 Referer/CORS 限制，也不暴露上游 token。
            segs.append(urllib.parse.urljoin(base_dir, s))
            entries.append(s)
            out.append("/w/%s/seg/%d" % (vid, len(segs) - 1))
        body = ("\n".join(out) + "\n")
        with _WATCH_LOCK:
            _WATCH[ck] = {"ts": now, "segs": segs, "entries": entries, "text": body, "url": base,
                          "defn": r.get("defn"), "td": r.get("td"),
                          "mirrors": list(r.get("urls") or [base])}
            # 顺手按 vid 记一份，分片路由只带 vid
            _WATCH[("vid", vid)] = _WATCH[ck]
        self.app.panel.log("watch", "取流 %s · %s · %d 段 · td=%ss"
                           % (vid, r.get("defn"), len(segs), r.get("td")))
        return self._send(200, body.encode("utf-8"), "application/vnd.apple.mpegurl",
                          {"Cache-Control": "no-cache"})

    def _watch_seg(self, vid: str, idx: int):
        if not self._watch_key_ok():
            return self._json(403, {"ok": False, "msg": "bad relay key"})
        with _WATCH_LOCK:
            ent = _WATCH.get(("vid", vid))
        if not ent:
            return self._json(404, {"ok": False, "msg": "m3u8 not loaded, open /w/%s.m3u8 first" % vid})
        segs = ent.get("segs") or []
        if idx < 0 or idx >= len(segs):
            return self._json(404, {"ok": False, "msg": "bad seg index"})
        # 分片按镜像 + 两种拼法竞速：首个镜像（ltsyz.gtimg.com）实测会退化到 ~1KB/s，
        # 而且不同镜像的路径形态不一样（有的要带 token 前缀、有的只认文件名），
        # 所以候选里两种都放，谁先回 TS 用谁。
        entry = (ent.get("entries") or [None] * len(segs))[idx]
        cands = [segs[idx]]
        if entry:
            for m in (ent.get("mirrors") or []):
                md = m if m.endswith("/") else m + "/"
                cands.append(urllib.parse.urljoin(md, entry))
                cands.append(m.rsplit("/", 1)[0] + "/" + entry)
        seen = set()
        cands = [u for u in cands if u and not (u in seen or seen.add(u))][:6]
        rng = self.headers.get("Range")
        try:
            resp, head = _open_seg_fastest(cands, rng)
        except Exception as e:  # noqa: BLE001
            return self._json(502, {"ok": False, "msg": "all mirrors failed: %s" % e})
        # 边下边转：分片几十万字节，整段缓冲在慢镜像上会把播放器卡住
        try:
            self.send_response(resp.status)
            self.send_header("Content-Type", "video/MP2T")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Access-Control-Allow-Origin", "*")
            cr = resp.headers.get("Content-Range")
            if cr:
                self.send_header("Content-Range", cr)
            cl = resp.headers.get("Content-Length")
            if cl:
                self.send_header("Content-Length", cl)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(head)
                while True:
                    buf = resp.read(65536)
                    if not buf:
                        break
                    self.wfile.write(buf)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass
        return

    def _web_static(self, path: str):
        """播放页静态资源（hls.min.js / player.html）。

        放在 relay/web/ 下，改 UI 只传文件、不用动 server.py 也不用重启。
        """
        rel = urllib.parse.unquote(path[len("/web/"):]).lstrip("/")
        if not rel or "/" in rel or rel.startswith("."):
            return self._json(404, {"ok": False, "msg": "bad asset"})
        fp = os.path.join(HERE, "web", rel)
        try:
            with open(fp, "rb") as f:
                body = f.read()
        except OSError:
            return self._json(404, {"ok": False, "msg": "asset missing: " + rel})
        ct = {
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".html": "text/html; charset=utf-8",
            ".png": "image/png",
            ".svg": "image/svg+xml",
            ".json": "application/json; charset=utf-8",
        }.get(os.path.splitext(rel)[1].lower(), "application/octet-stream")
        # 库文件可以长缓存，页面本身不要缓存（改了立刻生效）
        cache = "public, max-age=86400" if rel.endswith(".js") else "no-store"
        return self._send(200, body, ct, {"Cache-Control": cache})

    def _api_defns(self, q: dict):
        """给播放页列可播档位，顺带把标题带回去。"""
        if not self._watch_key_ok():
            return self._json(403, {"ok": False, "msg": "bad relay key"})
        vid = (q.get("vid", [""])[0] or "").strip()
        if not vid:
            return self._json(400, {"ok": False, "msg": "vid required"})
        defn = (q.get("defn", ["fhd"])[0] or "fhd")
        r = rsv.resolve(vid, self.app.dev.guid, self._watch_cookie(), defn)
        if not r.get("ok"):
            return self._json(502, {"ok": False, "msg": r.get("err"), "vid": vid})
        return self._json(200, {
            "ok": True, "vid": vid, "title": r.get("title") or vid,
            "pick": r.get("defn"), "defs": r.get("defs") or [],
            "login": r.get("login"), "preview": r.get("preview"),
        })

    def _watch_page(self, vid: str, key: str):
        if not self._watch_key_ok():
            return self._send(403, "bad relay key".encode(), "text/plain; charset=utf-8")
        # 播放页是纯静态文件，自己从 location.search 读 vid/key/defn，
        # 所以这里不做任何模板替换——改 UI 只改 relay/web/player.html。
        fp = os.path.join(HERE, "web", "player.html")
        try:
            with open(fp, "rb") as f:
                body = f.read()
        except OSError:
            # 兜底：文件丢了就退回内置极简页，别让用户看到 500
            q = "?key=%s" % urllib.parse.quote(key) if key else ""
            src = "/d/%s.m3u8%s" % (vid, q)
            body = _WATCH_HTML.replace("__SRC__", src).replace("__VID__", vid).encode("utf-8")
        return self._send(200, body, "text/html; charset=utf-8",
                          {"Cache-Control": "no-store"})

    def _key_m3u8(self, fk: str):
        """按 CDN 文件名出片单：客户端只认腾讯 CDN 域名，所以它发起的 m3u8 请求
        会被 Bridge 改写成 /k/{filekey}.m3u8；这里把 filekey 还原成 vid，
        再用 H5 通道重新签一份全量片单（分片仍是 CDN 绝对地址，直连全速）。"""
        fk = (fk or "").strip()
        ent = None
        with _KEYLOCK:
            ent = _KEYMAP.get(fk)
        if not ent:
            self.app.panel.log("watch", "未知 filekey %s（getvinfo 还没走到过）" % fk[:40], "warn")
            return self._json(404, {"ok": False, "msg": "unknown filekey",
                                    "fk": fk[:60], "known": len(_KEYMAP)})
        vid, defn = ent
        return self._direct_m3u8(vid, defn or "fhd")

    def _direct_m3u8(self, vid: str, defn: str):
        """按需解析 + 把相对分片补成 CDN 绝对地址，分片由播放器直连。

        不需要 /ingest 预登记，每次都用新鲜 token（片源地址 TTL 约 6 小时）。
        播放列表本身只有几 KB，中转这一层没有带宽压力。
        """
        if not self._watch_key_ok():
            return self._json(403, {"ok": False, "msg": "bad relay key"})
        if not vid:
            return self._json(400, {"ok": False, "msg": "vid required"})
        defn = defn or "fhd"
        ck = ("direct", vid, defn)
        now = time.time()
        with _WATCH_LOCK:
            ent = _WATCH.get(ck)
            if ent and now - ent["ts"] < 300 and ent.get("text"):
                return self._send(200, ent["text"].encode("utf-8"),
                                  "application/vnd.apple.mpegurl",
                                  {"Cache-Control": "no-cache"})
        r = rsv.resolve(vid, self.app.dev.guid, self._watch_cookie(), defn)
        if not r.get("ok"):
            return self._json(502, {"ok": False, "msg": r.get("err"), "vid": vid})
        try:
            base, text = _fetch_m3u8_fastest(r["urls"] or [r["url"]])
        except Exception as e:  # noqa: BLE001
            return self._json(502, {"ok": False, "msg": "m3u8: %s" % e})
        base_dir = base if base.endswith("/") else base + "/"
        out = []
        for line in text.splitlines():
            s = line.strip()
            if not s:
                continue
            out.append(s if s.startswith("#") else urllib.parse.urljoin(base_dir, s))
        body = "\n".join(out) + "\n"
        with _WATCH_LOCK:
            _WATCH[ck] = {"ts": now, "text": body}
        self.app.panel.log("watch", "直连片单 %s · %s · td=%ss" % (vid, r.get("defn"), r.get("td")))
        return self._send(200, body.encode("utf-8"), "application/vnd.apple.mpegurl",
                          {"Cache-Control": "no-cache"})

    def _ts_fetch(self, url: str, rng: str | None = None):
        """取上游字节，用于识别 m3u8（可只取头部一小段）。"""
        h = self.app.dev.headers()
        h["Cookie"] = self.app.sess.cookie()
        h["Accept-Encoding"] = "identity"
        if rng:
            h["Range"] = rng
        req = urllib.request.Request(url, headers=h, method="GET")
        with urllib.request.urlopen(req, timeout=25, context=self.app.up.ctx) as r:
            return r.read(), (r.headers.get("Content-Type") or "")

    def _m3u8_abs(self, text: str, base: str) -> str:
        """把 m3u8 里所有相对地址改成绝对地址。

        播放器把 ui.url 当「目录」用：它拿到我们回的 m3u8 之后，
        会以 /ts/{sid} 为基址去取分片，于是变成 /ts/{sid}/xxx.mp4 -> 404。
        把分片/密钥/init 段全部写成绝对 CDN 地址，播放器就直连 CDN 取了。
        """
        out = []
        for line in text.splitlines():
            s = line.strip()
            if not s:
                out.append(line)
                continue
            if s.startswith("#"):
                # EXT-X-KEY / EXT-X-MAP 里的 URI="..." 也要绝对化
                if 'URI="' in s:
                    pre, rest = s.split('URI="', 1)
                    uri, post = (rest.split('"', 1) + [""])[:2]
                    if not uri.startswith("http"):
                        uri = urllib.parse.urljoin(base, uri)
                    s = pre + 'URI="' + uri + '"' + post
                out.append(s)
                continue
            if not s.startswith("http"):
                s = urllib.parse.urljoin(base, s)
            out.append(s)
        return "\n".join(out) + "\n"

    def _ts_proxy(self, path: str):
        """播放地址转发：/ts/{sid} 与 /ts/{sid}/{子资源}

        getvinfo 的 ul.ui[].url 有两种形态：
          1) 单文件直链（.ts/.mp4）—— 直连 CDN 会 403（要 Referer/UA + 时效 token）；
          2) m3u8（分片列表）—— 播放器会把 url 当目录，拿到 m3u8 后
             以它为基址拼分片名。
        中转用会员 Cookie + 设备头代取：m3u8 把相对地址全部绝对化后回给播放器，
        分片由播放器直连 CDN（省一跳）；非 m3u8 就按 Range 原样透传。
        """
        rest = path[len("/ts/"):].split("?")[0].strip("/")
        sid, _, sub = rest.partition("/")
        entry = self.app.plays.get(sid)
        if not entry:
            return self._json(404, {"ok": False, "msg": "sid expired"})
        u = ((entry.get("urls") or [{}])[0] or {}).get("url")
        if not u:
            return self._json(404, {"ok": False, "msg": "no url"})
        if sub:
            # 子资源：以原始地址所在目录为基址拼接
            base = u.rsplit("/", 1)[0] + "/"
            u = urllib.parse.urljoin(base, sub)
        fn = (entry.get("fn") or "").lower()
        ctype = "video/mp4" if (fn.endswith(".mp4") or fn.endswith(".m4s")) else "video/mp2t"
        rng = self.headers.get("Range")
        if not sub:
            # 先探 1KB 头部：是 m3u8 就取全文改写，是媒体就带 Range 流式透传。
            # 注意播放器对 m3u8 也会发 Range: bytes=0-，不能拿 Range 有无来判断类型。
            try:
                head_bytes, _ = self._ts_fetch(u, "bytes=0-1023")
            except urllib.error.HTTPError as e:
                print("[TS] %s upstream %s %s" % (sid, e.code, u[:60]), flush=True)
                return self._json(e.code, {"ok": False, "msg": "upstream %s" % e.code})
            except Exception as e:  # noqa: BLE001
                print("[TS] %s fail %s" % (sid, e), flush=True)
                return self._json(502, {"ok": False, "msg": str(e)})
            if head_bytes[:7].startswith(b"#EXTM3U"):
                body, _ = self._ts_fetch(u)      # m3u8 很小，取全文
                txt = self._m3u8_abs(body.decode("utf-8", "replace"),
                                     u.rsplit("/", 1)[0] + "/")
                n = sum(1 for _l in txt.splitlines() if _l and not _l.startswith("#"))
                print("[TS] %s m3u8 %d 条（已绝对化）" % (sid, n), flush=True)
                return self._send(200, txt.encode("utf-8"), "application/vnd.apple.mpegurl")
            print("[TS] %s -> %s 媒体直传 range=%s" % (sid, u[:60], rng or "-"), flush=True)
        print("[TS] %s%s -> %s range=%s" % (sid, ("/" + sub) if sub else "", u[:60], rng or "-"),
              flush=True)
        return self._pipe(u, ctype)

    def _stream(self, path: str):
        m = re.match(r"^/s/([^/]+)/(.+)$", path)
        if not m:
            return self._json(404, {"ok": False, "msg": "bad path"})
        sid, rest = m.group(1), m.group(2)
        entry = self.app.plays.get(sid)
        if not entry:
            return self._json(404, {"ok": False, "msg": "sid expired"})

        if rest == "index.m3u8":
            return self._serve_m3u8(sid, entry)

        # 分片路径形如 seg/{variant}/{name}，按 sid 对应的上游地址取回
        if not rest.startswith("seg/"):
            return self._json(404, {"ok": False, "msg": "bad segment path"})
        _, idx, name = rest.split("/", 2)
        src = entry.get("resolved", {}).get(idx)
        if not src:
            return self._json(404, {"ok": False, "msg": "unknown segment"})
        # 分片地址带 per-segment token，必须用重写时记下的完整 URL
        full = (entry.get("segs") or {}).get(name)
        if full:
            return self._pipe(full, self._seg_ctype(full))
        base = src["url"].rsplit("/", 1)[0]
        return self._pipe(base + "/" + name, "video/mp2t")

    @staticmethod
    def _seg_ctype(url: str) -> str:
        u = url.split("?")[0].lower()
        if u.endswith(".m4s") or u.endswith(".mp4"):
            return "video/mp4"
        if u.endswith(".aac"):
            return "audio/aac"
        if u.endswith(".key"):
            return "application/octet-stream"
        return "video/mp2t"

    # ---------- 零存储片源（ingest + 绝对地址 m3u8） ----------

    def _ingest(self, q):
        """登记一条 vinfo 下发的绝对 m3u8 地址。只存网址，不存任何字节。"""
        vid = (q.get("vid", [""])[0] or "").strip()
        url = (q.get("url", [""])[0] or "").strip()
        if (q.get("b64", [""])[0] or "").lower() in ("1", "true", "yes"):
            try:
                import base64
                url = base64.urlsafe_b64decode(url + "=" * (-len(url) % 4)).decode("utf-8")
            except Exception as e:  # noqa: BLE001
                return self._json(400, {"ok": False, "msg": "b64 解码失败: %s" % e})
        if not url.lower().startswith(("http://", "https://")):
            return self._json(400, {"ok": False, "msg": "缺 url 参数（或 b64=1 传 base64 地址）"})
        if not vid:
            vid = vid_from_url(url)
        auto_vid = not vid
        try:
            raw = self.app.up.get(url).decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            return self._json(502, {"ok": False, "msg": "拉取失败: %s" % e})
        if "#EXTM3U" not in raw[:4000]:
            return self._json(400, {"ok": False, "msg": "该地址不是 m3u8",
                                    "head": raw.lstrip()[:200]})
        lines, segs, dur = self._rewrite_abs(raw, url)
        defn = (q.get("defn", [""])[0] or "").strip() or "unknown"
        # 认不出 vid 时用「段数 + 时长」当内容指纹：同一部片反复 ingest 只会覆盖同一条，
        # 不再像以前那样每 6 秒堆一条 anon-<时间戳>。
        key = vid or ("anon-%d-%d" % (segs, round(dur)))
        if (q.get("probe", [""])[0] or "").lower() in ("1", "true", "yes"):
            # 只探测不登记：用于认片阶段批量比时长，避免污染 streams.json
            return self._json(200, {"ok": True, "vid": key, "defn": defn,
                                    "segs": segs, "dur": round(dur, 1),
                                    "probe": True})
        d = load_streams()
        old = d.get(key) or {}
        now = int(time.time())
        d[key] = {"url": url, "defn": defn, "segs": segs, "dur": round(dur, 1),
                  "ts": now,                                   # 本次登记时间（TTL 起点）
                  "first_seen": old.get("first_seen") or now,   # 首次见到
                  "hits": int(old.get("hits") or 0) + 1,        # 被重复登记次数
                  "kind": stream_kind({"dur": dur})}
        save_streams(d)
        try:
            self.app.panel.log("ingest", "登记片源 %s defn=%s segs=%d dur=%.0fs%s"
                               % (key, defn, segs, dur, "（自动认片）" if auto_vid else ""))
        except Exception:  # noqa: BLE001
            pass
        return self._json(200, {"ok": True, "vid": key, "defn": defn, "segs": segs,
                                "dur": round(dur, 1), "kind": d[key]["kind"],
                                "expire_in": int(STREAM_TTL_H * 3600),
                                "play": "/hls/%s.m3u8" % key})

    def _relay_key_ok(self) -> bool:
        """客户端接入闸：配置了 relay_key 就必须带对 X-Relay-Key。

        没配置时放行（老部署不受影响）。用途是防止任何人扫到端口就把会员
        会话拉走 —— /__session 返回的 JSON 里带 accessToken 和 videoSessionKey。
        """
        want = (self.app.cfg.relay_key or "").strip()
        if not want:
            return True
        got = (self.headers.get("X-Relay-Key") or "").strip()
        return bool(got) and secrets.compare_digest(got, want)

    def _session_report(self):
        """机主设备把当前真实登录态推上来，落成 session_blob.json。

        为什么要这个：腾讯的 videoSessionKey 会在 App 重装/重新登录时轮换，
        轮换后旧 key 立刻失效，朋友那边就会弹「登录态异常」。
        机主设备每次启动推一份最新的上来，其他设备下次启动就能拉到新的，
        整个续期过程不需要人工介入，也不需要重新发 APK。
        """
        if not self._relay_key_ok():
            return self._json(403, {"ok": False, "msg": "bad relay key"})
        raw = self._read_body().decode("utf-8", "replace").strip()
        try:
            d = json.loads(raw)
        except Exception:
            return self._json(400, {"ok": False, "msg": "not json"})
        uid = str(d.get("videoUserId") or "")
        ses = str(d.get("videoSessionKey") or "")
        atk = str(d.get("accessToken") or "")
        if len(uid) < 4 or len(ses) < 20:
            return self._json(400, {"ok": False, "msg": "incomplete session"})
        if not atk:
            # 游客账号没有 accessToken，不能覆盖机主的会话
            return self._json(400, {"ok": False, "msg": "guest account, ignored"})
        path = SESSION_BLOB
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(raw)
            os.replace(tmp, path)
        except Exception as e:  # noqa: BLE001
            return self._json(500, {"ok": False, "msg": str(e)})
        # 机主刚推上来的是真实新会话，同步 meta，免得后台线程立刻又续一次
        try:
            sess_refresh.note_report(SESSION_META, json.loads(raw))
        except Exception:  # noqa: BLE001
            pass
        self.app.panel.log("session", "agent 上报登录态 uid=%s" % uid)
        return self._json(200, {"ok": True, "uid": uid, "bytes": len(raw)})

    def _session_blob(self):
        """下发一份可直接写进 App 登录管理器的账号 JSON。

        来源优先级：
          1. session_blob.json —— 从机主已登录设备上提取的完整 VBLoginAccountInfo JSON
          2. 用 state.json 里的会话字段现场拼一份（字段不全，仅兜底）
        每次请求都读文件并比对 mtime，机主重新登录后只要替换文件即可，不用重启服务。
        """
        if not self._relay_key_ok():
            return self._json(403, {"ok": False, "msg": "bad relay key"})
        # 「账号只在服务器」模式的闸门：只有明确索要（X-Want-Account: 1）才下发账号。
        # 改造版客户端不带这个头，于是拿不到 blob -> loginState=-1 -> getvinfo 全部走中转，
        # 设备上不落任何会员凭证。排查工具/机主自用要账号时显式加这个头即可。
        if os.path.exists(os.path.join(HERE, "noinject")):
            # 排查开关：强制不下发账号，用来验证「纯中转」链路（客户端不落任何凭证）
            return self._json(200, {"ok": True, "account": "",
                                    "mode": "proxy-only",
                                    "session": self.app.sess.summary()})
        if self.headers.get("X-Want-Account", "") != "1" \
                and not os.path.exists(os.path.join(HERE, "inject")):
            # 开关文件 relay/inject：不重打包就能把「下发账号」打开，用来验证
            # 「客户端必须先拿到一份有效 CK，才会签 vkey 拉流」这条链路。
            # 删掉文件即回到 proxy-only（设备上不落任何会员凭证）。
            return self._json(200, {"ok": True, "account": "",
                                    "mode": "proxy-only",
                                    "session": self.app.sess.summary()})
        # 下发前顺手确认会话没过期：TTL 还够就是一次文件读，不够才真去上游换。
        # 这样客户端永远拿到可用的会话，不再依赖机主设备开着 App。
        try:
            r = sess_refresh.ensure_fresh(
                SESSION_BLOB, SESSION_META,
                device={"guid": self.app.dev.guid, "qimei36": self.app.dev.qimei36})
            if r.get("action") == "refreshed":
                self.app.panel.log("session", "下发前自动续期 ttl=%ss" % r.get("ttl"))
        except Exception:  # noqa: BLE001
            pass
        path = SESSION_BLOB
        try:
            st = os.stat(path)
            key = (st.st_mtime, st.st_size)
            cached = getattr(self.app, "_blob_cache", None)
            if cached and cached[0] == key:
                blob = cached[1]
            else:
                with open(path, "r", encoding="utf-8") as f:
                    blob = f.read().strip()
                self.app._blob_cache = (key, blob)
        except Exception:
            blob = ""
        if not blob:
            f = {}
            try:
                f = self.app.sess.fields() or {}
            except Exception:
                f = {}
            uid = f.get("vuserid") or f.get("vqq_vuserid") or ""
            ses = f.get("vusession") or f.get("vqq_vusession") or ""
            if not uid or not ses:
                return self._json(404, {"ok": False, "msg": "no session blob"})
            blob = json.dumps({
                "accountType": 0,
                "openId": f.get("vqq_openid", ""),
                "accessToken": f.get("vqq_access_token", ""),
                "refreshToken": f.get("vqq_refresh_token", ""),
                "videoUserId": uid,
                "videoSessionKey": ses,
            }, ensure_ascii=False)
        return self._json(200, {"ok": True, "account": blob})

    def _health(self):
        """健康检查：除版本外还报片源台账的有效/过期数，便于守护脚本一眼看出要不要重抓。"""
        d = load_streams()
        alive = expired = 0
        next_expire = None
        for v in d.values():
            m = stream_meta(v)
            if m["expired"] is False:
                alive += 1
                if next_expire is None or m["expire_in"] < next_expire:
                    next_expire = m["expire_in"]
            elif m["expired"] is True:
                expired += 1
        try:
            logged_in = bool(self.app.sess.summary().get("logged_in"))
        except Exception:  # noqa: BLE001
            logged_in = None
        return {"ok": True, "ts": int(time.time()), "v": RELAY_VERSION,
                "streams": {"total": len(d), "alive": alive, "expired": expired,
                            "ttl_h": STREAM_TTL_H, "next_expire_in": next_expire},
                "session": sess_refresh.status(SESSION_META, SESSION_BLOB),
                "logged_in": logged_in}

    def _streams_list(self):
        d = load_streams()
        items = []
        for k in sorted(d):
            v = d[k]
            m = stream_meta(v)
            items.append({"vid": k, "defn": v.get("defn"), "segs": v.get("segs"),
                          "dur": v.get("dur"), "ts": v.get("ts"),
                          "kind": v.get("kind") or stream_kind(v),
                          "hits": v.get("hits", 1),
                          "age_h": m["age_h"], "expire_in": m["expire_in"],
                          "expired": m["expired"],
                          "play": "/hls/%s.m3u8" % k,
                          "proxy": "/p/%s.m3u8" % k})
        # 活的排前面，同状态按登记时间倒序
        items.sort(key=lambda x: (bool(x["expired"]), -(x["ts"] or 0)))
        alive = sum(1 for x in items if x["expired"] is False)
        return self._json(200, {"ok": True, "count": len(items), "alive": alive,
                                "expired": len(items) - alive,
                                "ttl_h": STREAM_TTL_H, "list": items})

    def _serve_abs_m3u8(self, path: str):
        """吐一份「分片全是 CDN 绝对地址」的播放列表，客户端直连 CDN，relay 不中转字节。"""
        name = path[len("/hls/"):]
        vid = name[:-5] if name.endswith(".m3u8") else name
        d = load_streams()
        e = d.get(vid)
        if not e:
            return self._json(404, {"ok": False, "msg": "未登记的 vid", "hint": "先 GET /ingest?vid=&url="})
        try:
            raw = self.app.up.get(e["url"]).decode("utf-8", "replace")
        except Exception as ex:  # noqa: BLE001
            meta = stream_meta(e)
            return self._json(502, {"ok": False, "msg": "上游片单失效: %s" % ex,
                                    "expired": meta["expired"], "age_h": meta["age_h"],
                                    "hint": ("地址已超 %g 小时 TTL，需要重新抓一条" % STREAM_TTL_H)
                                            if meta["expired"] else
                                            "地址可能已过期，重新 ingest 一条"})
        lines, segs, dur = self._rewrite_abs(raw, e["url"])
        if segs != e.get("segs") or abs(dur - (e.get("dur") or 0)) > 1:
            e["segs"], e["dur"] = segs, round(dur, 1)
            save_streams(d)
        body = "\n".join(lines).encode("utf-8")
        return self._send(200, body, "application/vnd.apple.mpegurl")

    def _serve_proxy_m3u8(self, path: str):
        """吐一份「分片全部指向本服务 /s/... 」的播放列表。

        与 /hls/<vid>.m3u8（客户端直连 CDN）相对：这里所有字节都由本机中转，
        适合「对方设备只认我这台服务器」的分发场景。
        """
        name = path[len("/p/"):]
        vid = name[:-5] if name.endswith(".m3u8") else name
        d = load_streams()
        e = d.get(vid)
        if not e:
            return self._json(404, {"ok": False, "msg": "未登记的 vid",
                                    "hint": "先 GET /ingest?vid=&url="})
        try:
            raw = self.app.up.get(e["url"]).decode("utf-8", "replace")
        except Exception as ex:  # noqa: BLE001
            meta = stream_meta(e)
            return self._json(502, {"ok": False, "msg": "上游片单失效: %s" % ex,
                                    "expired": meta["expired"], "age_h": meta["age_h"],
                                    "hint": ("地址已超 %g 小时 TTL，需要重新抓一条" % STREAM_TTL_H)
                                            if meta["expired"] else
                                            "地址可能已过期，重新 ingest 一条"})
        # 先建会话拿到 sid（分片路径里要用），再把 resolved/segs 填回去
        sid = self.app.plays.put({"urls": [{"url": e["url"]}], "vid": vid, "src": "proxy"})
        lines, segmap = self._rewrite_m3u8(sid, 0, raw, e["url"])
        entry = self.app.plays.get(sid)
        if entry is not None:
            entry["resolved"] = {"0": {"url": e["url"]}}
            entry["segs"] = segmap
            entry["lines"] = lines
        body = "\n".join(lines).encode("utf-8")
        return self._send(200, body, "application/vnd.apple.mpegurl")

    @staticmethod
    def _rewrite_abs(raw: str, base_url: str):
        """把相对分片 / URI="..." 全部补成绝对地址；不改写成 relay 代理。"""
        out = []
        segs = 0
        dur = 0.0
        for line in raw.splitlines():
            s = line.strip()
            if not s:
                continue
            if s.startswith("#"):
                if s.startswith("#EXTINF:"):
                    try:
                        dur += float(s[8:].split(",")[0])
                    except ValueError:
                        pass
                out.append(re.sub(r'URI="([^"]+)"',
                                  lambda mo: 'URI="%s"' % urllib.parse.urljoin(base_url, mo.group(1)), s))
                continue
            segs += 1
            out.append(urllib.parse.urljoin(base_url, s))
        return out, segs, dur

    def _serve_m3u8(self, sid: str, entry: dict):
        """拉上游 m3u8，改写分片地址到本地 /s/{sid}/seg/{n}。"""
        resolved = {}
        lines = []
        for i, u in enumerate(entry["urls"][:1]):
            url = u["url"]
            try:
                raw = self.app.up.get(url).decode("utf-8", "replace")
            except Exception as e:  # noqa: BLE001
                return self._json(502, {"ok": False, "msg": "m3u8 fetch failed: %s" % e})
            resolved[str(i)] = {"url": url}
            entry["resolved"] = resolved
            lines, segmap = self._rewrite_m3u8(sid, i, raw, url)
            entry["lines"] = lines
            entry["segs"] = segmap
            break
        body = "\n".join(lines).encode("utf-8")
        return self._send(200, body, "application/vnd.apple.mpegurl")

    @staticmethod
    def _rewrite_m3u8(sid: str, idx: int, raw: str, base_url: str):
        """HLS 文本重写：绝对/相对分片都指向 relay。

        腾讯 CDN 的分片行自带 per-segment token（?index=..&token=..），
        丢掉 query 会直接 403，因此按「干净名字 -> 完整地址」建表，转发时回查。
        """
        out = []
        segmap = {}
        seg_no = 0

        def abs_url(u: str) -> str:
            return urllib.parse.urljoin(base_url, u)

        for line in raw.splitlines():
            s = line.strip()
            if not s:
                out.append("")
                continue
            if s.startswith("#"):
                # 处理 URI="..." 的属性（KEY / MAP / I-FRAME）
                def repl(mo):
                    nonlocal seg_no
                    seg_no += 1
                    full = abs_url(mo.group(1))
                    name = "%d_%s" % (seg_no, _seg_name(full))
                    if len(segmap) < 4000:
                        segmap[name] = full
                    return 'URI="/s/%s/seg/%d/%s"' % (sid, idx, name)
                out.append(re.sub(r'URI="([^"]+)"', repl, s))
                continue
            seg_no += 1
            full = abs_url(s)
            name = "%d_%s" % (seg_no, _seg_name(full))
            if len(segmap) < 4000:
                segmap[name] = full
            out.append("/s/%s/seg/%d/%s" % (sid, idx, name))
        return out, segmap

    def _pipe(self, url: str, ctype: str):
        h = self.app.dev.headers()
        h["Cookie"] = self.app.sess.cookie()
        rng = self.headers.get("Range")
        if rng:
            h["Range"] = rng
        req = urllib.request.Request(url, headers=h, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=30, context=self.app.up.ctx) as r:
                self.send_response(r.status)
                self.send_header("Content-Type", ctype)
                cl = r.headers.get("Content-Length")
                if cl:
                    self.send_header("Content-Length", cl)
                cr = r.headers.get("Content-Range")
                if cr:
                    self.send_header("Content-Range", cr)
                if r.headers.get("Accept-Ranges"):
                    self.send_header("Accept-Ranges", r.headers["Accept-Ranges"])
                self.end_headers()
                while True:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except urllib.error.HTTPError as e:
            self._json(e.code, {"ok": False, "msg": "upstream %s" % e.code})

    # ---------------- 透明代理（客户端不改逻辑，只把域名换成 relay） ---------------- #
    VINFO_HOSTS = ("vv6.video.qq.com", "svv.video.qq.com", "vv.video.qq.com")

    @staticmethod
    def _pb_path_from_body(body):
        """trpc 帧的 field7 就是 RPC path（/trpc.<service>/<method>）。

        App 侧 native 只把 host 当 base URL 用，真实 path 由 tag 在 native 内部
        查表得到、并不拼进 URL，所以落到中转时 path 是空的。这里直接从请求体
        （可能 gzip 压缩）里把 path 抽出来。
        """
        if not body:
            return ""
        raw = body
        if raw[:2] == b"\x1f\x8b":
            try:
                raw = gzip.decompress(raw)
            except Exception:  # noqa: BLE001
                return ""
        m = re.search(rb"(/trpc\.[A-Za-z0-9_.\-/]{4,200})", raw)
        return m.group(1).decode("utf-8", "replace") if m else ""

    def _pb_proxy(self):
        """KMM RPC 中转入口：/__pb/{s|p}/{host}{path}

        App 侧 AndroidTransportImpl.t() 把授权类 RPC 的 base URL 改写成
        http://relay/__pb/{s|p}/{orighost}，path 由 VBTransportBaseRequest.s0()
        单独带上，两者在 native 层拼接后落到这里。

        只替换 Cookie 为会员凭据，请求体与响应体一律原样透传 ——
        protobuf 不能改，任何字段改写都会让客户端解析失败。
        """
        p = urllib.parse.urlparse(self.path)
        m = re.match(r"^/__pb/([sp])/([^/]+)(/.*)?$", p.path)
        if not m:
            return self._json(400, {"ok": False, "msg": "bad pb path"})
        scheme = "https" if m.group(1) == "s" else "http"
        host = m.group(2).lower()
        rest = m.group(3) or ""
        if not host.endswith(".qq.com"):
            return self._json(403, {"ok": False, "msg": "host not allowed: %s" % host})
        body = self._read_body()
        if not rest:
            rest = self._pb_path_from_body(body)
        print("[PB] hdrs=%s path=%s" % (sorted(self.headers.keys()), rest), flush=True)
        if not rest:
            return self._json(400, {"ok": False, "msg": "no path (url & body both empty)"})
        url = "%s://%s%s" % (scheme, host, rest)
        if p.query:
            url += "?" + p.query
        h = {}
        for k in ("Content-Type", "Content-Encoding", "Accept", "Accept-Encoding",
                  "User-Agent", "Q-Guid", "Q-UA2", "X-Device-Id"):
            v = self.headers.get(k)
            if v:
                h[k] = v
        h.setdefault("Content-Type", "application/octet-stream")
        h["Cookie"] = self.app.sess.cookie()
        print("[PB] %s %s body=%dB ct=%s ce=%s"
              % (self.command, url[:110], len(body or b""),
                 (h.get("Content-Type") or "")[:40],
                 h.get("Content-Encoding") or "-"), flush=True)
        req = urllib.request.Request(url, data=body or None, headers=h,
                                     method=self.command)
        try:
            with urllib.request.urlopen(req, timeout=25, context=self.app.up.ctx) as r:
                raw = r.read()
                ctype = r.headers.get("Content-Type", "application/octet-stream")
                code = r.status
                up = dict(r.headers.items())
        except urllib.error.HTTPError as e:
            raw = e.read()
            code = e.code
            up = dict(e.headers.items())
            ctype = up.get("Content-Type", "application/octet-stream")
        except Exception as e:  # noqa: BLE001
            self.app.panel.log("pb", "透传失败 %s · %s" % (url[:80], e), "err")
            return self._json(502, {"ok": False, "msg": "upstream error: %s" % e})
        print("[PB] <- %d %dB ct=%s ce=%s"
              % (code, len(raw), ctype[:40], up.get("Content-Encoding") or "-"),
              flush=True)
        extra = {k: v for k, v in up.items()
                 if k.lower() in ("content-type", "content-encoding")}
        return self._send(code, raw, ctype, extra)

    def _mint_inline(self, vid: str, defn: str = "fhd") -> str:
        """用中转自己的会员会话签一份完整片单，分片地址全部绝对化到腾讯 CDN。

        为什么要这么做：App 的 vinfo 响应会把整份 m3u8 直接内联在 ul.m3u8 里
        （100KB 量级），播放器就是拿这份内联片单播的 —— ul.ui[].url 只是
        解析相对分片名用的「基址」。所以改 ui.url / hls.pt 对播放毫无影响，
        真正要换的是这份内联片单本身。

        内联片单的分片 token 是上游按客户端 cKey + 客户端权益签的，会员内容
        只给试看窗口。中转自己走 H5 通道用会员 Cookie 能签出全量片单，
        所以这里换掉它；分片仍然直连腾讯 CDN（域名白名单过得去），
        会员凭据只在中转手里。
        """
        ck = ("inline", vid, defn)
        now = time.time()
        with _WATCH_LOCK:
            ent = _WATCH.get(ck)
            if ent and now - ent["ts"] < _WATCH_TTL and ent.get("text"):
                return ent["text"]
        for d in (defn, "shd", "hd"):
            try:
                r = rsv.resolve(vid, self.app.dev.guid, self._watch_cookie(), d)
            except Exception:  # noqa: BLE001
                continue
            if not r.get("ok"):
                continue
            try:
                base, text = _fetch_m3u8_fastest(r.get("urls") or [r.get("url")])
            except Exception:  # noqa: BLE001
                continue
            bd = base if base.endswith("/") else base + "/"
            out = []
            for line in text.splitlines():
                t = line.strip()
                if not t:
                    continue
                if t.startswith("#"):
                    if 'URI="' in t:
                        pre, rest = t.split('URI="', 1)
                        uri, post = (rest.split('"', 1) + [""])[:2]
                        if not uri.startswith("http"):
                            uri = urllib.parse.urljoin(bd, uri)
                        t = pre + 'URI="' + uri + '"' + post
                    out.append(t)
                    continue
                if not t.startswith("http"):
                    t = urllib.parse.urljoin(bd, t)
                out.append(t)
            body = "\n".join(out) + "\n"
            # 对照实验：把片单换成必然连不上的黑洞。
            # 播放器若真的用 ul.m3u8，画面会立刻黑/报错；若照旧播，
            # 说明它压根没用这份内联片单（那就得换别的注入点）。
            if os.path.exists(os.path.join(HERE, "badinline")):
                body = ("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:10\n"
                        "#EXTINF:10.0,\nhttp://127.0.0.1:9/blackhole.ts\n"
                        "#EXT-X-ENDLIST\n")
                print("[INLINE] badinline 生效：片单已换成黑洞", flush=True)
            with _WATCH_LOCK:
                _WATCH[ck] = {"ts": now, "text": body, "defn": d}
            print("[INLINE] %s defn=%s 签发 %d 行" % (vid, d, len(out)), flush=True)
            return body
        return ""

    def _xml_ts_rewrite(self, raw: bytes, vid: str):
        """把 XML 版 vinfo 里 <ul><ui><url> 的播放地址换成中转 /ts/{sid}。

        为什么需要单独一套：JSON 版走的是 ul.ui[].url，XML 版（otype=xml，
        svv/vv6 那条原生通道）结构完全不一样，是 <ul><ui><url>…</url></ui></ul>。
        之前只改了 JSON，XML 一个字节都没动过 —— 正片播放器如果读的是 XML，
        那就等于什么都没改。
        """
        m = re.search(rb"<ul>([\s\S]*?)</ul>", raw)
        if not m or not vid:
            return raw, 0
        pub = (self.app.cfg.public_base or "").rstrip("/")
        blk = m.group(1)
        cnt = [0]

        def _rep(mm):
            u = mm.group(1).decode("utf-8", "replace")
            if "/ts/" in u or not u.startswith("http"):
                return mm.group(0)
            sid = self.app.plays.put({
                "vid": vid, "defn": "", "fmt": "",
                "urls": [{"url": u, "br": 0, "wh": ""}],
                "fn": "", "kind": "ts",
            })
            cnt[0] += 1
            print("[TSXML] %s -> /ts/%s" % (u[:60], sid), flush=True)
            return ("<url>%s/ts/%s</url>" % (pub, sid)).encode("utf-8")

        blk2 = re.sub(rb"<url>(http[^<]+)</url>", _rep, blk)
        if not cnt[0]:
            return raw, 0
        return raw[:m.start(1)] + blk2 + raw[m.end(1):], cnt[0]

    def _xml_unlock_rewrite(self, raw: bytes):
        """XML 版 vinfo 的会员降级改写 —— JSON 分支 freelmt 的 XML 对应物。

        为什么必须单独做一套：getvinfo 有两种响应格式。otype=json 走 JSON
        分支，能吃到 fl.fi[].lmt 降级；但有的剧/入口只走 XML（原生通道
        raw_only，实测 vid=y4643jdytep 就是），那条分支在 JSON 逻辑之前
        就 return 了，改写一个字节都不会生效。

        后果：会员档在 XML 里仍是 <lmt>1</lmt>，App 一看就走「登录/开通VIP」
        分支，连流都不去取 —— 而中转其实已经用会员 CK 签出了完整片单。

        XML 结构（实测）：
          <fl><cnt>2</cnt><fi><name>hd</name><lmt>0</lmt><sb>1</sb>...
                                     <preview>-8</preview>...</fi></fl>
          <vi><vid>..</vid><td>58</td>...<ul><ui><url>..</url>..</ui></ul></vi>
          <al><ai><lmt>0</lmt><name>标准</name><preview>-1</preview></ai></al>
          <preview>58</preview>   ← 顶层，试看秒数
        """
        txt = raw.decode("utf-8", "replace")
        m = re.search(r"<td>(\d+)</td>", txt)
        td = int(m.group(1)) if m else 0
        chg: list[str] = []

        def _fix(blk: str, tag: str) -> str:
            # lmt: 0=免费 1=VIP 3=付费 5=SVIP。只降 1/3，不动 5。
            def _lmt(mm):
                v = mm.group(1)
                if v in ("1", "3"):
                    chg.append("%s lmt %s->0" % (tag, v))
                    return "<lmt>0</lmt>"
                return mm.group(0)

            blk = re.sub(r"<lmt>(\d+)</lmt>", _lmt, blk)

            # sb: 非 0/1 的一律置 1（会员档可见但按试看处理的标记）
            def _sb(mm):
                v = mm.group(1)
                if v not in ("0", "1"):
                    chg.append("%s sb %s->1" % (tag, v))
                    return "<sb>1</sb>"
                return mm.group(0)

            blk = re.sub(r"<sb>(\d+)</sb>", _sb, blk)

            # preview: 0 < pv < td 时抬到整集，让客户端试看计时器永不触发
            if td > 0:
                def _pv(mm):
                    try:
                        v = int(mm.group(1))
                    except Exception:  # noqa: BLE001
                        return mm.group(0)
                    if 0 < v < td:
                        chg.append("%s preview %d->%d" % (tag, v, td))
                        return "<preview>%d</preview>" % td
                    return mm.group(0)

                blk = re.sub(r"<preview>(-?\d+)</preview>", _pv, blk)
            return blk

        def _fi(mm):
            blk = mm.group(1)
            nm = re.search(r"<name>([^<]*)</name>", blk)
            return "<fi>" + _fix(blk, nm.group(1) if nm else "fi") + "</fi>"

        txt = re.sub(r"<fi>([\s\S]*?)</fi>", _fi, txt)

        def _ai(mm):
            return "<ai>" + _fix(mm.group(1), "ai") + "</ai>"

        txt = re.sub(r"<ai>([\s\S]*?)</ai>", _ai, txt)

        # 顶层 preview 在 </fl> 之后，只改第一个
        if td > 0:
            pos = txt.find("</fl>")
            if pos > 0:
                head, tail = txt[:pos], txt[pos:]

                def _top(mm):
                    try:
                        v = int(mm.group(1))
                    except Exception:  # noqa: BLE001
                        return mm.group(0)
                    if 0 < v < td:
                        chg.append("top preview %d->%d" % (v, td))
                        return "<preview>%d</preview>" % td
                    return mm.group(0)

                tail = re.sub(r"<preview>(-?\d+)</preview>", _top, tail, count=1)
                txt = head + tail

        if not chg:
            return raw, 0
        print("[XMLUNLOCK] %s" % " | ".join(chg[:8]), flush=True)
        return txt.encode("utf-8"), len(chg)

    def _vinfo_proxy(self, target: str | None = None, rest: str | None = None,
                     raw_only: bool = False, pass_q: bool = False):
        """把 getvinfo 原样转发，只替换 Cookie。

        客户端（LSPosed 模块）把请求 URL 的 host 改成 relay，并带上 X-Relay-Host
        与原始路径；这里按白名单还原成上游地址，注入池里的会员凭据后回传原始字节。
        这样 App 侧拿到的仍是它自己那套 okhttp Response，播放器无需任何改动。

        另一种调用方式（target/rest 由调用方给定）是给 native 层用的：
        libtvkplayer.so 里写死了 https://vv6.video.qq.com/getvinfo 这些地址，
        我们把 so 里的字符串改写成 /v /c /b 三个短路径，由路由把 target/rest 填好。
        """
        p = urllib.parse.urlparse(self.path)
        path = p.path
        qs = p.query
        # 设备标识，只用于日志把「哪台机 / 哪一集 / 改没改成」串起来。
        # native 入口没有头，留 "-"。
        _gate_guid = "-"
        # 「是不是客户端主路径」必须在入口就记下来。
        # 坑：下面 if target is None 的分支里会把 target 重新赋成 X-Relay-Host
        # 的值，之后再写 `target is None` 就永远是 False —— 响应缓存和指纹改写
        # 一度都挂在这上面，于是双双变成死代码（缓存从上线起一次都没命中过）。
        _is_client = (target is None)
        if target is None:
            if not self._relay_key_ok():
                return self._json(403, {"ok": False, "msg": "bad relay key"})
            # ---- 设备准入 ----
            # relay_key 是打包进 APK 的常量，反编译就能拿到；单靠它等于
            # 「谁拿到包谁都能看」，面板里的设备管理形同虚设（实测：带对 key
            # + 随便编一个 guid，getvinfo 直接 200）。
            #
            # 这里再要一层设备级凭据：
            #   X-Client-Guid  —— 客户端按 android_id 派生，每台机唯一
            #   X-Access-Code  —— 配对码，写在包里，可在面板随时轮换
            #
            # gate_check 的行为取决于面板 gate_on 开关：
            #   开  → 新设备默认 pending，必须给对 access_code 才放行
            #   关  → 只拦显式 blocked 的设备（不影响老客户端）
            # 所以这段在开关关着时是安全的，不会把现有客户端挡在外面。
            _ident = {
                "guid": self.headers.get("X-Client-Guid", ""),
                "qimei36": self.headers.get("X-Client-Qimei", ""),
                "model": self.headers.get("X-Client-Model", ""),
                "brand": self.headers.get("X-Client-Brand", ""),
                "sdk": self.headers.get("X-Client-Sdk", ""),
            }
            _code = (self.headers.get("X-Access-Code") or "").strip()
            _ok, _dev, _why = self.app.panel.gate_check(
                _ident, _code, self._client_ip(),
                self.headers.get("User-Agent", ""), "android")
            _gate_guid = (_dev.get("guid", "") or "-")[:12]
            if not _ok:
                try:
                    self.app.panel.log(
                        "gate", "拒绝取流 %s · %s" % (_dev.get("guid", "")[:12], _why), "warn")
                except Exception:  # noqa: BLE001
                    pass
                # 这里故意用 502 而不是 403。
                #
                # 实测（朋友那台设备）：返回 4xx + JSON 时，客户端会把它当成
                # 「这一集没有可用片源」，然后按 vid 把结果缓存住 —— approve
                # 之后同一集再也不发请求，界面永远停在付费墙，只能 pm clear。
                #
                # 502 会被 okhttp 当网络故障，客户端不缓存片源，下次点播重试。
                # 代价是用户看到的是「网络异常」而不是「设备待审批」，但面板
                # 日志里照样记「拒绝取流 <guid> · pending」，排查不受影响。
                return self._send(
                    502,
                    ('QZOutputJson={"s":"f","em":0,"exem":0,"msg":"device %s",'
                     '"type":-1,"code":"-1"};' % _why).encode("utf-8"),
                    "application/javascript; charset=utf-8")
            target = (self.headers.get("X-Relay-Host") or "").strip().lower()
            if target not in self.VINFO_HOSTS:
                return self._json(400, {"ok": False, "msg": "host not allowed: %s" % target,
                                        "allow": list(self.VINFO_HOSTS)})
            prefix = "/__vinfo"
            rest = path[len(prefix):] or "/getvinfo"
        else:
            # native 入口：so 里的 URL 缓冲区只有 33 字节，它自己追加的
            # "&otype=json" 会被截断成 "&o"/"&otyp" 这种残片，透给上游会拿到
            # 畸形结果（实测上游回 79KB 垃圾，播放器报 703120200）。
            #
            # 但注意：native 追加的其实是 otype=ojson（加密 JSON），不是 json。
            # checktime 的请求里能看到完整残片：「/c?k=7&&&&me?otype=ojson&randnum=」。
            # native 拿到 ojson 会自己在本地解密，我们只要把上游的 {"anc":...}
            # 原样透回去即可；之前固定成 json 回明文，它解不出来就统一报
            # 「网络状况异常 703120200」。
            _rnd = ""
            _m = re.search(r"randnum=([0-9.]+)", qs)
            if _m:
                _rnd = "randnum=%s&" % _m.group(1)
            qs = _rnd + "otype=ojson"
            if pass_q:
                # 全透明模式（hosts 重定向 + 真域名证书）：查询串一个字都不改，
                # native 看到的就是它自己发的那一串，最接近直连真上游。
                qs = p.query

        # ===== 查询串里的设备指纹（先于 url 拼接）=====
        # checktime / batchvinfo / vinfocheck 的 guid 在 query 里，不在 body 里。
        # 之前只改了 body，于是每次起播后 native 都会拿朋友那台的真实 guid 打一次
        # checktime —— 上游照样能看到「第二台设备」，指纹统一只做了一半。
        #
        # 实测安全性（同一串 checktime，只换 guid）：
        #   <FRIEND_GUID>（朋友那台） → 200 {"s":"o",...,"pos":"---"}
        #   <OWNER_GUID>（机主那台）  → 200 {"s":"o",...,"pos":"---"}
        # 响应结构完全一致，说明 guid 不参与签名校验，改它不会让 checktime 失效。
        _fp_lv = 0
        if _is_client and not raw_only and self.app.cfg.mode != "probe":
            _fp_lv = fp_level()
            if _fp_lv >= 2 and qs:
                _qs_new, _qs_chg = fp_rewrite(qs.encode("utf-8"), _fp_lv)
                if _qs_chg:
                    qs = _qs_new.decode("utf-8")
                    print("[FP-QS] %s %s" % (path[:24], " | ".join(_qs_chg)),
                          flush=True)
        url = "https://%s%s%s" % (target, rest, ("?" + qs) if qs else "")
        body = self._read_body()
        if body and os.path.exists(os.path.join(HERE, "dumpbody")):
            try:
                with open(os.path.join(HERE, "last_body.txt"), "wb") as _bf:
                    _bf.write(body)
            except Exception:  # noqa: BLE001
                pass
        # getvinfo 的完整表单单独留一份。
        # 为什么要单独存：last_body.txt 会被 /batchvinfo 覆盖，而 batch 的
        # body 里 vid 是空的，拿去做 cKey 替换实验没法用。
        if body and "/getvinfo" in path:
            try:
                if _form_get(body, "vid"):
                    with open(os.path.join(HERE, "last_getvinfo_body.txt"), "wb") as _gf:
                        _gf.write(body)
            except Exception:  # noqa: BLE001
                pass
        try:
            print("[BODY] path=%s len=%d CL=%s TE=%s CT=%s UA=%s"
                  % (self.path[:60], len(body or b""),
                     self.headers.get("Content-Length"),
                     self.headers.get("Transfer-Encoding"),
                     (self.headers.get("Content-Type") or "")[:40],
                     (self.headers.get("User-Agent") or "")[:24]), flush=True)
        except Exception:  # noqa: BLE001
            pass
        # ===== otype=ojson 降级成 json：让改写有落点 =====
        #
        # 现象（journalctl 里能直接看到的一对）：
        #   19:55:19  body 5383B  →  [UNLOCK] vid=g00486ifroy preview 180->1315(整集)
        #   19:55:15  body 4759B  →  [NATIVE-OJ] 加密信封 27360B 原样透传
        # 同样一台手机、同一个剧，只因为这一次请求带了 otype=ojson，上游回
        # {"anc":...} 加密信封，中转一个字段都改不了，只能原样透回 —— 客户端
        # 本地解出来就是「未登录 + preview=180」的原始答案。这就是代码里早就
        # 记下的那句「有的剧能过试看、有的剧必停在试看结束」。
        #
        # 为什么之前没修：这段降级逻辑写在 _inject_identity() 里，而
        # _inject_identity() 只有 ident 开关存在时才被调用（ident 默认关，
        # 因为身份注入会触发 703120200）。结果就是降级逻辑一起被关掉了。
        # 这里把它拆出来单独生效：只改 otype 这一个字符，不碰身份字段。
        #
        # 为什么只改 otype 不删 encryptVer：实测同时删掉 encryptVer 会被上游
        # 判成坏请求（em=85 exem=-12「播放错误，请尝试重启应用」）。
        #
        # ===== 2026-12-12 20:00 实测结论：这条降级对本客户端有害，勿开 =====
        #
        # 开关 ojson2json 打开后，同一个 4759B 的 ojson 请求：
        #   开 → [OJSON2JSON] otype ojson->json 1 处 → [UNLOCK] preview 120->1188
        #        → 客户端弹「网络状况异常，请尝试切换网络重试」错误码 703120200
        #   关 → [NATIVE-OJ] 加密信封原样透传 → 不报错
        #
        # 原因：客户端是**按自己发出的请求**决定怎么解析响应的。它发了 ojson
        # 就只认 {"anc":...} 信封，收到明文 JSON 直接判异常。所以「让上游回明文」
        # 这条路对 ojson 请求走不通，改 body 也没用（客户端状态在它自己那边）。
        #
        # 实测的可用行为：客户端吃 703120200 后会自己重试，重试请求是明文
        # （4759B ojson → 4782B json），那一次能拿到 [UNLOCK] 并正常起播。
        # 即 ojson 的代价是「首次播放失败一次、需要重试」，不是死路。
        #
        # 真正干净的做法（未做）：ojson 信封用**同一个请求里的 cKey** 加密，
        # 而 cKey 就在 body 里（cKey=--01...）。理论上可以取该 cKey 解密 anc、
        # 改写 preview/lmt、再原样加密封回，客户端完全无感。resolver.py 里
        # 「App 通道 cKey 造不出来」说的是**凭空生成**，不是「拿到已知 cKey 用不了」。
        #
        # 开关 ojson2json（默认关闭，且已验证不要打开）。
        if (body and os.path.exists(os.path.join(HERE, "ojson2json"))
                and self.app.cfg.mode != "probe"):
            _n_oj = body.count(b"otype=ojson") + body.count(b'"otype":"ojson"') \
                + body.count(b'"otype": "ojson"')
            if _n_oj:
                body = (body.replace(b"otype=ojson", b"otype=json")
                        .replace(b'"otype":"ojson"', b'"otype":"json"')
                        .replace(b'"otype": "ojson"', b'"otype": "json"'))
                print("[OJSON2JSON] otype ojson->json %d 处（len %d）"
                      % (_n_oj, len(body)), flush=True)

        # ===== 去广告：把「未登录时跳过自售广告」置为 true =====
        #
        # getvinfo 表单里的 adpass 是客户端声明的广告能力包，里面有一个
        # shouldSkipCustomAdWithoutLogin（未登录时是否跳过自售广告）。
        # 朋友端一直是未登录状态，把这个置 true，等于告诉投放侧「这台设备
        # 没有登录，别投自售品牌广告」。
        #
        # 注意编码是**双重**的：明文 {"a":false} -> %7B%22a%22%3Afalse%7D
        # -> 再编一次 %257B%2522a%2522%253Afalse%257D。
        # 所以三种形态都要覆盖，漏一种就等于没改。
        #
        # 为什么只改这一个字段：它是「广告要不要投」的输入，不是广告内容本身。
        # 拦素材（pgdt.gtimg.cn）只能治标 —— 实测自售品牌广告的素材不走广点通，
        # 拦了照样播（那条「19 秒后可跳过广告」就是）。
        # 开关 noad。
        #
        # ===== 2026-12-12 20:20 实测结论：本条无效，已关 =====
        #
        # 同时做了三件事（开关 noad 打开后）：
        #   1. shouldSkipCustomAdWithoutLogin: false -> true   （命中 1 处）
        #   2. spinsertion / spadseg / sppreviewtype 归零        （命中 3 处）
        #   3. 客户端侧拦 pgdt.gtimg.cn 等 GDT 素材域名
        # 结果：详情页顶部「48 秒后可跳过广告」的品牌广告、信息流「广告」卡片
        # 一个都没少，照常播放。只有 GDT 的素材请求被吞掉，副作用是首页顶部
        # 留下一条空白灰带（对比实验：关掉拦截灰带消失）——净负面。
        #
        # 结论：这套广告不受 vinfo 请求里的「能力声明」控制。投放决策走的是
        # KMM/trpc 私有 RPC（TVKVodAdInfo、AdPreGetAdvertisement），不经过
        # okhttp，所以在 okhttp 出口既拦不到、也改不了。要真去广告只能改 dex，
        # 见 README「去广告」一节。
        if body and os.path.exists(os.path.join(HERE, "noad")):
            _ad_pats = (
                (b"shouldSkipCustomAdWithoutLogin%2522%253Afalse",
                 b"shouldSkipCustomAdWithoutLogin%2522%253Atrue"),
                (b"shouldSkipCustomAdWithoutLogin%22%3Afalse",
                 b"shouldSkipCustomAdWithoutLogin%22%3Atrue"),
                (b'"shouldSkipCustomAdWithoutLogin":false',
                 b'"shouldSkipCustomAdWithoutLogin":true'),
            )
            _ad_n = 0
            for _pa, _pb in _ad_pats:
                if _pa in body:
                    _ad_n += body.count(_pa)
                    body = body.replace(_pa, _pb)
            if _ad_n:
                print("[NOAD] shouldSkipCustomAdWithoutLogin -> true %d 处"
                      % _ad_n, flush=True)

            # 广告能力声明字段一并归零。
            # spinsertion=1（支持插入广告）、spadseg=3（广告分段能力）、
            # sppreviewtype=1（支持试看广告）—— 这些是客户端告诉投放侧
            # 「我这台设备能播广告」。归零等于自报「没有广告能力」。
            # 用等长替换（1->0）避免动 Content-Length。
            _cap_n = 0
            for _k in (b"spinsertion", b"spadseg", b"sppreviewtype"):
                _i = 0
                while True:
                    _j = body.find(_k + b"=", _i)
                    if _j < 0:
                        break
                    _v = _j + len(_k) + 1
                    _e = _v
                    while _e < len(body) and body[_e:_e + 1] not in (b"&", b" "):
                        _e += 1
                    _val = body[_v:_e]
                    # 只处理单字符数字值：等长替换，绝不动 Content-Length。
                    # 多位的（例如 spadseg=13）跳过，宁可不改也不改坏。
                    if len(_val) == 1 and _val.isdigit() and _val != b"0":
                        body = body[:_v] + b"0" + body[_e:]
                        _cap_n += 1
                    _i = _v
            if _cap_n:
                print("[NOAD] 广告能力字段归零 %d 处" % _cap_n, flush=True)

        # ===== 设备指纹统一（表单部分）=====
        # 只在「客户端主路径」上做（_is_client）。native 入口是播放器的
        # 短链请求，body 是另一套参数，且 raw_only 时约定一个字节都不改。
        # probe 模式也不改 —— 那个模式的用途就是「上游看到的与 App 直连一致」。
        # 级别已经在上面（拼 url 之前）读过了，这里复用，不重复读文件。
        if _is_client and not raw_only and self.app.cfg.mode != "probe" and _fp_lv > 0:
            body, _fp_chg = fp_rewrite(body, _fp_lv)
            if _fp_chg:
                print("[FP] lv=%d vid=%s dev=%s %s"
                      % (_fp_lv,
                         (_form_get(body, "vid") or "?")[:14],
                         _gate_guid,
                         " | ".join(_fp_chg)), flush=True)

        # probe 模式：原样转发 App 自己的表单和 Cookie，一个字节都不改。
        # 用途是判定「中转重建 cookie / 注入身份」到底有没有副作用——
        # 上游看到的应与 App 直连时完全一致。
        # 对照开关 nativefast：直接回放上次抓到的响应，完全不访问上游。
        # 用来区分「native 拒绝内容」和「native 等不及（CGI 超时）」——
        # TNet 的日志显示请求发出约 0.4s 就被销毁，而走上游往返要 1s 以上。
        if raw_only and os.path.exists(os.path.join(HERE, "nativefast")):
            _cache = os.path.join(HERE, "last_native_out.bin")
            if os.path.exists(_cache):
                _raw = open(_cache, "rb").read()
                print("[NATIVE-FAST] 命中缓存 %dB（不访问上游）" % len(_raw), flush=True)
                return self._send(200, _raw, "text/html; charset=utf-8")

        probe = (self.app.cfg.mode == "probe")
        if not probe:
            # ===== 身份字段注入：默认关闭，已实测会毁掉播放 =====
            #
            # 曾经的设想：客户端表单里 vuserid 是空的（App 认为自己未登录），
            # 上游以表单为准，所以往表单里补上会员的 vuserid/vusession/openid/
            # access_token/is_login/login_type/main_login 七个字段，让上游按会员下发。
            #
            # 实测结论（同一台机器、同一网络、同一个 APK 的 A/B）：
            #   注入 ON  → 请求侧表单变会员，上游回 login=6、preview=-8、
            #              fl.cnt=8 的完整片单，但 App 立刻弹「网络状况异常 703120200」；
            #   注入 OFF → 上游按表单判 login=-2，中转只改响应里的 preview/login，
            #              App 正常播放（爱情公寓3 播到 06:02/46:15）。
            #
            # 原因：App 自己发的是「未登录」请求，却收到会员级片单，
            # 两者不一致，TVK 判成异常。数据本身没错，是「太好」了。
            # 上游本来也不看这几个字段判会员（始终 login=-2），注入纯属有害无益。
            #
            # 所以默认不注入。只有 touch ident 才启用，留给以后做对照实验。
            if os.path.exists(os.path.join(HERE, "ident")):
                body = self.app.up._inject_identity(body)
            try:
                if body and len(body) > 200:      # 只记真正的 getvinfo 表单，避免被空 body 覆盖
                    with open(os.path.join(HERE, "last_body_out.txt"), "w",
                              encoding="utf-8") as _f:
                        _f.write(body.decode("utf-8", "replace"))
            except Exception:  # noqa: BLE001
                pass

        client_ck = (self.headers.get("Cookie") or "").strip()
        # 采集：客户端自己的 Cookie 里若带 vqq_vusession（说明 App 已登录），
        # 落一份到本地，用于把手机上的真实会话导入账号池。
        if "vqq_vusession" in client_ck:
            try:
                _p = os.path.join(HERE, "client_cookie.txt")
                with open(_p, "w") as _f:
                    _f.write(client_ck)
                os.chmod(_p, 0o600)
            except Exception:  # noqa: BLE001
                pass
        if probe:
            # 完全照抄客户端的身份头，连 relay 自己的 device 都不掺
            h = {}
            for k in ("Q-Guid", "Q-UA2", "Q-UA", "X-Device-Id", "User-Agent"):
                v = self.headers.get(k)
                if v:
                    h[k] = v
            h["Cookie"] = client_ck or self.app.sess.cookie()
        else:
            h = self.app.dev.headers()
            # 对照开关 nock：不注入中转自己的会员 Cookie，原样用客户端的（通常是空的）。
            # 用来判定 em=94 是不是「会员 Cookie 与请求里的 guid/cKey 不属于同一台设备」
            # 引起的 —— 若 nock 下 em 变 0，就证明上游在校验 Cookie 与 cKey 的绑定关系。
            if os.path.exists(os.path.join(HERE, "nock")):
                h["Cookie"] = client_ck
            else:
                # 必须用 _watch_cookie()（session_blob 优先，服务端会自动续期），
                # 不能用 self.app.sess.cookie()（账号池快照，可能已过期）。
                #
                # 实测（同一 vid n0024y3dn82、同一份表单，只换 Cookie 来源）：
                #   session_blob   login=6  1920x1080  245 片 / 2767 秒  ← 整集
                #   state.session  login=-2 1280x720    29 片 /  333 秒  ← 试看
                #   pool.primary   login=-2 1280x720    29 片 /  333 秒  ← 试看
                #   （空）          login=0  1280x720    29 片 /  333 秒  ← 试看
                #
                # 账号池那两份会话虽然 uid 相同，但 vusession 已失效，上游按匿名处理，
                # 于是播放器只拿到 5 分钟试看片单 —— 这正是「改 preview/et/pt 全都没用」
                # 的真正原因：不是字段改不动，是 token 一开始就按未登录签的。
                h["Cookie"] = self._watch_cookie()
        h["Content-Type"] = self.headers.get("Content-Type",
                                            "application/x-www-form-urlencoded")
        for k in ("Q-Guid", "Q-UA2", "X-Device-Id", "User-Agent"):
            v = self.headers.get(k)
            if v:
                h[k] = v
        # 级别 3：出站身份头也统一。Q-Guid / X-Device-Id 是上游认设备的另一个入口，
        # 只改 body 不改头，等于一台设备同时报两个 guid，比不改更可疑。
        if _fp_lv >= 3:
            _fpt = fp_target()
            for _hk in ("Q-Guid", "X-Device-Id"):
                h[_hk] = _fpt["guid"]
        # native 入口且 raw_only 时，透传客户端自己的 Accept-Encoding：
        # 若它按 gzip 解而我们回明文，解压失败就会报「网络状况异常」。
        h["Accept-Encoding"] = (self.headers.get("Accept-Encoding") or "identity") \
            if raw_only else "identity"
        up_hdrs = {}
        # ---- 响应缓存：命中就直接回，不打上游 ----
        # 只缓存客户端主路径（_is_client）且 vid 非空的响应。
        # native 入口和 vid 为空的探测请求不缓存（参数不完整，命中率低、易串味）。
        _ckey = None
        if _is_client and not raw_only:
            try:
                _v0 = _form_get(body, "vid") or _form_get(qs, "vid")
                _d0 = _form_get(body, "defn") or "auto"
                _k0 = _form_get(body, "cKey") or ""
                if _v0:
                    _ckey = (_v0, _d0, hash(_k0) & 0xFFFFFFFF)
            except Exception:  # noqa: BLE001
                _ckey = None
        if _ckey is not None:
            _now0 = time.time()
            with _VINFO_CACHE_LOCK:
                _hit = _VINFO_CACHE.get(_ckey)
                if _hit is not None and _hit[0] > _now0:
                    print("[VCACHE] hit vid=%s defn=%s dev=%s age=%.0fs"
                          % (_ckey[0], _ckey[1], _gate_guid, _now0 - _hit[1]), flush=True)
                    return self._send(_hit[2], _hit[3], _hit[4])
                if _hit is not None:
                    _VINFO_CACHE.pop(_ckey, None)
        req = urllib.request.Request(url, data=body or None, headers=h,
                                     method=self.command)
        try:
            with urllib.request.urlopen(req, timeout=25, context=self.app.up.ctx) as r:
                raw = r.read()
                ctype = r.headers.get("Content-Type", "text/xml; charset=utf-8")
                code = r.status
                up_hdrs = dict(r.headers.items())
        except urllib.error.HTTPError as e:
            raw = e.read()
            ctype = "text/xml; charset=utf-8"
            code = e.code
        except Exception as e:  # noqa: BLE001
            self.app.panel.log("vinfo", "透明转发失败 %s · %s" % (url[:80], e), "err")
            return self._json(502, {"ok": False, "msg": "upstream error: %s" % e})

        # 对照实验开关 nativeraw：native 入口只做透明转发，一个字节都不改。
        # 用来判断「播放失败」到底是我们的字段改写引起的，还是转发链路本身不行。
        if raw_only:
            # 关键：上游按 gzip 回了就必须解压后再发。之前把 Content-Encoding 头
            # 跳过、却把 gzip 字节原样透传，native 拿到的是裸 deflate 流，解不出
            # JSON 就统一报「网络状况异常 703120200」——这不是上游拒绝，是我们
            # 自己把响应发坏了。
            _enc = (up_hdrs or {}).get("Content-Encoding", "") or ""
            _orig = len(raw)
            # 对照开关 nativegz：不解压，原样把 gzip 字节 + Content-Encoding 头
            # 一起透传。用来验证 native 的 HTTP 客户端是不是「要了 gzip 就无脑
            # inflate」，那种情况下发明文反而会解压失败。
            _keep_gz = os.path.exists(os.path.join(HERE, "nativegz"))
            if not _keep_gz:
                if "gzip" in _enc.lower():
                    try:
                        raw = gzip.decompress(raw)
                    except Exception as _e:  # noqa: BLE001
                        print("[NATIVE-RAW] gzip 解压失败 %s" % _e, flush=True)
                elif "deflate" in _enc.lower():
                    try:
                        raw = zlib.decompress(raw)
                    except Exception:  # noqa: BLE001
                        try:
                            raw = zlib.decompress(raw, -zlib.MAX_WBITS)
                        except Exception as _e:  # noqa: BLE001
                            print("[NATIVE-RAW] deflate 解压失败 %s" % _e, flush=True)
            _skip = ("content-length", "transfer-encoding", "connection",
                     "keep-alive", "date", "server")
            if not _keep_gz:
                _skip = _skip + ("content-encoding",)
            _extra = {k: v for k, v in (up_hdrs or {}).items() if k.lower() not in _skip}
            print("[NATIVE-RAW] %s %s %dB(gz %dB) enc=%s -> %s %dB hdr=%s"
                  % (self.command, url[:60], _orig, _orig, _enc or "-",
                     "原样" if _keep_gz else "明文", len(raw),
                     ",".join(sorted(_extra.keys()))[:70]), flush=True)
            try:
                with open(os.path.join(HERE, "last_native_out.bin"), "wb") as _f:
                    _f.write(raw)
            except Exception:  # noqa: BLE001
                pass
            # 内联片单替换（开关 inlineplay）：原生通道回的是 XML，
            # <m3u8> 里就是播放器真正拿来播的片单。这条分支在 JSON 改写之前
            # 就 return 了，所以必须在这里单独处理，否则永远改不到。
            # XML 版 <url> 改写：这条分支在 JSON 逻辑之前就 return 了，
            # 必须在这里单独处理，否则原生通道的播放地址永远改不到。
            if (not _keep_gz and b"<ul>" in raw
                    and os.path.exists(os.path.join(HERE, "tsrewrite"))):
                _mv0 = re.search(rb"<vid>([A-Za-z0-9]+)</vid>", raw)
                _xvid0 = _mv0.group(1).decode("ascii", "replace") if _mv0 else ""
                raw, _n0 = self._xml_ts_rewrite(raw, _xvid0)
                if _n0:
                    print("[TSXML] native 分支改写 %d 处" % _n0, flush=True)
            # 会员降级（开关 freelmt）的 XML 版。
            # 与上面 tsrewrite 的区别：那条改的是播放地址（已验证改不动，
            # 播放器不读 <url>），这条改的是权益标记（lmt/sb/preview），
            # 而权益标记 App 是认的 —— 它决定了走「播放」还是「开通VIP」。
            if (not _keep_gz and os.path.exists(os.path.join(HERE, "freelmt"))
                    and b"<fl>" in raw):
                raw, _nu0 = self._xml_unlock_rewrite(raw)
                if _nu0:
                    print("[XMLUNLOCK] native 分支 %d 处" % _nu0, flush=True)
            if (not _keep_gz and os.path.exists(os.path.join(HERE, "inlineplay"))
                    and b"<m3u8>" in raw):
                _mv = re.search(rb"<vid>([A-Za-z0-9]+)</vid>", raw)
                _xvid = _mv.group(1).decode("ascii", "replace") if _mv else ""
                _mm = re.search(rb"<m3u8>([\s\S]*?)</m3u8>", raw)
                if _xvid and _mm:
                    _pv = self._mint_inline(_xvid)
                    if _pv:
                        _esc = (_pv.replace("&", "&amp;").replace("<", "&lt;")
                                .replace(">", "&gt;").replace("\n", "&#xA;"))
                        raw = raw[:_mm.start(1)] + _esc.encode("utf-8") + raw[_mm.end(1):]
                        print("[INLINE] 1 份内联片单已替换（native xml vid=%s）" % _xvid,
                              flush=True)
            return self._send(code, raw, ctype, _extra)

        # ojson 加密信封（{"anc":"..."}）：native 拿到后自己在本地用 cKey 解密，
        # 任何字段改写都会破坏密文，所以原样透回。这条分支专门给 native 用。
        # 对照开关 passthru：所有 vinfo 一律原样回上游字节，一个字段都不改。
        # 用来判定「703120200 到底是 native 链路的问题，还是我们改写引起的」。
        if os.path.exists(os.path.join(HERE, "passthru")):
            _enc0 = (up_hdrs or {}).get("Content-Encoding", "") or ""
            if "gzip" in _enc0.lower():
                try:
                    raw = gzip.decompress(raw)
                except Exception:  # noqa: BLE001
                    pass
            print("[PASSTHRU] %s %s %dB 原样" % (self.command, url[:60], len(raw)),
                  flush=True)
            try:
                with open(os.path.join(HERE, "last_passthru.bin"), "wb") as _f:
                    _f.write(raw)
            except Exception:  # noqa: BLE001
                pass
            return self._send(code, raw, ctype)

        if b'"anc"' in raw[:300]:
            _enc2 = (up_hdrs or {}).get("Content-Encoding", "") or ""
            if "gzip" in _enc2.lower():
                try:
                    raw = gzip.decompress(raw)
                except Exception:  # noqa: BLE001
                    pass
            print("[NATIVE-OJ] 加密信封 %dB 原样透传 enc=%s" % (len(raw), _enc2 or "-"),
                  flush=True)
            return self._send(code, raw, ctype)

        # 上游在 otype=json 时返回的是 "QZOutputJson={...};" 这种带前缀的明文包，
        # 首字符不是 {，下面所有按 JSON 解析/改写的逻辑都会整段跳过（这就是
        # 「换成明文了但字段还是没改」的原因）。这里先剥掉外壳，回程再套回去。
        _qpfx = b""
        _qsfx = b""
        if raw.startswith(b"QZOutputJson="):
            _qpfx = b"QZOutputJson="
            _inner = raw[len(_qpfx):].strip()
            if _inner.endswith(b";"):
                _qsfx = b";"
                _inner = _inner[:-1]
            raw = _inner

        # 诊断：把真正的 getvinfo 响应落盘一份，用于逐字段比对上游到底怎么判我们
        try:
            if body and len(body) > 200 and "getvinfo" in rest:
                with open(os.path.join(HERE, "last_resp.txt"), "wb") as _f:
                    _f.write(raw)
        except Exception:  # noqa: BLE001
            pass

        # 试验：试看时间窗回写。vl.vi[].ul.ui[].hls 是 HLS 可播窗口 {st:0, et:300}，
        # 即"只允许播前 300 秒"。顶层 preview 已验证无效（改 7200 仍在 300s 切断），故只改 et。
        _et_before = raw.count(b'"et":300')
        if _et_before:
            raw = raw.replace(b'"et":300', b'"et":7200')
            try:
                self.app.panel.log("play", "改写 hls.et 300 -> 7200（%d 处）" % _et_before, "warn")
            except Exception:
                pass

        # ============ 关于下面这些「解锁」改写的重要结论 ============
        #
        # 已用受控实验证伪：改 preview / et / clip / login 这几个字段，
        # 对「能不能真的看到完整内容」没有任何作用。证据：
        #
        # 同一个 vid（爱情公寓3 第3季第2集 n0024y3dn82）、同一份会员 Cookie：
        #   - vinfo 里 preview=300（试看 5 分钟）、td=2766（整集 46 分钟）
        #   - 把 preview 改成 -8、pt 从 0325_ 改成 2767_、et 300 改 7200
        #   - 然后去 CDN 取片单：只有 29 段 / 333 秒，正好卡在 300 秒
        #   - 把 pt 前缀换成 055/001/9999/000 分别再取：全都是同一份 29 段
        #
        # 也就是说 CDN 片单长度是由 URL 路径里那段长 token 决定的，
        # token 在 vinfo 阶段就已按权益签发完毕；m3u8 文件名前缀纯属装饰。
        # 对照：同一 Cookie 取第1集（免费）preview=2767=整集，片单也是整集。
        #
        # 结论：真正的门槛是「上游签发 token 时按不按会员算」。
        # 只要上游认会员，preview 自然是 -8、片单自然是完整，根本不用改字段；
        # 上游不认会员，改字段只会让 App 拿到「看起来是会员」的响应，
        # 而播放器一取片单就撞墙。下面的改写因此只保留作诊断/日志用途。
        #
        # 另：往 POST 表单里塞 vuserid/vusession/openid/... 七个身份字段，
        # 会让 App 收到 login=6 却发的是未登录请求，直接判异常 703120200。
        # 已改为默认不注入（见上面 ident 开关）。
        # ==========================================================
        em = ""
        login_v = ""
        jd = None
        if raw[:1] in (b"{", b"["):
            try:
                jd = json.loads(raw.decode("utf-8", "replace"))
                if isinstance(jd, dict):
                    em = str(jd.get("em", ""))
                    login_v = str(jd.get("login", ""))
            except Exception:
                jd = None
        if not em:
            m = re.search(rb"<em>(\d+)</em>", raw)
            if m:
                em = m.group(1).decode()
        vid = _form_get(body, "vid") or _form_get(qs, "vid")
        # App 用 JSON 体时表单解析取不到 vid，回落到响应里的真实 vid，
        # 否则下面依赖 vid 的改写（[RELAYPLAY] 等）会整段跳过。
        if not vid and isinstance(jd, dict):
            try:
                vid = str((((jd.get("vl") or {}).get("vi") or [{}])[0]).get("vid") or "")
            except Exception:  # noqa: BLE001
                vid = ""

        # 解锁试看窗口：App 通道即使 login=6 也会带 preview=225、档位 sb=4（会员档可见但按试看处理）。
        # 但 ul.m3u8 本身是完整 VOD 列表（td≈正片时长），说明流没被截断，卡的是客户端字段。
        # 这里把 preview 归一到 -8（无限），并把 lmt<=1 的档位 sb 置 1；lmt=5(SVIP) 不动，避免谎报 4K。
        if isinstance(jd, dict):
            _chg = []
            _pv = jd.get("preview")
            # 重要：preview 必须保持上游原值（300），不要改成 -8。
            # 实测改成 -8 后播放器按「整集 2766 秒都可播」去取后续分段，
            # 而 CDN 只授权 333 秒，要不到就静默黑屏 —— 画面全黑、无任何提示。
            # 真正的解锁来源是 login -2 -> 6：App 一旦自认会员就不再走试看计时器，
            # preview=300 也不再生效（实测第3集播到 13 分 48 秒仍在继续）。
            # 仅排查时用 unlockpreview 开关临时打开。
            if isinstance(_pv, int) and _pv > 0 and os.path.exists(
                    os.path.join(HERE, "unlockpreview")):
                jd["preview"] = -8
                _chg.append("preview %s->-8" % _pv)
            # 片单已经是整集时，把 preview 抬到整集时长，让客户端的试看计时器永远不触发。
            # 与 unlockpreview 的区别：这里给的是一致值（片单真有这么长），
            # 不是谎报 -8，所以不会出现「按整集取分段但 CDN 只授权 300 秒」的黑屏。
            if os.path.exists(os.path.join(HERE, "freelmt")):
                try:
                    _td = float((((jd.get("vl") or {}).get("vi") or [{}])[0])
                                .get("td") or 0)
                except Exception:  # noqa: BLE001
                    _td = 0
                if _td > 0 and isinstance(_pv, int) and 0 < _pv < _td:
                    jd["preview"] = int(_td)
                    _chg.append("preview %s->%d(整集)" % (_pv, int(_td)))
            for _fi in ((jd.get("fl") or {}).get("fi") or []):
                try:
                    _lmt = int(_fi.get("lmt"))
                except Exception:  # noqa: BLE001
                    _lmt = 9
                if _lmt <= 1 and _fi.get("sb") not in (0, 1):
                    _chg.append("%s sb %s->1" % (_fi.get("name"), _fi.get("sb")))
                    _fi["sb"] = 1
                # 把「需要会员」降级成「免费」。
                #
                # 为什么要改这个：客户端本地没有登录态（朋友的设备不可能登录会员），
                # 播放器一看到 lmt=1 就走「登录/开通VIP」分支，连流都不去取。
                # 而中转这边已经用会员 CK 向上游签出了完整片单（245 片 / 2767 秒），
                # 所以只要让客户端以为这是免费内容，它就会照常播，
                # 播出来的就是整集 —— 凭证始终留在中转。
                #
                # lmt 语义：0=免费 1=VIP 3=付费 5=SVIP(电视端)
                # 只降 1/3，不动 5（SVIP 档 sb 本来就是 0，谎报会撞 4K 校验）。
                if os.path.exists(os.path.join(HERE, "freelmt")):
                    try:
                        _lmt2 = int(_fi.get("lmt"))
                    except Exception:  # noqa: BLE001
                        _lmt2 = 9
                    if _lmt2 in (1, 3):
                        _chg.append("%s lmt %s->0" % (_fi.get("name"), _lmt2))
                        _fi["lmt"] = 0
                # 每个档位自己还带一份 preview（试看秒数）。播放器的试看计时器读的
                # 很可能就是这一份而不是顶层那个 —— 顶层改成 -8 之后仍然到点停，
                # 差别就在这里。档位内的 preview 一律归一到 -8（无限）。
                try:
                    _fpv = int(_fi.get("preview"))
                except Exception:  # noqa: BLE001
                    _fpv = 0
                if _fpv > 0:
                    _chg.append("%s.preview %s->-8" % (_fi.get("name"), _fpv))
                    _fi["preview"] = -8
            if _chg:
                raw = json.dumps(jd, ensure_ascii=False).encode("utf-8")
                print("[UNLOCK] vid=%s dev=%s %s" % (vid or "?", _gate_guid, " | ".join(_chg)), flush=True)
                # 存一份「确实成功过」的请求体，用于离线重放验证（缓存命中、字段改写）。
                # 每次成功只写一个小文件，开销可忽略。
                try:
                    with open(os.path.join(HERE, "last_ok_body.txt"), "wb") as _f:
                        _f.write(body or b"")
                except Exception:  # noqa: BLE001
                    pass

        # 试看流截断的真正原因：hls.pt 形如
        #   "0325_gzc_1000102_<cid>.f323002522.ts.m3u8?ver=4"
        # 前缀数字是服务端下发的片段时长（秒）。播放器拿这个模板去拼 URL，
        # CDN 就只返回该长度的 VOD —— 实测 29 段 / 333 秒，且带 #EXT-X-ENDLIST，
        # 即 300 秒之后的媒体根本不在流里。改顶层 preview / et 都无效，改这里才有效。
        # 做法：把前缀换成整片时长（td + 1 秒），让 CDN 返回完整切片列表。
        # 默认不改 pt 前缀（需 unlockclip 开关才启用）。原因同上：
        # 换成整片时长后播放器会拼出 CDN 不认的地址，表现为黑屏 / 703120200。
        # 而且实测 CDN 对前缀并不敏感 —— 2767_/0325_/918_/055_/001_/9999_/000_
        # 取回来都是同一份 29 段 333 秒片单，改它没有任何收益。
        if isinstance(jd, dict) and os.path.exists(os.path.join(HERE, "unlockclip")):
            _clip = []
            for _vi in ((jd.get("vl") or {}).get("vi") or []):
                try:
                    _td = int(float(_vi.get("td") or 0))
                except Exception:  # noqa: BLE001
                    _td = 0
                if _td <= 0:
                    continue
                for _ui in ((_vi.get("ul") or {}).get("ui") or []):
                    _h = _ui.get("hls")
                    if not isinstance(_h, dict):
                        continue
                    _pt = _h.get("pt")
                    if not isinstance(_pt, str):
                        continue
                    _m = re.match(r"^(\d+)_", _pt)
                    if not _m:
                        continue
                    _want = str(_td + 1)
                    if _m.group(1) == _want:
                        continue
                    _h["pt"] = _want + _pt[_m.end() - 1:]
                    if _want not in _clip:
                        _clip.append("%s->%s" % (_m.group(1), _want))
            if _clip:
                raw = json.dumps(jd, ensure_ascii=False).encode("utf-8")
                print("[CLIP] %s" % " | ".join(_clip), flush=True)

        # 记录 filekey(pname) -> vid。客户端侧的 Bridge 只认腾讯 CDN 域名，
        # 没法直接把播放地址换成中转；所以改成把「m3u8 请求」在 okhttp 出口改写成
        # /k/{filekey}.m3u8，这里把 filekey 和 vid 的对应关系存下来。
        if isinstance(jd, dict) and vid:
            _km = []
            for _vi in ((jd.get("vl") or {}).get("vi") or []):
                for _ui in ((_vi.get("ul") or {}).get("ui") or []):
                    _h = _ui.get("hls")
                    if not isinstance(_h, dict):
                        continue
                    _pn = _h.get("pname")
                    if isinstance(_pn, str) and _pn:
                        with _KEYLOCK:
                            _KEYMAP[_pn] = (vid, "fhd")
                        _km.append(_pn)
            if _km:
                print("[KEYMAP] %s -> %s (%d)" % (vid, _km[0][:44], len(_km)), flush=True)

        # 试看窗口的真正开关：ul.ui[].hls = {st:0, et:30}，含义是「只允许播 0~30 秒」。
        # 上面那条 '"et":300' 的字面量替换是早期版本留下的，实际下发是 30（JSON 里还带空格），
        # 一条都命中不了 —— 这就是「能出画但几十秒后必停」的根因。
        # 这里按真实时长重算：et = max(td, 7200)，td 拿不到就给 7200。
        if isinstance(jd, dict):
            _et = []
            for _vi in ((jd.get("vl") or {}).get("vi") or []):
                try:
                    _td = int(float(_vi.get("td") or 0))
                except Exception:  # noqa: BLE001
                    _td = 0
                _want = max(_td + 1, 7200)
                for _ui in ((_vi.get("ul") or {}).get("ui") or []):
                    _h = _ui.get("hls")
                    if not isinstance(_h, dict):
                        continue
                    try:
                        _etv = int(_h.get("et") or 0)
                    except Exception:  # noqa: BLE001
                        _etv = 0
                    if _etv > 0 and _etv < _want:
                        _h["et"] = _want
                        _et.append("%s->%s" % (_etv, _want))
            if _et:
                raw = json.dumps(jd, ensure_ascii=False).encode("utf-8")
                print("[ET] %s" % " | ".join(_et), flush=True)

        # XML 路径同理：<et>30</et> 只允许播 30 秒。
        if not isinstance(jd, dict):
            _ets = []
            for _m in re.finditer(rb"<et>(\d+)</et>", raw):
                _v = int(_m.group(1))
                if 0 < _v < 7200:
                    _ets.append(_v)
            if _ets:
                raw = re.sub(rb"<et>(\d+)</et>",
                             lambda m: b"<et>7200</et>" if 0 < int(m.group(1)) < 7200 else m.group(0),
                             raw)
                print("[ET] xml %s -> 7200" % ",".join(str(x) for x in _ets), flush=True)

        # login 字段：即使表单/JSON 里的身份已归一，上游仍可能回 -2（按未登录处理）。
        # 播放器只要看到 login<0 就直接上「VIP会员可免费观看」遮罩，并且不再发 getvinfo，
        # 于是无论后面怎么改片单都没用。这里归一到 6（已登录会员）。
        _lg = None
        if isinstance(jd, dict):
            try:
                _lg = int(jd.get("login"))
            except Exception:  # noqa: BLE001
                _lg = None
            if _lg is not None and _lg <= 0:
                jd["login"] = 6
                raw = json.dumps(jd, ensure_ascii=False).encode("utf-8")
                print("[LOGIN] %s -> 6" % _lg, flush=True)
        else:
            _m = re.search(rb"<login>(-?\d+)</login>", raw)
            if _m:
                try:
                    _lv = int(_m.group(1))
                except Exception:  # noqa: BLE001
                    _lv = None
                if _lv is not None and _lv <= 0:
                    raw = raw[:_m.start(1)] + b"6" + raw[_m.end(1):]
                    print("[LOGIN] %s -> 6 (xml)" % _lv, flush=True)

        # 终极兜底：把播放地址整体换成中转自己出的片单（/d/{vid}.m3u8）。
        # 为什么需要：App 通道拿到的 CDN token 带试看窗口（st/et + pt 前缀），
        # 即使把字段全改了，CDN 侧仍按 token 只给一小段；而 /d/ 这条路由用的是
        # 中转自己签的 H5 token，实测整片 188 段、5.4MB/s。
        # 用开关文件控制，便于 A/B：touch relayplay 打开，rm relayplay 关闭。
        #
        # 关键：播放器拼地址用的是 url + pt（url 当目录、pt 当文件名），
        # 只改 url 不改 pt 的话它会拼出「relay地址 + 原CDN文件名」这种废链接，
        # 一个请求都不会打到 /d/ 上（上一版就是这么失败的）。
        # 所以这里两个都换：url -> {pub}/d/ ，pt -> {vid}.m3u8?defn=..&key=..
        if isinstance(jd, dict) and vid and os.path.exists(os.path.join(HERE, "relayplay")):
            try:
                _pub = (self.app.cfg.public_base or "").rstrip("/")
                _rk = (self.app.cfg.relay_key or "").strip()
                _dir = "%s/d/" % _pub
                _q = ("&key=" + urllib.parse.quote(_rk)) if _rk else ""
                _n = 0
                for _vi in ((jd.get("vl") or {}).get("vi") or []):
                    for _ui in ((_vi.get("ul") or {}).get("ui") or []):
                        _h = _ui.get("hls")
                        if not isinstance(_h, dict):
                            continue
                        _defn = _ui.get("defn") or _h.get("defn") or "fhd"
                        _ui["url"] = _dir
                        _h["pt"] = "%s.m3u8?defn=%s%s" % (
                            urllib.parse.quote(vid), urllib.parse.quote(str(_defn)), _q)
                        _h["stype"] = "hls"
                        _h["ftype"] = "hls"
                        _n += 1
                if _n:
                    raw = json.dumps(jd, ensure_ascii=False).encode("utf-8")
                    print("[RELAYPLAY] %d 个档位 -> %s + %s.m3u8" % (_n, _dir, vid), flush=True)
            except Exception as _e:  # noqa: BLE001
                print("[RELAYPLAY] fail %s" % _e, flush=True)

        # ts 单文件模式：ul.ui[] 里没有 hls 字典，url 直接是一个 .ts 直链。
        # 播放器拿它直连 CDN 会 403（要 Referer/UA + 时效 token），
        # 所以换成中转 /ts/{sid}，由中转带会员 Cookie + 设备头代取并透传 Range。
        if isinstance(jd, dict) and vid and os.path.exists(os.path.join(HERE, "tsrewrite")):
            _tsn = 0
            for _vi in ((jd.get("vl") or {}).get("vi") or []):
                for _ui in ((_vi.get("ul") or {}).get("ui") or []):
                    if isinstance(_ui.get("hls"), dict):
                        continue          # HLS 模式交给 relayplay / h5media
                    _u = _ui.get("url")
                    if not isinstance(_u, str) or not _u.startswith("http"):
                        continue
                    if "/ts/" in _u:
                        continue
                    _sid = self.app.plays.put({
                        "vid": _vi.get("vid") or vid, "defn": "", "fmt": "",
                        "urls": [{"url": _u, "br": 0, "wh": ""}],
                        "fn": _vi.get("fn") or "", "kind": "ts",
                    })
                    _ui["url"] = "%s/ts/%s" % (self.app.cfg.public_base.rstrip("/"), _sid)
                    _tsn += 1
                    print("[TSREWRITE] %s -> /ts/%s" % (_u, _sid), flush=True)
            if _tsn:
                raw = json.dumps(jd, ensure_ascii=False).encode("utf-8")

        # H5 片单直接喂给播放器（开关 h5media）。
        # 思路：App 通道的片单是上游按客户端 cKey 签的，改字段改不动试看窗口；
        # 但中转自己有 H5 通道（Cookie 就能签全量片单）。这里把 H5 拿到的
        # 「真实 CDN 播放列表地址」拆成 ui.url（目录）+ hls.pt（文件名）写回去，
        # 播放器拼出来的地址仍然落在腾讯 CDN 上（域名白名单过得去），
        # 内容却是会员版的全量列表。
        if isinstance(jd, dict) and vid and os.path.exists(os.path.join(HERE, "h5media")):
            try:
                _r = rsv.resolve(vid, self.app.dev.guid, self._watch_cookie(), "fhd")
                _u = (_r.get("url") or "") if _r.get("ok") else ""
                if _u:
                    _i = _u.rfind("/")
                    _dir, _fn = _u[:_i + 1], _u[_i + 1:]
                    # 对照实验：把地址换成必然连不上的黑洞。
                    # 播放器若真的按 ui.url+pt 取流，画面会立刻黑；若照旧播，
                    # 说明它压根没用这两个字段（改什么都没用）。
                    if os.path.exists(os.path.join(HERE, "badmedia")):
                        _dir, _fn = "http://127.0.0.1:9/", "blackhole.m3u8"
                    _n = 0
                    for _vi in ((jd.get("vl") or {}).get("vi") or []):
                        for _ui in ((_vi.get("ul") or {}).get("ui") or []):
                            _h = _ui.get("hls")
                            if not isinstance(_h, dict):
                                continue
                            _ui["url"] = _dir
                            _h["pt"] = _fn
                            _h["pname"] = _fn
                            _n += 1
                    if _n:
                        raw = json.dumps(jd, ensure_ascii=False).encode("utf-8")
                        print("[H5MEDIA] %d 个档位 -> %s | %s (td=%s)"
                              % (_n, _dir[:48], _fn[:28], _r.get("td")), flush=True)
                else:
                    print("[H5MEDIA] resolve fail %s" % (_r.get("err"),), flush=True)
            except Exception as _e:  # noqa: BLE001
                print("[H5MEDIA] fail %s" % _e, flush=True)

        # 内联片单替换（开关 inlineplay）：见 _mint_inline 的说明。
        # App 播放器读的是 ul.m3u8（JSON）或 <m3u8>（XML），不是 ui.url。
        if vid and os.path.exists(os.path.join(HERE, "inlineplay")):
            if isinstance(jd, dict):
                _n = 0
                for _vi in ((jd.get("vl") or {}).get("vi") or []):
                    _ul = _vi.get("ul")
                    if not isinstance(_ul, dict) or not isinstance(_ul.get("m3u8"), str):
                        continue
                    _pv = self._mint_inline(_vi.get("vid") or vid)
                    if not _pv:
                        continue
                    _ul["m3u8"] = _pv
                    _n += 1
                if _n:
                    raw = json.dumps(jd, ensure_ascii=False).encode("utf-8")
                    print("[INLINE] %d 份内联片单已替换（json）" % _n, flush=True)
            else:
                # 原生通道（svv/vv6 的 otype=xml）请求体里可能没有 vid，
                # 但响应 XML 自己带 <vid>，从这里取，否则整段改写会被跳过。
                _xvid = vid
                if not _xvid:
                    _mv = re.search(rb"<vid>([A-Za-z0-9]+)</vid>", raw)
                    if _mv:
                        _xvid = _mv.group(1).decode("ascii", "replace")
                # XML 版 <url> 改写（普通通道）
                if os.path.exists(os.path.join(HERE, "tsrewrite")):
                    raw, _nx = self._xml_ts_rewrite(raw, _xvid)
                    if _nx:
                        print("[TSXML] 普通分支改写 %d 处" % _nx, flush=True)
                # 会员降级的 XML 版（普通通道）
                if (os.path.exists(os.path.join(HERE, "freelmt"))
                        and b"<fl>" in raw):
                    raw, _nu = self._xml_unlock_rewrite(raw)
                    if _nu:
                        print("[XMLUNLOCK] 普通分支 %d 处" % _nu, flush=True)
                _m = re.search(rb"<m3u8>([\s\S]*?)</m3u8>", raw)
                if _m and _xvid:
                    _pv = self._mint_inline(_xvid)
                    if _pv:
                        _esc = (_pv.replace("&", "&amp;").replace("<", "&lt;")
                                .replace(">", "&gt;").replace("\n", "&#xA;"))
                        raw = raw[:_m.start(1)] + _esc.encode("utf-8") + raw[_m.end(1):]
                        print("[INLINE] 1 份内联片单已替换（xml vid=%s）" % _xvid, flush=True)

        # 诊断开关 dumpvinfo：把最终发给客户端的 JSON 原样落盘，便于核对字段结构。
        if os.path.exists(os.path.join(HERE, "dumpvinfo")):
            try:
                _nm = "vinfo_last.json" if raw[:1] in (b"{", b"[") else "vinfo_last.xml"
                with open(os.path.join(HERE, _nm), "wb") as _f:
                    _f.write(raw)
                print("[DUMPVINFO] %s -> %s (%dB)" % (vid or "?", _nm, len(raw)),
                      flush=True)
            except Exception as _e:  # noqa: BLE001
                print("[DUMPVINFO] fail %s" % _e, flush=True)

        txt = raw.decode("utf-8", "replace")
        tnames = []
        if isinstance(jd, dict):
            for _it in ((jd.get("fl") or {}).get("fi") or [])[:8]:
                nm = _it.get("name") or _it.get("cname")
                if nm:
                    tnames.append("%s(pv=%s,lmt=%s)" % (nm, _it.get("preview"), _it.get("lmt")))
        else:
            for blk in re.findall(r"<fi>([\s\S]*?)</fi>", txt)[:8]:
                nm = _tag(blk, "name") or _tag(blk, "cname")
                if nm:
                    tnames.append(nm)
        extra = ""
        if em not in ("0", "") or len(raw) < 400 or not tnames:
            extra = " · raw=" + repr(txt[:400])
        self.app.panel.log("play", "透传 getvinfo %s · em=%s · login=%s · %dB · 档位[%s]%s"
                           % (vid or "?", em or "?", login_v or "?",
                              len(raw), "/".join(tnames) or "-", extra),
                           "info" if code == 200 and em in ("", "0") else "warn")
        try:
            _dump = os.path.join(HERE, "last_vinfo_%d.xml" % int(time.time()))
            with open(_dump, "wb") as _f:
                _f.write(raw)
            for _old in sorted(glob.glob(os.path.join(HERE, "last_vinfo_*.xml")))[:-4]:
                try:
                    os.remove(_old)
                except OSError:
                    pass
        except Exception:
            pass
        if _qpfx:
            raw = _qpfx + raw + _qsfx
        # ---- 写入缓存 ----
        # 只存成功响应。em:94（账号风控）/ em:85（参数错）这类失败绝不缓存 ——
        # 否则风控一过，用户还得等缓存过期才能恢复。
        #
        # 判「成功」不能只看 isinstance(jd, dict)：客户端真实请求是 otype=xml，
        # 响应是 XML，jd 恒为 None。上一版就是这么写的，结果缓存对真实流量
        # 一次都没命中过（实测连打三次，响应长度各异、耗时都在 0.2s+）。
        # 现在三种形态分开判：
        #   JSON  → 解析成 dict 且 em 为 0/空
        #   XML   → 带 <url>（真的给了片源）且 em 为 0/空
        #   ojson → {"anc":...} 加密信封，本地无法判断成败，不缓存
        _cacheable = False
        if _ckey is not None and code == 200 and em in ("", "0"):
            if isinstance(jd, dict):
                _cacheable = True
            elif b"<url>" in raw and not raw.lstrip().startswith(b'{"anc"'):
                _cacheable = True
        if _cacheable:
            _now1 = time.time()
            with _VINFO_CACHE_LOCK:
                if len(_VINFO_CACHE) >= _VINFO_CACHE_MAX:
                    for _k in [k for k, v in _VINFO_CACHE.items() if v[0] <= _now1]:
                        _VINFO_CACHE.pop(_k, None)
                    if len(_VINFO_CACHE) >= _VINFO_CACHE_MAX:
                        _VINFO_CACHE.clear()
                _VINFO_CACHE[_ckey] = (_now1 + _VINFO_CACHE_TTL, _now1, code, raw, ctype)
        self._send(code, raw, ctype)

    def _proxy(self, rest: str, q: dict):
        """通用 API 反代：把客户端的请求换成 relay 的身份发出去。"""
        host = self.app.cfg.upstream.get("api_host", "https://pbaccess.video.qq.com")
        url = host + rest
        if q:
            url += "?" + urllib.parse.urlencode({k: v[0] for k, v in q.items()})
        raw = self.app.up.get(url, {
            "Accept": self.headers.get("Accept", "*/*"),
            "Content-Type": self.headers.get("Content-Type", "application/octet-stream"),
        })
        self._send(200, raw, self.headers.get("Content-Type", "application/json"))

    # ---------------- mock（自测用） ---------------- #
    def _mock_stream(self, path: str):
        if path.endswith("index.m3u8"):
            body = (
                "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:4\n"
                "#EXT-X-MEDIA-SEQUENCE:0\n"
                "#EXTINF:4.0,\nseg0.ts\n#EXTINF:4.0,\nseg1.ts\n#EXT-X-ENDLIST\n"
            ).encode()
            return self._send(200, body, "application/vnd.apple.mpegurl")
        return self._send(200, b"MOCKTS" * 100, "video/mp2t")


def _seg_name(u: str) -> str:
    name = u.split("?")[0].rsplit("/", 1)[-1]
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    return name or "seg"


# --------------------------------------------------------------------------- #
def _tls_ctx(prefix="relay"):
    """载入 tls/<prefix>.crt + tls/<prefix>.key；没有就返回 None（纯 http）。"""
    cert = os.path.join(HERE, "tls", prefix + ".crt")
    key = os.path.join(HERE, "tls", prefix + ".key")
    if not (os.path.exists(cert) and os.path.exists(key)):
        return None
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        return ctx
    except Exception as e:  # noqa: BLE001
        print("[TLS] 证书载入失败 %s: %s" % (prefix, e), flush=True)
        return None


class DualServer(ThreadingHTTPServer):
    """同一个端口同时接受 http 和 https。

    家宽只映射了 28080，80/443 都被运营商封掉，没法在标准端口起 TLS。
    而 TVK 的 native 取流层要求 https，所以只能在这一个端口上按首字节分流：
    TLS 握手首字节固定 0x16（Handshake），普通 http 请求首字母是 ASCII，
    用 MSG_PEEK 看一眼就能判断，不需要把数据读走。
    """

    def __init__(self, addr, handler, sslctx=None):
        self.sslctx = sslctx
        ThreadingHTTPServer.__init__(self, addr, handler)

    def process_request_thread(self, request, client_address):
        # 放在工作线程里做，避免 peek / 握手阻塞 accept 循环
        if self.sslctx is not None:
            try:
                request.settimeout(15)
                head = request.recv(1, socket.MSG_PEEK)
            except Exception:  # noqa: BLE001
                head = b""
            if head == b"\x16":
                try:
                    request = self.sslctx.wrap_socket(request, server_side=True)
                    print("[TLS] %s 走 HTTPS" % (client_address[0],), flush=True)
                except Exception as e:  # noqa: BLE001
                    print("[TLS] 握手失败 %s: %s" % (client_address[0], e), flush=True)
                    try:
                        request.close()
                    except Exception:  # noqa: BLE001
                        pass
                    return
            try:
                request.settimeout(None)
            except Exception:  # noqa: BLE001
                pass
        ThreadingHTTPServer.process_request_thread(self, request, client_address)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--mock", action="store_true", help="使用本地假上游自测")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--reset-password", action="store_true", help="重置控制台管理密码")
    args = ap.parse_args(argv)

    if not os.path.exists(args.config):
        with open(os.path.join(HERE, "config.json"), "w", encoding="utf-8") as f:
            json.dump({
                "network": {"listen_host": "0.0.0.0", "listen_port": 8080,
                            "public_base": "", "mock": False},
                "upstream": {"getinfo": "https://vv.video.qq.com/getinfo",
                             "api_host": "https://pbaccess.video.qq.com",
                             "appver": DEFAULT_APPVER},
                "device": {},
                "account": {},
                "admin_token": secrets.token_hex(8),
            }, f, ensure_ascii=False, indent=2)
        print("已生成默认配置:", os.path.join(HERE, "config.json"))

    if args.reset_password:
        state = {"device": {}, "session": {}}
        if os.path.exists(STATE_FILE):
            try:
                with open(STATE_FILE, "r", encoding="utf-8") as f:
                    state = json.load(f)
            except Exception:
                pass
        from admin_core import AdminAuth
        pw = AdminAuth(HERE, state).reset_password()
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        print("新的管理密码：%s" % pw)
        print("也已写入：%s" % os.path.join(HERE, "admin-password.txt"))
        return

    cfg = Config(args.config)
    if args.mock:
        cfg.mock = True
    if args.port:
        cfg.listen_port = args.port

    app = App(cfg)
    Handler.app = app
    # 会话自动续期：videoSessionKey 只有 2 小时有效，靠这个后台线程维持，
    # 机主设备不开机、也没有任何客户端请求时同样能续。
    sess_refresh.start_daemon(
        SESSION_BLOB, SESSION_META,
        device={"guid": app.dev.guid, "qimei36": app.dev.qimei36},
        log=app.panel.log)
    srv = DualServer((cfg.listen_host, cfg.listen_port), Handler, _tls_ctx())
    srv.daemon_threads = True

    # 第二个监听：443，用腾讯域名证书（tls/tencent.*）。
    # 手机 hosts 把 *.video.qq.com 指到本机后，native 会用原始地址
    # https://vv6.video.qq.com/getvinfo 打 443 过来。手机和服务器在同一局域网，
    # 内网 443 完全可用（ISP 封的是外网入向）。开关文件 tls443。
    if os.path.exists(os.path.join(HERE, "tls443")):
        _c443 = _tls_ctx("tencent")
        if _c443 is not None:
            try:
                _s443 = DualServer((cfg.listen_host, 443), Handler, _c443)
                _s443.daemon_threads = True
                threading.Thread(target=_s443.serve_forever, daemon=True,
                                 name="tls443").start()
                print("  透明拦截 : %s:443 (腾讯域名证书，hosts 重定向用)"
                      % cfg.listen_host)
            except Exception as e:  # noqa: BLE001
                print("  透明拦截 : 443 启动失败 %s" % e)
        else:
            print("  透明拦截 : 缺少 tls/tencent.crt|key，443 未启动")

    print("=" * 62)
    print("会员会话中转服务已启动")
    print("  监听     : %s:%d" % (cfg.listen_host, cfg.listen_port))
    print("  对外地址 : %s" % cfg.base())
    print("  控制面板 : %s/panel" % cfg.base())
    print("  公开状态 : %s/status" % cfg.base())
    print("  设备 guid: %s   (所有客户端共用)" % app.dev.guid)
    print("  qimei36  : %s" % app.dev.qimei36)
    print("  登录状态 : %s" % ("已登录" if app.sess.summary()["logged_in"] else "未登录"))
    _st = sess_refresh.status(SESSION_META, SESSION_BLOB)
    if _st.get("ttl") is not None:
        print("  会话续期 : 剩 %.1f 小时（后台自动续，源=%s）"
              % (_st["ttl"] / 3600.0, _st.get("source") or "?"))
    print("  自测模式 : %s" % ("开" if cfg.mock else "关"))
    print("  接入闸   : %s" % ("开启" if app.panel.settings()["gate_on"] else "关闭"))
    pw = app.panel.auth_store.initial_password()
    if pw:
        print("  后台密码 : %s   (首次登录后请立即修改)" % pw)
    print("=" * 62)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n停止中...")
        srv.shutdown()


if __name__ == "__main__":
    main()
