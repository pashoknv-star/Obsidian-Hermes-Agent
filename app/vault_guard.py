#!/usr/bin/python3
"""vault-guard: circuit breaker for the Obsidian vault (runs as `obsidian`).

daemon : follow Syncthing /rest/events/disk; if within WINDOW seconds a folder sees
         > MAX_DELETES deletions or > max(MAX_CHANGES, PCT of files) changes
         (outside .obsidian/), pause all folders + set breaker flag + Telegram alert.
check-git: post-commit numstat check (used by vault-git).
reset  : clear breaker flag and resume folders (admin action).
status : print breaker state.
mass-ok MINUTES : allow mass operations for N minutes (migration, approved bulk edits).
"""
import collections
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import vaultlib as L  # noqa: E402

WINDOW = int(os.environ.get("GUARD_WINDOW_S", 120))
MAX_DELETES = int(os.environ.get("GUARD_MAX_DELETES", 20))
MAX_CHANGES = int(os.environ.get("GUARD_MAX_CHANGES", 20))
PCT = float(os.environ.get("GUARD_PCT", 0.10))
OBSIDIAN_MAX = int(os.environ.get("GUARD_OBSIDIAN_MAX", 200))
GIT = ["git", "--git-dir=/srv/obsidian/vault.git", "--work-tree=/srv/obsidian/vault"]


def folder_sizes():
    out = {}
    for f in L.st("GET", "/rest/config/folders"):
        try:
            out[f["id"]] = L.st("GET", f"/rest/db/status?folder={f['id']}").get("globalFiles", 0)
        except Exception:
            out[f["id"]] = 0
    return out


def daemon():
    since = 0
    try:
        ev = L.st("GET", "/rest/events/disk?limit=1&timeout=1")
        since = ev[-1]["id"] if ev else 0
    except Exception as e:
        L.log(f"startup: cannot read events yet: {e}")
    L.log(f"guard started: window={WINDOW}s deletes>{MAX_DELETES} changes>max({MAX_CHANGES},{PCT:.0%}) since={since}")
    hist = collections.defaultdict(collections.deque)  # folder -> deque[(ts, action, path)]
    sizes, sizes_ts = {}, 0
    while True:
        try:
            evs = L.st("GET", f"/rest/events/disk?since={since}&timeout=60", timeout=75) or []
        except Exception as e:
            L.log(f"events error: {type(e).__name__}: {e}; retry in 5s")
            time.sleep(5)
            since = 0 if "Connection refused" in str(e) else since
            continue
        if evs and evs[0]["id"] < since:  # syncthing restarted: ids reset
            since = 0
        now = time.time()
        for ev in evs:
            since = max(since, ev["id"])
            d = ev.get("data") or {}
            fid = d.get("folderID") or d.get("folder")
            if d.get("type") not in (None, "file", "symlink"):
                continue
            hist[fid].append((now, d.get("action"), d.get("path", ""), ev["type"]))
        if time.time() - sizes_ts > 300:
            try:
                sizes, sizes_ts = folder_sizes(), time.time()
            except Exception:
                pass
        if os.path.exists(L.BREAKER) or L.mass_ok():
            for q in hist.values():
                q.clear()
            continue
        for fid, q in hist.items():
            while q and q[0][0] < now - WINDOW:
                q.popleft()
            main = [x for x in q if not x[2].startswith(".obsidian/")]
            obs = len(q) - len(main)
            dels = len({x[2] for x in main if x[1] == "deleted"})
            chg = len({x[2] for x in main})
            limit_chg = max(MAX_CHANGES, int(PCT * sizes.get(fid, 0)))
            reason = None
            if dels > MAX_DELETES:
                reason = f"папка {fid}: удалено {dels} файлов за {WINDOW} с (порог {MAX_DELETES})"
            elif chg > limit_chg:
                reason = f"папка {fid}: изменено {chg} файлов за {WINDOW} с (порог {limit_chg})"
            elif obs > OBSIDIAN_MAX:
                reason = f"папка {fid}: изменено {obs} файлов в .obsidian за {WINDOW} с"
            if reason:
                src = collections.Counter(x[3] for x in q)
                sample = ", ".join(sorted({x[2] for x in main if x[1] == "deleted"})[:5])
                L.trip(f"{reason}. Источник: {dict(src)}. Примеры: {sample or '-'}")
                q.clear()


def check_git(rev="HEAD"):
    """numstat of the given commit vs parent; trip on mass delete/change."""
    if L.mass_ok():
        return 0
    names = subprocess.run(GIT + ["diff", "--name-status", "--no-renames", f"{rev}~1", rev],
                           capture_output=True, text=True, cwd="/srv/obsidian")
    if names.returncode != 0:  # first commit
        return 0
    rows = [ln.split("\t", 1) for ln in names.stdout.splitlines() if ln.strip()]
    main = [r for r in rows if not r[1].startswith(".obsidian/")]
    dels = sum(1 for r in main if r[0] == "D")
    total = int(subprocess.run(GIT + ["ls-files"], capture_output=True, text=True, cwd="/srv/obsidian").stdout.count("\n")) or 1
    if dels > MAX_DELETES or len(main) > max(MAX_CHANGES, PCT * total):
        L.trip(f"git-коммит {rev}: удалено {dels}, изменено всего {len(main)} из {total} файлов")
        return 3
    return 0


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "daemon":
        daemon()
    elif cmd == "check-git":
        sys.exit(check_git(sys.argv[2] if len(sys.argv) > 2 else "HEAD"))
    elif cmd == "reset":
        L.reset()
        print("reset ok")
    elif cmd == "mass-ok":
        mins = int(sys.argv[2])
        with open(L.MASS_OK, "w") as f:
            f.write(str(time.time() + mins * 60))
        L.log(f"mass operations allowed for {mins} min")
        print(f"mass-ok for {mins} min")
    elif cmd == "status":
        print(open(L.BREAKER).read() if os.path.exists(L.BREAKER) else "ok (not tripped)",
              "| mass-ok active" if L.mass_ok() else "")
    elif cmd == "test-alert":
        print("sent" if L.tg_send("✅ vault-guard: тестовое уведомление") else "failed (see guard.log)")
    else:
        print(__doc__)
        sys.exit(2)


if __name__ == "__main__":
    main()
