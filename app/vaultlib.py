#!/usr/bin/python3
"""Shared helpers for vault services (runs as user `obsidian`). Stdlib only."""
import json
import os
import time
import urllib.parse
import urllib.request

STATE = "/srv/obsidian/state"
SECRETS = os.path.join(STATE, "secrets", "telegram.env")
BREAKER = os.path.join(STATE, "BREAKER_TRIPPED")
MASS_OK = os.path.join(STATE, "MASS_OK")  # contains unix expiry timestamp
ST_CONFIG = "/srv/obsidian/.local/state/syncthing/config.xml"
ST_URL = "http://127.0.0.1:8384"
LOG = os.path.join(STATE, "logs", "guard.log")
UA = "vault-guard/1.0 (curl-compatible)"


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def secrets():
    env = {}
    try:
        with open(SECRETS, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip("'\"")
    except FileNotFoundError:
        pass
    return env


def tg_call(method, params, timeout=40):
    s = secrets()
    tok = s.get("TELEGRAM_BOT_TOKEN")
    if not tok:
        raise RuntimeError("TELEGRAM_BOT_TOKEN not set in " + SECRETS)
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{tok}/{method}", data=data, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def tg_send(text, chat_id=None):
    try:
        cid = chat_id or secrets().get("TELEGRAM_CHAT_ID")
        if not cid:
            raise RuntimeError("TELEGRAM_CHAT_ID not set")
        tg_call("sendMessage", {"chat_id": cid, "text": text[:4000], "disable_web_page_preview": "true"})
        return True
    except Exception as e:  # alert must never crash the caller
        log(f"telegram send failed: {type(e).__name__}: {str(e)[:200]}")
        return False


def st_key():
    import re
    with open(ST_CONFIG, encoding="utf-8") as f:
        m = re.search(r"<apikey>([^<]+)</apikey>", f.read())
    return m.group(1)


def st(method, path, body=None, timeout=70):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(ST_URL + path, data=data, method=method,
                                 headers={"X-API-Key": st_key(), "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw) if raw else None


def mass_ok():
    try:
        with open(MASS_OK, encoding="utf-8") as f:
            return float(f.read().strip() or 0) > time.time()
    except (FileNotFoundError, ValueError):
        return False


def trip(reason, folders=None):
    """Pause Syncthing folders, set breaker flag, alert. Idempotent."""
    already = os.path.exists(BREAKER)
    paused = []
    try:
        for f in st("GET", "/rest/config/folders"):
            if folders is None or f["id"] in folders:
                if not f.get("paused"):
                    st("PATCH", f"/rest/config/folders/{f['id']}", {"paused": True})
                paused.append(f["id"])
    except Exception as e:
        log(f"pause failed: {e}")
    with open(BREAKER, "w", encoding="utf-8") as fh:
        json.dump({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "reason": reason, "paused": paused}, fh, ensure_ascii=False)
    log(f"BREAKER TRIPPED: {reason}; paused={paused}")
    if not already:
        tg_send("⛔ Obsidian vault: сработал Предохранитель\n" + reason +
                f"\nПапки на паузе: {', '.join(paused) or '-'}\n"
                "Синхронизация и запись агента остановлены. Откат: git на VPS, затем vault-guard reset.")


def reset():
    if os.path.exists(BREAKER):
        os.unlink(BREAKER)
    for f in st("GET", "/rest/config/folders"):
        if f.get("paused"):
            st("PATCH", f"/rest/config/folders/{f['id']}", {"paused": False})
    log("breaker reset by admin; folders resumed")
