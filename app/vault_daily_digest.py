#!/usr/bin/python3
"""Create a deterministic daily Git digest in _agent/reports. Stdlib only."""
import argparse
import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import time

VAULT = Path(os.environ.get("VAULT_ROOT", "/srv/obsidian/vault")).resolve()
STATE = Path(os.environ.get("QUEUE_STATE", "/srv/obsidian/state")).resolve()
STAGING = Path(os.environ.get("QUEUE_STAGING", "/srv/obsidian/staging")).resolve()
BREAKER = STATE / "BREAKER_TRIPPED"
GIT = Path("/srv/obsidian/app/bin/vault-git")
NO_GIT = os.environ.get("QUEUE_NO_GIT") == "1"
GIT_DIR = os.environ.get("QUEUE_GIT_DIR", "/srv/obsidian/vault.git")
WORK_TREE = os.environ.get("QUEUE_WORK_TREE", str(VAULT))
GIT_CMD = ["git", "-c", "core.quotepath=false", f"--git-dir={GIT_DIR}", f"--work-tree={WORK_TREE}"]


def snapshot(message):
    proc = subprocess.run([str(GIT), message], capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"git snapshot failed: {(proc.stderr or proc.stdout)[-500:]}")


def git_log(day, mode):
    start = f"{day}T00:00:00"
    end = (datetime.date.fromisoformat(day) + datetime.timedelta(days=1)).isoformat() + "T00:00:00"
    proc = subprocess.run(GIT_CMD + ["log", "--no-renames", f"--since={start}", f"--until={end}",
                                    "--pretty=format:commit%x09%H%x09%h%x09%s", mode],
                          capture_output=True, text=True, timeout=120, check=True)
    commits, latest, additions, deletions = [], {}, 0, 0
    current = None
    for line in proc.stdout.splitlines():
        if line.startswith("commit\t"):
            _, full, short, subject = line.split("\t", 3)
            current = {"hash": full, "short": short, "subject": subject}
            commits.append(current)
            continue
        parts = line.split("\t")
        if not current:
            continue
        if mode == "--name-status" and len(parts) == 2:
            status, path = parts[0], parts[1]
            latest.setdefault(path, status)
        elif mode == "--numstat" and len(parts) == 3:
            added, deleted = parts[0], parts[1]
            if added.isdigit():
                additions += int(added)
            if deleted.isdigit():
                deletions += int(deleted)
    return commits, latest, additions, deletions


def atomic_create(path, text):
    reports = (VAULT / "_agent/reports").resolve()
    dst = path.resolve()
    if dst.parent != reports or not str(reports).startswith(str(VAULT) + os.sep):
        raise ValueError("unsafe report path")
    reports.mkdir(parents=True, exist_ok=True)
    STAGING.mkdir(parents=True, exist_ok=True)
    tmp = STAGING / f".digest-{os.getpid()}-{time.time_ns()}.md"
    try:
        with tmp.open("x", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.link(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)


def render(day, commits, latest, additions, deletions):
    names = {status: sorted(path for path, value in latest.items() if value == status) for status in ("A", "M", "D")}
    other = sorted(path for path, value in latest.items() if value not in ("A", "M", "D"))
    fm = {"owner": "agent", "created": datetime.datetime.now().isoformat(timespec="seconds"),
          "source": "hermes", "date": day, "type": "daily-git-digest"}
    lines = ["---\n" + "".join(f"{k}: {json.dumps(v, ensure_ascii=False)}\n" for k, v in fm.items()) + "---", "",
             f"# Изменения хранилища за {day}", "", "Детерминированный отчёт по Git; смысловое резюме не формировалось, потому что LLM-профиль `obsidian` недоступен.", "",
             "## Статистика", "", f"- Коммитов: {len(commits)}.",
             f"- Создано файлов: {len(names['A'])}.", f"- Изменено файлов: {len(names['M'])}.",
             f"- Удалено файлов: {len(names['D'])}.", f"- Добавлено строк: {additions}.",
             f"- Удалено строк: {deletions}.", ""]
    titles = (("A", "Созданные файлы"), ("M", "Изменённые файлы"), ("D", "Удалённые файлы"))
    for status, title in titles:
        lines += [f"## {title}", ""]
        paths = names[status]
        lines += [f"- `{path}`" for path in paths[:100]] or ["- Нет."]
        if len(paths) > 100:
            lines.append(f"- … ещё {len(paths) - 100}.")
        lines.append("")
    if other:
        lines += ["## Прочие изменения", ""] + [f"- `{path}`" for path in other[:100]] + [""]
    lines += ["## Коммиты", ""]
    lines += [f"- `{c['short']}` — {c['subject']}" for c in commits[:100]] or ["- Нет."]
    if len(commits) > 100:
        lines.append(f"- … ещё {len(commits) - 100}.")
    return "\n".join(lines).rstrip() + "\n"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", default=datetime.date.today().isoformat())
    args = parser.parse_args()
    datetime.date.fromisoformat(args.date)
    if BREAKER.exists():
        print("DIGEST_BREAKER_ACTIVE")
        return 0
    report = VAULT / f"_agent/reports/{args.date}-changes.md"
    if report.exists():
        print(f"DIGEST_EXISTS {report.relative_to(VAULT)}")
        return 0
    if not NO_GIT:
        snapshot(f"pre daily digest {args.date}")
    commits, latest, additions, deletions = git_log(args.date, "--name-status")
    _, _, additions, deletions = git_log(args.date, "--numstat")
    atomic_create(report, render(args.date, commits, latest, additions, deletions))
    if BREAKER.exists():
        raise RuntimeError("circuit breaker tripped before digest commit")
    if not NO_GIT:
        snapshot(f"daily digest {args.date}")
    print(f"DIGEST_CREATED {report.relative_to(VAULT)} commits={len(commits)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
