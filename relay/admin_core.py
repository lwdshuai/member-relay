# -*- coding: utf-8 -*-
"""
控制面板后端核心

职责：
  * 管理员鉴权（密码 PBKDF2 存储、会话 token）
  * 设备台账（谁来接入、什么机型、请求/播放次数、放行状态）
  * 指标统计（按时段分桶，供 24h 曲线）
  * 运行日志（环形缓冲 + 持久化，敏感内容脱敏）
  * 接入闸（接入码 / 新设备待授权）
  * 设置项（默认清晰度、并发上限等）

零第三方依赖，只依赖标准库。所有可变状态都写进共享的 state 字典，
由 server.App 统一做原子落盘，避免多处写文件互相覆盖。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time

ONLINE_WINDOW = 300          # 5 分钟内有请求算在线
LOG_LIMIT = 400              # 保留日志条数
HOUR_LIMIT = 72              # 保留多少个小时桶
SESSION_TTL = 12 * 3600      # 后台登录有效期
PBKDF2_ROUNDS = 120_000

ADMIN_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _alnum(n: int) -> str:
    return "".join(secrets.choice(ADMIN_ALPHABET) for _ in range(n))


def _hour_key(ts: float) -> str:
    return time.strftime("%m%d%H", time.localtime(ts))


def _now() -> int:
    return int(time.time())


def mask_cookie(s: str) -> str:
    """cookie 串脱敏：只留字段名和值的前后各 4 位。"""
    out = []
    for part in s.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k, v = k.strip(), v.strip()
        if not v:
            continue
        if len(v) <= 8:
            out.append("%s=%s" % (k, "*" * len(v)))
        else:
            out.append("%s=%s…%s" % (k, v[:4], v[-4:]))
    return ";".join(out)


# --------------------------------------------------------------------------- #
# 鉴权
# --------------------------------------------------------------------------- #
class AdminAuth:
    """密码 + 内存会话。初始密码落 admin-password.txt，改密后只留哈希。"""

    def __init__(self, base_dir: str, state: dict):
        self.base_dir = base_dir
        self.state = state
        self.pw_file = os.path.join(base_dir, "admin-password.txt")
        self._sessions: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._ensure_password()

    # ---- 密码 ---- #
    def _ensure_password(self):
        a = self.state.setdefault("admin", {})
        if a.get("hash") and a.get("salt"):
            return
        pw = _alnum(10)
        self._store(pw)
        try:
            with open(self.pw_file, "w", encoding="utf-8") as f:
                f.write(pw + "\n")
            try:
                os.chmod(self.pw_file, 0o600)
            except Exception:
                pass
        except Exception:
            pass

    @staticmethod
    def _derive(pw: str, salt: str) -> str:
        return hashlib.pbkdf2_hmac(
            "sha256", pw.encode("utf-8"), bytes.fromhex(salt), PBKDF2_ROUNDS
        ).hex()

    def _store(self, pw: str):
        a = self.state.setdefault("admin", {})
        salt = secrets.token_hex(16)
        a["salt"] = salt
        a["hash"] = self._derive(pw, salt)
        a["updated_at"] = _now()

    def initial_password(self) -> str:
        """仅在还没改过密码时返回明文，方便首次登录。"""
        if not os.path.exists(self.pw_file):
            return ""
        try:
            with open(self.pw_file, "r", encoding="utf-8") as f:
                return f.read().strip()
        except Exception:
            return ""

    def verify(self, pw: str) -> bool:
        a = self.state.get("admin") or {}
        if not a.get("hash") or not pw:
            return False
        return hmac.compare_digest(self._derive(pw, a["salt"]), a["hash"])

    def change_password(self, old: str, new: str) -> tuple[bool, str]:
        if not self.verify(old):
            return False, "原密码不正确"
        if len(new) < 6:
            return False, "新密码至少 6 位"
        if new == old:
            return False, "新密码不能和原密码相同"
        self._store(new)
        try:
            if os.path.exists(self.pw_file):
                os.remove(self.pw_file)
        except Exception:
            pass
        with self._lock:
            self._sessions.clear()   # 改密后强制重新登录
        return True, "密码已更新"

    def reset_password(self) -> str:
        """忘记密码时的重置入口：生成新随机密码并写回文件。"""
        pw = _alnum(10)
        self._store(pw)
        try:
            with open(self.pw_file, "w", encoding="utf-8") as f:
                f.write(pw + "\n")
        except Exception:
            pass
        with self._lock:
            self._sessions.clear()
        return pw

    # ---- 会话 ---- #
    def issue(self, ua: str = "") -> str:
        """直接签发会话（供已通过其他方式验身的入口使用，如 token 直达链接）。"""
        token = secrets.token_urlsafe(24)
        with self._lock:
            self._sessions[token] = {"exp": time.time() + SESSION_TTL, "ua": ua[:80]}
            if len(self._sessions) > 64:
                for k, v in list(self._sessions.items()):
                    if v["exp"] < time.time():
                        self._sessions.pop(k, None)
        return token

    def login(self, pw: str, ua: str = "") -> str | None:
        if not self.verify(pw):
            return None
        return self.issue(ua)

    def auth(self, token: str | None) -> bool:
        if not token:
            return False
        with self._lock:
            s = self._sessions.get(token)
            if not s:
                return False
            if s["exp"] < time.time():
                self._sessions.pop(token, None)
                return False
            s["exp"] = time.time() + SESSION_TTL   # 滑动续期
            return True

    def logout(self, token: str | None):
        if not token:
            return
        with self._lock:
            self._sessions.pop(token, None)


# --------------------------------------------------------------------------- #
# 设备台账
# --------------------------------------------------------------------------- #
class Registry:
    """key = guid。记录接入时间、机型、次数、放行状态。"""

    def __init__(self, state: dict):
        self.state = state
        self.devices: dict = state.setdefault("devices", {})

    def touch(self, ident: dict, ip: str, ua: str, client: str) -> tuple[dict, bool]:
        guid = (ident.get("guid") or "").strip()
        if not guid:
            guid = "anon-" + hashlib.sha1((ip + ua).encode()).hexdigest()[:12]
        d = self.devices.get(guid)
        is_new = d is None
        if is_new:
            d = {
                "guid": guid,
                "first_seen": _now(),
                "status": "pending" if self.gate_on() else "ok",
                "requests": 0,
                "plays": 0,
                "note": "",
            }
            self.devices[guid] = d
        d.update({
            "qimei36": ident.get("qimei36") or d.get("qimei36", ""),
            "model": ident.get("model") or d.get("model", ""),
            "brand": ident.get("brand") or d.get("brand", ""),
            "android_id": ident.get("android_id") or d.get("android_id", ""),
            "sdk": ident.get("sdk") or d.get("sdk", 0),
            "client": client or d.get("client", "") or "android",
            "ua": ua[:160] or d.get("ua", ""),
            "ip": ip or d.get("ip", ""),
            "last_seen": _now(),
        })
        d["requests"] = int(d.get("requests", 0)) + 1
        return d, is_new

    def gate_on(self) -> bool:
        return bool((self.state.get("panel") or {}).get("gate_on"))

    def status_of(self, guid: str) -> str:
        d = self.devices.get(guid) or {}
        return d.get("status", "unknown")

    def allow(self, guid: str, auto: bool = False):
        d = self.devices.get(guid)
        if d and d.get("status") != "blocked":
            d["status"] = "ok"
            if not auto:
                d["approved_at"] = _now()

    def action(self, ids: list[str], action: str) -> int:
        n = 0
        if action == "clear_pending":
            for k, d in list(self.devices.items()):
                if d.get("status") == "pending":
                    self.devices.pop(k, None)
                    n += 1
            return n
        if action == "approve_all":
            for d in self.devices.values():
                if d.get("status") == "pending":
                    d["status"] = "ok"
                    d["approved_at"] = _now()
                    n += 1
            return n
        for gid in ids:
            d = self.devices.get(gid)
            if not d:
                continue
            if action == "approve":
                if d.get("status") != "blocked":
                    d["status"] = "ok"
                    d["approved_at"] = _now()
                    n += 1
            elif action == "unblock":
                if d.get("status") == "blocked":
                    d["status"] = "ok"
                    d["approved_at"] = _now()
                    n += 1
            elif action == "deny":
                d["status"] = "pending"
                n += 1
            elif action == "block":
                d["status"] = "blocked"
                n += 1
            elif action == "delete":
                self.devices.pop(gid, None)
                n += 1
        return n

    def list(self, q: str = "", status: str = "") -> list[dict]:
        out = []
        for d in self.devices.values():
            if status and d.get("status") != status:
                continue
            if q:
                blob = "%s %s %s %s" % (
                    d.get("guid", ""), d.get("model", ""),
                    d.get("client", ""), d.get("ip", ""),
                )
                if q.lower() not in blob.lower():
                    continue
            out.append(dict(d))
        out.sort(key=lambda x: x.get("last_seen", 0), reverse=True)
        return out

    def counts(self) -> dict:
        c = {"total": 0, "online": 0, "pending": 0, "blocked": 0, "ok": 0}
        now = _now()
        for d in self.devices.values():
            c["total"] += 1
            st = d.get("status", "ok")
            c[st] = c.get(st, 0) + 1
            if now - int(d.get("last_seen", 0)) < ONLINE_WINDOW:
                c["online"] += 1
        return c


# --------------------------------------------------------------------------- #
# 指标
# --------------------------------------------------------------------------- #
class Stats:
    def __init__(self, state: dict):
        self.state = state
        s = state.setdefault("stats", {})
        s.setdefault("total", 0)
        s.setdefault("ok", 0)
        s.setdefault("fail", 0)
        s.setdefault("play", 0)
        s.setdefault("stream", 0)
        s.setdefault("hours", {})
        s.setdefault("last_ok", 0)
        s["started_at"] = _now()          # 每次进程启动重新计时
        self.s = s

    @property
    def started_at(self) -> int:
        return int(self.s.get("started_at") or _now())

    def bump(self, kind: str, ok: bool = True):
        self.s["total"] = int(self.s.get("total", 0)) + 1
        if ok:
            self.s["ok"] = int(self.s.get("ok", 0)) + 1
            self.s["last_ok"] = _now()
        else:
            self.s["fail"] = int(self.s.get("fail", 0)) + 1
        hk = _hour_key(time.time())
        bucket = self.s["hours"].setdefault(hk, {"req": 0, "play": 0, "fail": 0})
        bucket["req"] = int(bucket.get("req", 0)) + 1
        if not ok:
            bucket["fail"] = int(bucket.get("fail", 0)) + 1
        if kind == "play":
            self.s["play"] = int(self.s.get("play", 0)) + 1
            bucket["play"] = int(bucket.get("play", 0)) + 1
        elif kind == "stream":
            self.s["stream"] = int(self.s.get("stream", 0)) + 1
        self._trim()

    def _trim(self):
        hours = self.s["hours"]
        if len(hours) > HOUR_LIMIT:
            for k in sorted(hours)[:-HOUR_LIMIT]:
                hours.pop(k, None)

    def today(self) -> dict:
        """按本地日期汇总今天的请求。"""
        prefix = time.strftime("%m%d", time.localtime())
        req = play = fail = 0
        for k, v in self.s["hours"].items():
            if k.startswith(prefix):
                req += int(v.get("req", 0))
                play += int(v.get("play", 0))
                fail += int(v.get("fail", 0))
        return {"req": req, "play": play, "fail": fail}

    def series(self, hours: int = 24) -> list[dict]:
        """返回连续 hours 个小时桶，缺失补 0，保证曲线不断点。"""
        out = []
        now = time.time()
        start = int(now // 3600) * 3600 - (hours - 1) * 3600
        for i in range(hours):
            ts = start + i * 3600
            k = _hour_key(ts)
            v = self.s["hours"].get(k) or {}
            out.append({
                "ts": int(ts),
                "label": time.strftime("%H:%M", time.localtime(ts)),
                "req": int(v.get("req", 0)),
                "play": int(v.get("play", 0)),
                "fail": int(v.get("fail", 0)),
            })
        return out

    def reset_today(self):
        prefix = time.strftime("%m%d", time.localtime())
        for k in list(self.s["hours"]):
            if k.startswith(prefix):
                self.s["hours"].pop(k, None)


# --------------------------------------------------------------------------- #
# 日志
# --------------------------------------------------------------------------- #
_SECRET_RE = re.compile(
    r"(vqq_[a-z_]*=|access_token=|refresh_token=|vusession=|p_skey=|cookie=)([^;\s&\"']{4,})",
    re.I,
)


class Logs:
    def __init__(self, state: dict):
        self.state = state
        self.items: list = state.setdefault("logs", [])
        self._lock = threading.Lock()
        del self.items[LOG_LIMIT:]

    def add(self, cat: str, msg: str, lv: str = "info"):
        msg = _SECRET_RE.sub(lambda m: m.group(1) + "***", str(msg))[:400]
        item = {"t": _now(), "lv": lv, "cat": cat, "msg": msg}
        with self._lock:
            self.items.insert(0, item)
            del self.items[LOG_LIMIT:]
        return item

    def tail(self, limit: int = 200, cat: str = "") -> list:
        with self._lock:
            if cat:
                return [i for i in self.items if i.get("cat") == cat][:limit]
            return list(self.items[:limit])

    def clear(self):
        with self._lock:
            self.items.clear()

    def cats(self) -> list:
        with self._lock:
            seen = []
            for i in self.items:
                c = i.get("cat")
                if c and c not in seen:
                    seen.append(c)
            return seen


# --------------------------------------------------------------------------- #
# 面板聚合
# --------------------------------------------------------------------------- #
DEFAULT_PANEL = {
    "countdown_on": False,
    "countdown_sec": 5,
    "auto_defn": "auto",
    "gate_on": False,
    "access_code": "",
    "default_defn": "hd",
    "max_plays": 0,
    "allow_relay_proxy": True,
}


class Panel:
    def __init__(self, base_dir: str, state: dict, persist):
        self.base_dir = base_dir
        self.state = state
        self.persist = persist
        self.auth_store = AdminAuth(base_dir, state)
        self.registry = Registry(state)
        self.stats = Stats(state)
        self.logs = Logs(state)
        p = state.setdefault("panel", {})
        for k, v in DEFAULT_PANEL.items():
            p.setdefault(k, v)
        if not p.get("access_code"):
            p["access_code"] = _alnum(8)
        self.panel = p

    # ---- 便捷 ---- #
    def log(self, cat: str, msg: str, lv: str = "info"):
        self.logs.add(cat, msg, lv)

    def settings(self) -> dict:
        return dict(self.panel)

    def update_settings(self, patch: dict) -> dict:
        p = self.panel
        if "gate_on" in patch:
            p["gate_on"] = bool(patch["gate_on"])
        if "default_defn" in patch:
            v = str(patch["default_defn"])
            if v in ("sd", "hd", "fhd", "2k", "4k"):
                p["default_defn"] = v
        if "max_plays" in patch:
            try:
                p["max_plays"] = max(0, min(64, int(patch["max_plays"])))
            except Exception:
                pass
        if "allow_relay_proxy" in patch:
            p["allow_relay_proxy"] = bool(patch["allow_relay_proxy"])
        if patch.get("regen_code"):
            p["access_code"] = _alnum(8)
        if "countdown_on" in patch:
            p["countdown_on"] = bool(patch["countdown_on"])
        if "countdown_sec" in patch:
            try:
                p["countdown_sec"] = max(0, min(600, int(patch["countdown_sec"])))
            except Exception:
                pass
        if "auto_defn" in patch:
            v = str(patch["auto_defn"])
            if v in ("auto", "sd", "hd", "fhd", "2k", "4k"):
                p["auto_defn"] = v
        return dict(p)

    # ---- 接入闸 ---- #
    def gate_check(self, ident: dict, code: str, ip: str, ua: str,
                   client: str) -> tuple[bool, dict, str]:
        """返回 (是否放行, 设备记录, 拒绝原因)。"""
        dev, is_new = self.registry.touch(ident, ip, ua, client)
        p = self.panel
        if p.get("gate_on"):
            if code and secrets.compare_digest(code.strip().upper(),
                                               str(p.get("access_code", "")).upper()):
                if dev.get("status") != "blocked":
                    dev["status"] = "ok"
                return True, dev, ""
            if dev.get("status") != "ok":
                reason = "blocked" if dev.get("status") == "blocked" else "pending"
                return False, dev, reason
        else:
            if dev.get("status") == "blocked":
                return False, dev, "blocked"
        if is_new:
            self.log("device", "新设备接入 %s · %s · %s" % (
                dev["guid"][:12], dev.get("model") or "-", ip))
        return True, dev, ""

    def overview(self) -> dict:
        t = self.stats.today()
        c = self.registry.counts()
        total = int(self.stats.s.get("total", 0))
        ok = int(self.stats.s.get("ok", 0))
        return {
            "uptime": _now() - self.stats.started_at,
            "started_at": self.stats.started_at,
            "today": t,
            "total": total,
            "ok": ok,
            "fail": int(self.stats.s.get("fail", 0)),
            "plays": int(self.stats.s.get("play", 0)),
            "stream": int(self.stats.s.get("stream", 0)),
            "rate": round(ok * 100.0 / total, 1) if total else 100.0,
            "last_ok": int(self.stats.s.get("last_ok", 0)),
            "devices": c,
            "gate": {"on": bool(self.panel.get("gate_on")),
                     "code": self.panel.get("access_code", "")},
            "settings": self.settings(),
        }

    def export(self, redact: bool = True) -> dict:
        s = self.state
        dev = dict(s.get("device") or {})
        sess = json.loads(json.dumps(s.get("session") or {}))
        if redact:
            for k in list(sess.get("fields", {})):
                sess["fields"][k] = "***"
        return {
            "exported_at": _now(),
            "device": dev,
            "session": sess,
            "panel": self.settings(),
            "devices": [dict(d) for d in self.registry.devices.values()],
            "stats": {"total": self.stats.s.get("total", 0),
                      "play": self.stats.s.get("play", 0)},
        }
