#!/usr/bin/python3
"""vault-tg-inbox: Telegram bot -> Obsidian Inbox/ capture (runs as `obsidian`, no LLM).

Only messages from TELEGRAM_CHAT_ID (Pavel's user id) are accepted. Each message becomes
a new note in Inbox/ (create-only, atomic). Photos/documents (<=20 MB) are saved to
Inbox/attachments/ and embedded. Commands: /start, /status.
"""
import datetime
import json
import os
import re
import sys
import time
import urllib.request
import unicodedata

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import vaultlib as L  # noqa: E402

VAULT = "/srv/obsidian/vault"
STAGING = "/srv/obsidian/staging"
OFFSET_FILE = os.path.join(L.STATE, "tg_offset")
WIN_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}


def slug(s, n=60):
    s = unicodedata.normalize("NFC", s).strip().split("\n")[0]
    s = re.sub(r"[^\w\- ]", " ", s, flags=re.U)
    s = re.sub(r"\s+", " ", s).strip(" .-")[:n].rstrip(" .")
    if s.split(" ")[0].upper() in WIN_RESERVED:
        s = "_" + s
    return s or "note"


def atomic_create(rel, data: bytes):
    target_dir = os.path.realpath(os.path.dirname(os.path.join(VAULT, rel)))
    if not target_dir.startswith(os.path.realpath(VAULT) + os.sep):
        raise PermissionError("attachment path escapes vault")
    os.makedirs(target_dir, exist_ok=True)
    base, ext = os.path.splitext(rel)
    i = 2
    while os.path.exists(os.path.join(VAULT, rel)):
        rel = f"{base}-{i}{ext}"
        i += 1
    tmp = os.path.join(STAGING, f".tg-{os.getpid()}-{time.time_ns()}")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.link(tmp, os.path.join(VAULT, rel))
    os.unlink(tmp)
    return rel


def download(file_id, name_hint):
    info = L.tg_call("getFile", {"file_id": file_id})["result"]
    if info.get("file_size", 0) > 20 * 1024 * 1024:
        raise ValueError("file > 20 MB")
    tok = L.secrets()["TELEGRAM_BOT_TOKEN"]
    req = urllib.request.Request(f"https://api.telegram.org/file/bot{tok}/{info['file_path']}", headers={"User-Agent": L.UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read()
    ext = os.path.splitext(info["file_path"])[1] or os.path.splitext(name_hint)[1]
    stem = slug(os.path.splitext(name_hint)[0] or "file", 50)
    return atomic_create(f"Inbox/attachments/{datetime.datetime.now():%Y%m%d-%H%M%S} {stem}{ext}", data)


def handle(msg, allowed):
    chat = msg.get("chat", {})
    frm = msg.get("from", {})
    if str(frm.get("id")) != allowed or chat.get("type") != "private":
        L.log(f"tg: ignored message from id={frm.get('id')} chat={chat.get('id')}")
        return
    text = msg.get("text") or msg.get("caption") or ""
    if text.strip() in ("/start", "/help"):
        L.tg_send("Пришлите текст, фото или файл — сохраню в Inbox/ базы Obsidian. /status — состояние Предохранителя.", chat["id"])
        return
    if text.strip() == "/status":
        st = open(L.BREAKER).read() if os.path.exists(L.BREAKER) else "Предохранитель: ok"
        L.tg_send(st, chat["id"])
        return
    embeds = []
    if msg.get("photo"):
        embeds.append(download(msg["photo"][-1]["file_id"], "photo.jpg"))
    if msg.get("document"):
        d = msg["document"]
        embeds.append(download(d["file_id"], d.get("file_name", "file")))
    if msg.get("voice") or msg.get("video") or msg.get("video_note"):
        L.tg_send("Голос и видео пока не сохраняю — пришлите текстом.", chat["id"])
        if not text:
            return
    if not text and not embeds:
        return
    now = datetime.datetime.now()
    fwd = msg.get("forward_origin") or {}
    src = fwd.get("sender_user", {}).get("first_name") or fwd.get("chat", {}).get("title") or fwd.get("sender_user_name")
    fm = {"source": "telegram", "created": now.isoformat(timespec="seconds"), "owner": "user", "status": "inbox"}
    if src:
        fm["forwarded_from"] = src
    head = "---\n" + "".join(f"{k}: {json.dumps(v, ensure_ascii=False)}\n" for k, v in fm.items()) + "---\n\n"
    body = text.strip() + "\n" + "".join(f"\n![[{os.path.basename(e)}]]\n" for e in embeds)
    title = slug(text) if text else "вложение"
    rel = atomic_create(f"Inbox/{now:%Y-%m-%d %H%M} {title}.md", (head + body).encode("utf-8"))
    L.tg_send(f"✓ {rel}", chat["id"])
    L.log(f"tg: saved {rel}")


def main():
    s = L.secrets()
    allowed = s.get("TELEGRAM_CHAT_ID")
    if not s.get("TELEGRAM_BOT_TOKEN") or not allowed:
        L.log("tg-inbox: token/chat id missing, exiting")
        sys.exit(78)  # EX_CONFIG: systemd will not restart (RestartPreventExitStatus)
    hook = L.tg_call("getWebhookInfo", {})["result"].get("url")
    if hook:
        L.log("tg-inbox: bot has a webhook set (used elsewhere?) — refusing to poll")
        sys.exit(78)
    try:
        offset = int(open(OFFSET_FILE).read().strip())
    except (FileNotFoundError, ValueError):
        offset = 0
    L.log("tg-inbox started")
    while True:
        try:
            r = L.tg_call("getUpdates", {"offset": offset, "timeout": 50, "allowed_updates": '["message"]'}, timeout=65)
        except Exception as e:
            L.log(f"tg getUpdates error: {type(e).__name__}: {str(e)[:150]}")
            time.sleep(10)
            continue
        for u in r.get("result", []):
            offset = u["update_id"] + 1
            try:
                if "message" in u:
                    handle(u["message"], allowed)
            except Exception as e:
                L.log(f"tg handle error: {type(e).__name__}: {e}")
                L.tg_send(f"Ошибка сохранения: {type(e).__name__}")
            with open(OFFSET_FILE, "w") as f:
                f.write(str(offset))


if __name__ == "__main__":
    main()
