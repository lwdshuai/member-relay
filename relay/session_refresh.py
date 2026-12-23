#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""服务端会话续期：用 videoRefreshKey 走 anywhere_door Account/Refresh。

为什么需要这个
--------------
腾讯的 videoSessionKey 只有 2 小时有效期（响应里 vusession_expire_timestamp 明示）。
原先只能靠机主设备打开 App 时 Bridge 上报（POST /__report）来续，
机主两小时不开机，朋友那边就注入到过期会话 → 弹「登录态异常」。
refreshToken 字段实测是 "MBS"（半残值），QQ 侧刷新走不通。

实测结论（2026-12-07）
----------------------
POST https://pbaccess.video.qq.com/trpc.anywhere_door.account.Account/Refresh
body 是**明文 JSON**，只要 vuid / vusession / vurefresh 三个字段：
    {"vuid":1234567890,"vusession":"B...","vurefresh":"BKZ..."}
- 不需要 sign_info（uskey 由 libqimei 原生算，实测传空或不传都过）
- 不绑定设备：换 guid/qimei 一样能刷
- vurefresh 是长期票据，刷新后原样返回，可反复使用
- 返回新 vusession + vusession_expire_timestamp（now+7200）
用它走 getvinfo：login=6 / fhd sb=1 / preview=-8，与机主设备等价。

因此续期可以完全在服务端完成，不再依赖任何客户端。
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request

ENDPOINT = "https://pbaccess.video.qq.com/trpc.anywhere_door.account.Account/Refresh"
APPVER = "9.04.95.32581"
APPVER_CODE = "32581"
VIDEO_APPID = "1000005"

# 距离过期不足这个秒数就提前续
DEFAULT_MIN_TTL = 1800
# 后台巡检间隔
DEFAULT_INTERVAL = 600
# 续期失败后多久内不再重试（防止客户端频繁拉 /__session 时反复打上游）
FAIL_BACKOFF = 60

_lock = threading.RLock()
_last = {"ts": 0, "ok": None, "action": "", "msg": "", "expire": 0}


def _headers() -> dict:
    return {
        "Content-Type": "application/json",
        "User-Agent": ("TMMLoginService/1.0 (Kotlin Multiplatform) video_appid/%s "
                       "ua_vversion_name/%s Version/1.0.0" % (VIDEO_APPID, APPVER)),
        "Origin": "v.qq.com",
        "Referer": "https://servicewechat.com/wxa75efa648b60994b/1048/page-frame.html",
        "trpc-callee": "trpc.anywhere_door.account.Account",
        "trpc-func": "/trpc.anywhere_door.account.Account/Refresh",
        "vversion_name": APPVER,
        "vversion_code": APPVER_CODE,
        "vversion_platform": "3",
        "video_appid": VIDEO_APPID,
    }


def call_refresh(acc: dict, device: dict, timeout: int = 20) -> dict:
    """调上游换新会话，返回原始响应 dict。失败抛异常。

    device 是**必需**的：实测不带 vdevice_guid / vdevice_qimei36 时，
    上游返回 200 但 body 为空（JSONDecodeError），所以这里先卡住。
    """
    if not device or not device.get("guid") or not device.get("qimei36"):
        raise ValueError("续期需要 vdevice_guid/vdevice_qimei36（缺失时上游返回空响应）")
    uid = acc.get("videoUserId") or acc.get("vuid")
    ses = acc.get("videoSessionKey") or acc.get("vusession")
    ref = acc.get("videoRefreshKey") or acc.get("vurefresh")
    if not uid or not ses or not ref:
        raise ValueError("账号缺少 vuid/vusession/vurefresh，无法续期")
    body = {"vuid": int(uid), "vusession": ses, "vurefresh": ref}
    raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
    hdr = _headers()
    hdr["vdevice_guid"] = str(device["guid"])
    hdr["vdevice_qimei36"] = str(device["qimei36"])
    req = urllib.request.Request(ENDPOINT, data=raw, headers=hdr, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status = r.status
            txt = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:  # noqa: PERF203
        raise ValueError("上游 HTTP %s: %s" % (e.code, e.read()[:200].decode("utf-8", "replace")))
    if not txt.strip():
        raise ValueError("上游返回空响应 (http=%s)" % status)
    d = json.loads(txt)
    if not d.get("vusession"):
        raise ValueError("上游未返回 vusession: %s" % txt[:200])
    return d


def derive_expire(acc: dict) -> int:
    """推算会话到期时刻（epoch 秒）。取不到返回 0。"""
    try:
        exp = int(acc.get("vusession_expire_timestamp") or 0)
    except Exception:
        exp = 0
    if exp > 0:
        return exp
    try:
        ct = int(acc.get("videoCreateTime") or 0) / 1000.0
        ttl = int(acc.get("videoExpireTime") or 0) / 1000.0
        if ct > 0 and ttl > 0:
            return int(ct + ttl)
    except Exception:
        pass
    return 0


def merge(acc: dict, resp: dict, now: float | None = None) -> dict:
    """把刷新响应并回 VBLoginAccountInfo 形状的账号 JSON。

    只改会话相关字段，其余（accessToken / im_token / accountType …）原样保留；
    不写入任何 App 侧未知的键，避免 Gson 反序列化踩坑（到期时间另存 meta）。
    """
    now = now or time.time()
    new = dict(acc)
    new["videoSessionKey"] = resp["vusession"]
    if resp.get("vurefresh"):
        new["videoRefreshKey"] = resp["vurefresh"]
    new["videoUserId"] = int(resp.get("vuid") or acc.get("videoUserId") or 0)
    new["videoCreateTime"] = int(now * 1000)
    exp = int(resp.get("vusession_expire_timestamp") or 0)
    if exp:
        new["videoExpireTime"] = max(0, int((exp - now) * 1000))
    ti = resp.get("third_info") or {}
    if ti.get("app_id"):
        new["appid"] = str(ti["app_id"])
    if ti.get("open_id"):
        new["openId"] = ti["open_id"]
    ui = resp.get("user_info") or {}
    if ui.get("user_nick"):
        new["nickName"] = ui["user_nick"]
    if ui.get("user_head"):
        new["headImgUrl"] = ui["user_head"]
    new["overdue"] = False
    return new


def _read_json(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.loads(f.read())


def _write_atomic(path: str, obj) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False))
    os.replace(tmp, path)


def load_meta(meta_path: str) -> dict:
    try:
        return _read_json(meta_path)
    except Exception:
        return {}


def ensure_fresh(blob_path: str, meta_path: str, device: dict,
                 min_ttl: int = DEFAULT_MIN_TTL, force: bool = False) -> dict:
    """必要时续期并落盘。返回 {ok, action, expire, msg}。

    action: skip(还够用) / refreshed(已续) / failed
    """
    global _last
    with _lock:
        now = time.time()
        try:
            acc = _read_json(blob_path)
        except Exception as e:  # noqa: BLE001
            _last = {"ts": now, "ok": False, "action": "failed", "msg": "no blob: %s" % e,
                     "expire": 0}
            return _last
        meta = load_meta(meta_path)
        exp = int(meta.get("expire") or 0) or derive_expire(acc)
        if not force and exp and exp - now > min_ttl:
            _last = {"ts": now, "ok": True, "action": "skip", "msg": "",
                     "expire": exp, "ttl": int(exp - now)}
            return _last
        # 失败退避：/__session 每个客户端启动都会走一遍，上游抽风时不能每次请求都去打
        if (not force and _last.get("action") == "failed"
                and now - float(_last.get("ts") or 0) < FAIL_BACKOFF):
            return _last
        try:
            resp = call_refresh(acc, device=device)
            new = merge(acc, resp, now=now)
            new_exp = int(resp.get("vusession_expire_timestamp") or 0) or derive_expire(new)
            _write_atomic(blob_path, new)
            _write_atomic(meta_path, {
                "expire": new_exp,
                "refreshed": int(now),
                "source": "server-refresh",
                "uid": new.get("videoUserId"),
            })
            _last = {"ts": now, "ok": True, "action": "refreshed", "msg": "",
                     "expire": new_exp, "ttl": int(new_exp - now)}
        except Exception as e:  # noqa: BLE001
            _last = {"ts": now, "ok": False, "action": "failed", "msg": str(e),
                     "expire": exp}
        return _last


def note_report(meta_path: str, acc: dict) -> None:
    """机主上报后同步 meta，避免刚上报完又被后台判成过期。"""
    exp = derive_expire(acc)
    if exp:
        try:
            _write_atomic(meta_path, {"expire": exp, "refreshed": int(time.time()),
                                      "source": "agent-report",
                                      "uid": acc.get("videoUserId")})
        except Exception:
            pass


def status(meta_path: str, blob_path: str) -> dict:
    meta = load_meta(meta_path)
    exp = int(meta.get("expire") or 0)
    if not exp:
        try:
            exp = derive_expire(_read_json(blob_path))
        except Exception:
            exp = 0
    now = int(time.time())
    return {"expire": exp, "ttl": (exp - now) if exp else None,
            "refreshed": meta.get("refreshed"), "source": meta.get("source"),
            "last": dict(_last)}


def start_daemon(blob_path: str, meta_path: str, device: dict,
                 interval: int = DEFAULT_INTERVAL, min_ttl: int = DEFAULT_MIN_TTL,
                 log=None) -> threading.Thread:
    """后台巡检线程：默认每 10 分钟看一次，剩余不足 30 分钟就续。

    这样即使没有任何客户端请求、机主也不开机，会话也不会掉。
    """
    def loop():
        # 启动先等一下，避免和 App 初始化抢 IO
        time.sleep(5)
        while True:
            try:
                r = ensure_fresh(blob_path, meta_path, min_ttl=min_ttl, device=device)
                if log and r.get("action") != "skip":
                    log("session", "续期 %s %s" % (r.get("action"),
                                                  r.get("msg") or ("ttl=%ss" % r.get("ttl"))))
                if not r.get("ok"):
                    # 失败后退避重试：5 分钟后再来
                    time.sleep(min(300, interval))
                    continue
            except Exception as e:  # noqa: BLE001
                if log:
                    log("session", "续期线程异常: %s" % e)
            time.sleep(interval)

    t = threading.Thread(target=loop, name="session-refresh", daemon=True)
    t.start()
    return t
