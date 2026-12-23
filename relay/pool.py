"""账号池：多份登录态管理 + 扫码配对。

设计要点
--------
`state["session"]` 仍然是「当前生效的那一份」，所有既有代码（上游取流、bootstrap、
总览、导出）继续读它，不用改。`state["pool"]["accounts"]` 是账号池本体，切换主账号
时把该账号的字段镜像进 session。这样向后兼容，且语义清晰：

    pool.accounts  = 库存
    pool.primary   = 当前用哪一份
    session.fields = 当前生效的镜像（= primary 的 fields）

扫码配对
--------
`pairs[token]` 记录一次待完成的配对。手机扫码打开 `/join/<token>`，页面向
`/join/<token>/state` 轮询；客户端（hook）通过 `/pair/pending` 发现有等待中的配对，
把本机真实 cookie POST 到 `/join/<token>/submit` 完成入池。
"""

import secrets
import threading
import time

COOKIE_ORDER = [
    "vqq_appid",
    "vqq_openid",
    "vqq_access_token",
    "vqq_vuserid",
    "vqq_vusession",
    "vqq_refresh_token",
    "main_login",
    "p_vuserid",
    # App 原生会话字段：上游 getvinfo 判登录态时读的是这一组（vusession/vuserid），
    # 只带 vqq_* 前缀时会被当成未登录，返回 login=-2。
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

PAIR_TTL = 300  # 配对码有效期（秒）
MAX_ACCOUNTS = 32


def _now() -> int:
    return int(time.time())


def _tail(s: str, n: int = 4) -> str:
    s = s or ""
    return s[-n:] if len(s) > n else s


def build_cookie(fields: dict) -> str:
    f = dict(fields or {})
    # 腾讯视频靠 main_login 判定登录来源；手工录入的账号常常缺这一项，
    # 缺了会被上游当成未登录（getvinfo 返回 login=-2），这里补默认值。
    if f.get("vqq_vuserid") and not f.get("main_login"):
        f["main_login"] = "vqq"
    if f.get("vqq_vuserid") and str(f.get("p_vuserid") or "").strip() in ("", "0"):
        f["p_vuserid"] = f["vqq_vuserid"]
    return ";".join("%s=%s" % (k, f[k]) for k in COOKIE_ORDER if f.get(k))


def normalize(fields: dict) -> dict:
    """只保留约定字段，并剔除空值。"""
    return {k: str(v).strip() for k, v in (fields or {}).items()
            if k in COOKIE_ORDER and str(v).strip()}


def is_usable(fields: dict) -> bool:
    """能播放的最小条件。"""
    return bool(fields.get("vqq_vuserid") and fields.get("vqq_vusession"))


class AccountPool:
    def __init__(self, state: dict, lock: threading.Lock, persist):
        self.state = state
        self.lock = lock
        self._persist = persist
        p = state.setdefault("pool", {})
        p.setdefault("accounts", [])
        p.setdefault("primary", "")
        p.setdefault("pairs", {})
        self._migrate()

    # ------------------------------------------------------------------ #
    # 兼容：把老的单会话迁移成池里第一条
    # ------------------------------------------------------------------ #
    def _migrate(self):
        p = self.state["pool"]
        if p["accounts"]:
            return
        legacy = normalize((self.state.get("session") or {}).get("fields") or {})
        if not is_usable(legacy):
            return
        acc = self._new_account(legacy, source="legacy", label="", device={})
        p["accounts"].append(acc)
        p["primary"] = acc["id"]

    def _new_account(self, fields: dict, source: str, label: str, device: dict) -> dict:
        fields = normalize(fields)
        aid = "acc_" + secrets.token_hex(5)
        tail = _tail(fields.get("vqq_vuserid", "")) or _tail(fields.get("vqq_openid", ""))
        return {
            "id": aid,
            "label": label or ("账号 " + (tail or aid[-4:])),
            "fields": fields,
            "source": source,
            "enabled": True,
            "created_at": _now(),
            "updated_at": _now(),
            "last_ok": 0,
            "last_error": "",
            "device": {
                "guid": device.get("guid", ""),
                "model": device.get("model", ""),
                "brand": device.get("brand", ""),
            },
        }

    # ------------------------------------------------------------------ #
    # 查询
    # ------------------------------------------------------------------ #
    def raw(self):
        return self.state["pool"]["accounts"]

    def get(self, aid: str):
        for a in self.raw():
            if a["id"] == aid:
                return a
        return None

    def primary_id(self) -> str:
        return self.state["pool"].get("primary", "")

    def active(self):
        p = self.state["pool"]
        a = self.get(p.get("primary", ""))
        if a and a.get("enabled"):
            return a
        # 主账号不可用时退到第一个启用的可用账号
        for x in self.raw():
            if x.get("enabled") and is_usable(x.get("fields") or {}):
                return x
        return None

    def active_fields(self) -> dict:
        a = self.active()
        return dict(a["fields"]) if a else {}

    def active_cookie(self) -> str:
        return build_cookie(self.active_fields())

    def public(self):
        """给面板用的列表（字段脱敏，只暴露尾号）。"""
        pid = self.primary_id()
        out = []
        for a in self.raw():
            f = a.get("fields") or {}
            out.append({
                "id": a["id"],
                "label": a.get("label", ""),
                "source": a.get("source", ""),
                "enabled": bool(a.get("enabled")),
                "primary": a["id"] == pid,
                "usable": is_usable(f),
                "vuserid_tail": _tail(f.get("vqq_vuserid", "")),
                "openid_tail": _tail(f.get("vqq_openid", ""), 6),
                "has_refresh": bool(f.get("vqq_refresh_token")),
                "field_count": len(f),
                "created_at": a.get("created_at", 0),
                "updated_at": a.get("updated_at", 0),
                "last_ok": a.get("last_ok", 0),
                "last_error": a.get("last_error", ""),
                "device": a.get("device", {}),
            })
        return out

    def summary(self) -> dict:
        accs = self.raw()
        enabled = [a for a in accs if a.get("enabled")]
        usable = [a for a in enabled if is_usable(a.get("fields") or {})]
        act = self.active()
        f = (act or {}).get("fields") or {}
        return {
            "count": len(accs),
            "enabled": len(enabled),
            "usable": len(usable),
            "primary_id": self.primary_id(),
            "primary_label": (act or {}).get("label", ""),
            "logged_in": bool(act and is_usable(f)),
            "vuserid": f.get("vqq_vuserid", ""),
            "openid_tail": _tail(f.get("vqq_openid", ""), 6),
            "has_refresh_token": bool(f.get("vqq_refresh_token")),
            "updated_at": (act or {}).get("updated_at", 0),
            "expire_at": 0,
            "last_error": (act or {}).get("last_error", ""),
        }

    # ------------------------------------------------------------------ #
    # 写操作
    # ------------------------------------------------------------------ #
    def _mirror_locked(self, acc):
        """把账号字段镜像进 session，供既有读取路径使用。"""
        s = self.state.setdefault("session", {})
        s["fields"] = dict((acc or {}).get("fields") or {})
        s["updated_at"] = (acc or {}).get("updated_at", 0)
        s["expire_at"] = 0
        s["last_error"] = (acc or {}).get("last_error", "")

    def add(self, fields: dict, source: str = "manual", label: str = "",
            device: dict | None = None, make_primary: bool = False):
        fields = normalize(fields)
        if not is_usable(fields):
            raise ValueError("缺少 vqq_vuserid 或 vqq_vusession")
        with self.lock:
            p = self.state["pool"]
            # 同一账号（vuserid+vusession 相同）不重复入池，只刷新
            for a in p["accounts"]:
                old = a.get("fields") or {}
                if (old.get("vqq_vuserid") == fields.get("vqq_vuserid")
                        and old.get("vqq_vusession") == fields.get("vqq_vusession")):
                    old.update(fields)
                    a["updated_at"] = _now()
                    a["last_error"] = ""
                    if a["id"] == p.get("primary"):
                        self._mirror_locked(a)
                    self._persist()
                    return a
            if len(p["accounts"]) >= MAX_ACCOUNTS:
                raise ValueError("账号池已满（上限 %d）" % MAX_ACCOUNTS)
            acc = self._new_account(fields, source, label, device or {})
            p["accounts"].append(acc)
            if make_primary or not p.get("primary"):
                p["primary"] = acc["id"]
                self._mirror_locked(acc)
            self._persist()
            return acc

    def update(self, aid: str, label=None, enabled=None, fields=None):
        with self.lock:
            a = self.get(aid)
            if not a:
                return None
            if label is not None:
                a["label"] = str(label)[:60]
            if enabled is not None:
                a["enabled"] = bool(enabled)
            if fields:
                a["fields"].update(normalize(fields))
                a["updated_at"] = _now()
                a["last_error"] = ""
            if a["id"] == self.primary_id():
                if a.get("enabled"):
                    self._mirror_locked(a)
                else:
                    # 主账号被停用：让位给下一个可用账号，避免下发空 cookie
                    nxt = next((x for x in self.raw()
                                if x["id"] != a["id"] and x.get("enabled")
                                and is_usable(x.get("fields") or {})), None)
                    self.state["pool"]["primary"] = nxt["id"] if nxt else ""
                    self._mirror_locked(nxt)
            self._persist()
            return a

    def set_primary(self, aid: str) -> bool:
        with self.lock:
            a = self.get(aid)
            if not a or not is_usable(a.get("fields") or {}):
                return False
            a["enabled"] = True
            self.state["pool"]["primary"] = aid
            self._mirror_locked(a)
            self._persist()
            return True

    def remove(self, aid: str) -> bool:
        with self.lock:
            p = self.state["pool"]
            before = len(p["accounts"])
            p["accounts"] = [a for a in p["accounts"] if a["id"] != aid]
            if len(p["accounts"]) == before:
                return False
            if p.get("primary") == aid:
                nxt = next((x for x in p["accounts"]
                            if x.get("enabled") and is_usable(x.get("fields") or {})), None)
                p["primary"] = nxt["id"] if nxt else ""
                self._mirror_locked(nxt)
            self._persist()
            return True

    def mark_ok(self, aid: str, ok: bool, msg: str = ""):
        with self.lock:
            a = self.get(aid)
            if not a:
                return
            a["last_error"] = "" if ok else msg[:200]
            if ok:
                a["last_ok"] = _now()
            if a["id"] == self.primary_id():
                self.state["session"]["last_error"] = a["last_error"]
            self._persist()

    def clear_all(self) -> int:
        with self.lock:
            p = self.state["pool"]
            n = len(p["accounts"])
            p["accounts"] = []
            p["primary"] = ""
            self._mirror_locked(None)
            self._persist()
            return n

    # ------------------------------------------------------------------ #
    # 扫码配对
    # ------------------------------------------------------------------ #
    def _gc_pairs_locked(self):
        pairs = self.state["pool"]["pairs"]
        now = _now()
        for tok in [t for t, v in pairs.items() if v.get("exp", 0) < now - 60]:
            pairs.pop(tok, None)

    def pair_new(self, ttl: int = PAIR_TTL) -> dict:
        with self.lock:
            self._gc_pairs_locked()
            tok = secrets.token_urlsafe(9)
            self.state["pool"]["pairs"][tok] = {
                "created": _now(),
                "exp": _now() + ttl,
                "status": "waiting",   # waiting | done | expired | cancelled
                "account_id": "",
                "device": {},
                "by": "",
            }
            self._persist()
            return {"token": tok, "exp": self.state["pool"]["pairs"][tok]["exp"], "ttl": ttl}

    def pair_get(self, tok: str):
        with self.lock:
            self._gc_pairs_locked()
            p = self.state["pool"]["pairs"].get(tok)
            if not p:
                return None
            if p["status"] == "waiting" and p["exp"] < _now():
                p["status"] = "expired"
            return dict(p)

    def pair_submit(self, tok: str, fields: dict, device: dict | None = None,
                    by: str = "") -> dict:
        fields = normalize(fields)
        if not is_usable(fields):
            raise ValueError("缺少 vqq_vuserid 或 vqq_vusession")
        with self.lock:
            pairs = self.state["pool"]["pairs"]
            p = pairs.get(tok)
            if not p:
                raise ValueError("配对不存在")
            if p["status"] == "done":
                raise ValueError("该配对已完成")
            if p["status"] != "waiting" or p["exp"] < _now():
                raise ValueError("配对已失效，请重新生成二维码")
            acc = self.add(fields, source="qr", device=device or {}, make_primary=False)
            p["status"] = "done"
            p["account_id"] = acc["id"]
            p["device"] = dict(device or {})
            p["by"] = by
            self._persist()
            return {"account_id": acc["id"], "label": acc.get("label", "")}

    def pair_cancel(self, tok: str) -> bool:
        with self.lock:
            p = self.state["pool"]["pairs"].get(tok)
            if not p:
                return False
            p["status"] = "cancelled"
            self._persist()
            return True

    def pair_pending(self):
        """给客户端轮询：当前所有在等 cookie 的配对。"""
        with self.lock:
            self._gc_pairs_locked()
            now = _now()
            return [{"token": t, "exp": v["exp"]}
                    for t, v in self.state["pool"]["pairs"].items()
                    if v.get("status") == "waiting" and v.get("exp", 0) >= now]
