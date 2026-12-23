#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""服务端取流：自己造 cKey → 走 H5 通道拿完整 vinfo → 解析出 m3u8。

为什么用 H5 通道（platform=10201 + appver=1.80.0）
-------------------------------------------------
- App 通道（vv6.video.qq.com/getvinfo，platform=10303）的 cKey 是 native 另一把 key，
  实测 AES/CTR/CFB/OFB 全解不开，服务端造不出来。
- H5 通道的 cKey 算法已逆出（`relay/ckey.py`，AES-128-CBC + `--01` 前缀），实测上游接受，
  且拿到的档位比 App 通道更好（fhd lmt=1 sb=1 preview=-8，完整正片）。

实测要点
--------
- 免费片不需要 cookie；VIP 片必须带会员 cookie，否则 em=94/em=0 但 sb=0。
- em=94 = 「多地登录状态异常」，请求过密或多端并发会触发，要限速 + 退避。
- m3u8 里分片是相对路径 + token，必须用 urljoin 按 m3u8 基址解析，手拼会 403。
"""
from __future__ import annotations

import json
import os
import random
import re
import time
import urllib.parse
import urllib.request

import ckey as ck_mod

PROXY_URL = "https://vd6.l.qq.com/proxyhttp"
PLATFORM = "10201"
APPVER = "1.80.0"
# 档位优先级：能播（sb>=1）且不额外收费（lmt<=1）里取最高的
DEFN_ORDER = ["suhd", "uhd", "fhd", "shd", "hd", "sd", "mp4", "msd"]


def _g(tag: str, s: str) -> str:
    m = re.search(r"<%s>([^<]*)</%s>" % (tag, tag), s)
    return m.group(1) if m else ""


def build_params(vid: str, guid: str, defn: str = "") -> dict:
    ck, _ = ck_mod.gen_ckey(vid, guid, appver=APPVER, platform=PLATFORM)
    return {
        "vid": vid, "cKey": ck, "guid": guid, "platform": PLATFORM,
        "sdtfrom": "v1010", "appVer": APPVER, "encryptVer": "8.5",
        "dtype": "3", "defn": defn, "clip": "4", "charge": "0",
        "defnpayver": "3", "host": "v.qq.com", "refer": "https://v.qq.com/",
        "sphttps": "1", "sphls": "6", "otype": "xml",
        "tm": str(int(time.time())), "flowid": "%032x" % random.getrandbits(128),
    }


def fetch_vinfo(vid: str, guid: str, cookie: str = "", defn: str = "",
                timeout: int = 20) -> dict:
    """拿原始 vinfo。返回 {ok, raw_xml, err}。"""
    q = build_params(vid, guid, defn)
    body = json.dumps({"buid": "onlyvinfo",
                       "vinfoparam": urllib.parse.urlencode(q)}).encode()
    hdr = {
        "Content-Type": "application/json",
        "Referer": "https://v.qq.com/",
        "Origin": "https://v.qq.com",
        "User-Agent": ("Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36"),
    }
    if cookie:
        hdr["Cookie"] = cookie
    req = urllib.request.Request(PROXY_URL, data=body, headers=hdr, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            txt = r.read().decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "err": "upstream: %s" % e}
    try:
        j = json.loads(txt)
    except Exception:  # noqa: BLE001
        return {"ok": False, "err": "not json: %s" % txt[:120]}
    xml = j.get("vinfo") or ""
    if not xml:
        return {"ok": False, "err": "no vinfo (errCode=%s)" % j.get("errCode")}
    return {"ok": True, "raw_xml": xml}


def parse(xml: str) -> dict:
    out = {
        "em": _g("em", xml), "exem": _g("exem", xml), "login": _g("login", xml),
        "preview": _g("preview", xml), "td": _g("td", xml),
        "title": _g("ti", xml) or _g("title", xml), "defs": [],
        # 真正的播放地址在 <ul><ui><url>，<fi> 只是档位元数据（没有 url）
        "urls": re.findall(r"<ui>\s*<url>([^<]+)</url>", xml),
    }
    for blk in re.findall(r"<fi>([\s\S]*?)</fi>", xml):
        url = _g("url", blk)
        out["defs"].append({
            "name": _g("name", blk), "defn": _g("name", blk),
            "lmt": _g("lmt", blk), "sb": _g("sb", blk),
            "preview": _g("preview", blk), "url": url,
            "cname": _g("cname", blk), "wh": _g("wh", blk),
            "fs": _g("fs", blk),
        })
    return out


def pick(info: dict, want: str = "") -> dict | None:
    """选一个「可播」档位：sb>=1 且 lmt<=1。want 命中则优先。"""
    defs = list(info.get("defs") or [])
    if want:
        for d in defs:
            if d["name"] == want:
                return d
    playable = [d for d in defs
                if d.get("sb") not in ("0", "") and d.get("lmt") in ("0", "1", "")]
    pool = playable or defs
    for name in DEFN_ORDER:
        for d in pool:
            if d["name"] == name:
                return d
    return pool[0] if pool else None


def resolve(vid: str, guid: str, cookie: str = "", defn: str = "fhd") -> dict:
    """对外主入口：vid → {ok, url, defn, td, login, em, defs, urls}。

    上游把播放地址放在 <ul><ui>，质量由请求参数 defn 决定（url 里的 f321003/f321004 就是档位 id）。
    所以先按 defn 取；拿不到再退一次空 defn（默认档）。
    """
    r = fetch_vinfo(vid, guid, cookie, defn)
    if not r.get("ok"):
        return {"ok": False, "err": r.get("err")}
    info = parse(r["raw_xml"])
    if info["em"] not in ("0", ""):
        return {"ok": False, "err": "em=%s exem=%s" % (info["em"], info["exem"]),
                "em": info["em"], "exem": info["exem"]}
    if not info["urls"] and defn:
        r = fetch_vinfo(vid, guid, cookie, "")
        if r.get("ok"):
            info = parse(r["raw_xml"])
    if not info["urls"]:
        return {"ok": False, "err": "no play url", "defs": info["defs"],
                "login": info["login"], "em": info["em"]}
    d = pick(info, defn) or {"name": defn or "auto"}
    return {
        "ok": True, "vid": vid, "url": info["urls"][0], "urls": info["urls"],
        "defn": d["name"],
        "td": info["td"], "login": info["login"], "preview": info["preview"],
        "title": info["title"],
        "defs": [{"name": x["name"], "lmt": x["lmt"], "sb": x["sb"]} for x in info["defs"]],
    }


def cookie_from_blob(blob: dict) -> str:
    """把 App 形态的账号 JSON 拼成 H5 通道要的 vqq_* cookie。"""
    if not blob:
        return ""
    parts = [
        ("vqq_vuserid", blob.get("videoUserId")),
        ("vqq_vusession", blob.get("videoSessionKey")),
        ("vqq_access_token", blob.get("accessToken")),
        ("vqq_openid", blob.get("openId")),
        ("vqq_appid", blob.get("appid") or "101795054"),
        ("vqq_refresh_token", blob.get("refreshToken")),
    ]
    return "; ".join("%s=%s" % (k, v) for k, v in parts if v)
