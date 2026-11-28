#!/usr/bin/python3
"""Restic backup to HP when due; at most one successful run per 13 days."""
import fcntl
import json
import os
import subprocess
import sys
import time

import vaultlib as L

ENV_FILE = "/srv/obsidian/state/secrets/restic.env"
LAST_OK = "/srv/obsidian/state/restic-last-success"
LOCK = "/srv/obsidian/state/restic.lock"
EXCLUDES = "/srv/obsidian/app/restic-excludes"
MIN_INTERVAL = 13 * 86400


def read_env():
    env = os.environ.copy()
    with open(ENV_FILE, encoding="ascii") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k] = v
    return env


def run(env, *args):
    p = subprocess.run(["restic", *args], env=env, text=True,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=3600)
    for line in p.stdout.splitlines():
        if "password" not in line.lower() and "rest:http" not in line:
            L.log("restic: " + line[:1000])
    if p.returncode:
        raise RuntimeError(f"restic {args[0]} exited {p.returncode}")
    return p.stdout


def main():
    try:
        last = float(open(LAST_OK, encoding="ascii").read().strip())
    except (FileNotFoundError, ValueError):
        last = 0
    if time.time() - last < MIN_INTERVAL:
        print(f"not due; last success {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(last))}")
        return 0
    with open(LOCK, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another backup is running")
            return 0
        env = read_env()
        run(env, "backup", "--tag", "obsidian", "--exclude-file", EXCLUDES,
            "/srv/obsidian/vault", "/srv/obsidian/vault.git")
        raw = run(env, "snapshots", "--latest", "1", "--json")
        snapshots = json.loads(raw)
        if not snapshots:
            raise RuntimeError("backup completed but no snapshot is visible")
        with open(LAST_OK, "w", encoding="ascii") as f:
            f.write(str(time.time()))
        L.log(f"restic backup success: {snapshots[0].get('short_id', snapshots[0].get('id', 'unknown'))}")
        print("backup success", snapshots[0].get("short_id", snapshots[0].get("id")))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        L.log(f"restic backup failed: {type(e).__name__}: {e}")
        L.tg_send("⚠️ Obsidian backup failed: " + str(e)[:500])
        sys.exit(1)
