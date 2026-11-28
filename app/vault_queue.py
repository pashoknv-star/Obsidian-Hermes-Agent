#!/usr/bin/python3
"""Deterministic, idempotent file queue for the Obsidian vault. Stdlib only."""
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

APP = Path(__file__).resolve().parent
sys.path.insert(0, str(APP))
import vault_index as vi  # noqa: E402

VAULT = Path(os.environ.get("VAULT_ROOT", "/srv/obsidian/vault")).resolve()
STATE = Path(os.environ.get("QUEUE_STATE", "/srv/obsidian/state")).resolve()
STAGING = Path(os.environ.get("QUEUE_STAGING", "/srv/obsidian/staging")).resolve()
DB = STATE / "queue.db"
INDEX_DB = Path(os.environ.get("QUEUE_INDEX_DB", "/srv/obsidian/state/index.db")).resolve()
BREAKER = STATE / "BREAKER_TRIPPED"
# Process exclusivity is provided by systemd ExecStart flock.
GIT = Path("/srv/obsidian/app/bin/vault-git")
QUIET_S = int(os.environ.get("QUEUE_QUIET_S", "180"))
NO_GIT = os.environ.get("QUEUE_NO_GIT") == "1"
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")
FM_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*\r?\n?", re.S)


def connect_db():
    con = sqlite3.connect(DB, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("""CREATE TABLE IF NOT EXISTS queue_tasks(
        task_id TEXT PRIMARY KEY, source_path TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
        claimed_at REAL, finished_at REAL, result_path TEXT, error TEXT,
        updated_at REAL NOT NULL)""")
    con.execute("""CREATE TABLE IF NOT EXISTS queue_rejections(
        source_path TEXT PRIMARY KEY, task_id TEXT, reason TEXT NOT NULL,
        updated_at REAL NOT NULL)""")
    con.commit()
    return con


def reject(con, path, task_id, reason):
    con.execute("INSERT OR REPLACE INTO queue_rejections VALUES(?,?,?,?)",
                (str(path), task_id, reason, time.time()))
    con.commit()


def parse_task(path):
    if path.is_symlink() or path.stat().st_size > 200000:
        raise ValueError("symlink or oversized task")
    text = path.read_text(encoding="utf-8")
    match = FM_RE.match(text)
    if not match:
        raise ValueError("frontmatter is missing")
    fm = {}
    for line in match.group(1).splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if ":" not in line:
            raise ValueError("unsupported frontmatter line")
        key, value = line.split(":", 1)
        key, value = key.strip(), value.strip()
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", key):
            raise ValueError("invalid frontmatter key")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        fm[key] = value
    task_id = fm.get("id", "")
    if not ID_RE.fullmatch(task_id) or task_id.endswith((".", " ")) or task_id.split(".")[0].upper() in vi.WIN_RESERVED:
        raise ValueError("invalid task id")
    if fm.get("status") != "new":
        return None
    task_type = fm.get("type", "")
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", task_type):
        raise ValueError("invalid task type")
    return {"id": task_id, "type": task_type, "path": path, "body": text[match.end():]}


def result_rel(task_id):
    return f"_agent/results/{task_id}-result.md"


def matching_result(task_id):
    path = VAULT / result_rel(task_id)
    if not path.exists() or path.is_symlink():
        return False
    head = path.read_text(encoding="utf-8", errors="replace")[:2000]
    return f'task_id: {json.dumps(task_id)}\n' in head


def atomic_create(rel, text):
    rel_path = Path(rel)
    if rel_path.is_absolute() or ".." in rel_path.parts or not rel.startswith("_agent/results/"):
        raise ValueError("result path outside allowed root")
    dst = (VAULT / rel_path).resolve()
    results = (VAULT / "_agent/results").resolve()
    if dst.parent != results or not str(results).startswith(str(VAULT) + os.sep):
        raise ValueError("unsafe result path")
    results.mkdir(parents=True, exist_ok=True)
    if not str(STAGING).startswith("/srv/obsidian") and not os.environ.get("QUEUE_FIXTURE"):
        raise ValueError("unsafe staging root")
    STAGING.mkdir(parents=True, exist_ok=True)
    tmp = STAGING / f".queue-{os.getpid()}-{time.time_ns()}.md"
    try:
        with tmp.open("x", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.link(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)
    return rel


def document(task_id, task_type, status, markdown):
    fm = {
        "owner": "agent",
        "created": datetime.datetime.now().isoformat(timespec="seconds"),
        "source": "hermes",
        "task_id": task_id,
        "task_type": task_type,
        "status": status,
    }
    head = "---\n" + "".join(f"{k}: {json.dumps(v, ensure_ascii=False)}\n" for k, v in fm.items()) + "---\n\n"
    return head + markdown.rstrip() + "\n"


def list_section(title, items, render, limit=30):
    lines = [f"## {title}", "", f"Всего: {len(items)}.", ""]
    for item in items[:limit]:
        lines.append(f"- {render(item)}")
    if len(items) > limit:
        lines.append(f"- … ещё {len(items) - limit}.")
    lines.append("")
    return lines


def perform(task):
    kind = task["type"]
    if kind == "test":
        return "done", "# Тестовая задача выполнена\n\nФайл-задача обработан детерминированным обработчиком очереди без LLM.\n"
    if kind == "vault_audit":
        con = vi.connect(str(INDEX_DB))
        vi.update(root=str(VAULT), con=con)
        stats = vi.stats(con)
        orphans = vi.orphans(con)
        broken = vi.broken_links(con)
        nofm = vi.no_frontmatter(con)
        lines = ["# Механический аудит хранилища", "", "Отчёт создан скриптом; смысловые выводы не формировались.", "",
                 "## Статистика", "", f"- Файлов: {stats['files']}.", f"- Заметок: {stats['notes']}.",
                 f"- Ссылок: {stats['links']}.", f"- Битых локальных ссылок: {stats['broken_links']}.",
                 f"- Тегов: {stats['tags']}.", ""]
        lines += list_section("Битые локальные ссылки", broken, lambda x: f"`{x['src']}` → `{x['target']}`")
        lines += list_section("Заметки без frontmatter", nofm, lambda x: f"`{x}`")
        lines += list_section("Заметки-сироты", orphans, lambda x: f"`{x}`")
        return "done", "\n".join(lines)
    return "blocked", ("# Задача ожидает LLM-провайдера\n\n"
                       f"Тип `{kind}` требует профиля `obsidian` с рабочим LLM. "
                       "Сейчас провайдер недоступен; задача не выполнялась и не будет повторяться автоматически.\n")


def snapshot(message):
    proc = subprocess.run([str(GIT), message], capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"git snapshot failed: {(proc.stderr or proc.stdout)[-500:]}")
    return (proc.stdout or proc.stderr).strip()


def finish(con, task_id, status, result=None, error=None):
    con.execute("UPDATE queue_tasks SET status=?,finished_at=?,result_path=?,error=?,updated_at=? WHERE task_id=?",
                (status, time.time(), result, error, time.time(), task_id))
    con.commit()


def process(con, task):
    task_id = task["id"]
    row = con.execute("SELECT status,claimed_at FROM queue_tasks WHERE task_id=?", (task_id,)).fetchone()
    if row:
        status, claimed = row
        if status in ("done", "error", "blocked"):
            return "skipped"
        if status == "running" and claimed and time.time() - claimed < 900:
            return "running"
    con.execute("""INSERT INTO queue_tasks(task_id,source_path,status,attempts,claimed_at,updated_at)
                   VALUES(?,?, 'running',1,?,?)
                   ON CONFLICT(task_id) DO UPDATE SET status='running',attempts=attempts+1,claimed_at=excluded.claimed_at,
                   finished_at=NULL,result_path=NULL,error=NULL,updated_at=excluded.updated_at""",
                (task_id, str(task["path"]), time.time(), time.time()))
    con.commit()
    rel = result_rel(task_id)
    try:
        if matching_result(task_id):
            if not NO_GIT:
                snapshot(f"post task {task_id} recovery")
            finish(con, task_id, "done", rel)
            return "recovered"
        if (VAULT / rel).exists():
            raise RuntimeError("result name belongs to another task")
        if not NO_GIT:
            snapshot(f"pre task {task_id}")
        if BREAKER.exists():
            raise RuntimeError("circuit breaker tripped before result write")
        status, markdown = perform(task)
        atomic_create(rel, document(task_id, task["type"], status, markdown))
        if not NO_GIT:
            snapshot(f"post task {task_id}: {status}")
        finish(con, task_id, status, rel)
        return status
    except Exception as exc:
        error = f"{type(exc).__name__}: {str(exc)[:500]}"
        finish(con, task_id, "error", None, error)
        print(f"QUEUE_ERROR {task_id} {error}", file=sys.stderr, flush=True)
        return "error"


def run_once():
    if BREAKER.exists():
        print("QUEUE_BREAKER_ACTIVE")
        return {"breaker": True}
    counts = {}
    tasks = VAULT / "_agent/tasks"
    tasks.mkdir(parents=True, exist_ok=True)
    con = connect_db()
    for path in sorted(tasks.glob("*.md")):
        if not path.is_file() or time.time() - path.stat().st_mtime < QUIET_S:
            continue
        if con.execute("SELECT 1 FROM queue_rejections WHERE source_path=?", (str(path),)).fetchone():
            continue
        try:
            task = parse_task(path)
            if task is None:
                continue
            old = con.execute("SELECT source_path FROM queue_tasks WHERE task_id=?", (task["id"],)).fetchone()
            if old and old[0] != str(path):
                reject(con, path, task["id"], "duplicate task id")
                counts["rejected"] = counts.get("rejected", 0) + 1
                continue
            prior_rejection = con.execute("SELECT 1 FROM queue_rejections WHERE source_path=?", (str(path),)).fetchone()
            if prior_rejection:
                continue
            status = process(con, task)
        except Exception as exc:
            task_id = f"invalid-{hashlib.sha256(str(path).encode()).hexdigest()[:20]}"
            reject(con, path, task_id, f"{type(exc).__name__}: {str(exc)[:500]}")
            status = "rejected"
        counts[status] = counts.get(status, 0) + 1
    print("QUEUE_RUN " + json.dumps(counts, ensure_ascii=False), flush=True)
    return counts


def main():
    STATE.mkdir(parents=True, exist_ok=True)
    run_once()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
