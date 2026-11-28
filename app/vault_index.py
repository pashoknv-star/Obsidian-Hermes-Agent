#!/usr/bin/python3
"""vault-index: deterministic SQLite FTS5 index of an Obsidian vault.

Runs as user `obsidian`. No third-party deps except PyYAML (python3-yaml, optional).
CLI: vault-index <command> [args]  (see --help)
"""
import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import unicodedata
import zlib

VAULT = os.environ.get("VAULT_ROOT", "/srv/obsidian/vault")
DB = os.environ.get("VAULT_INDEX_DB", "/srv/obsidian/state/index.db")
SKIP_DIRS = {".obsidian", ".stversions", ".stfolder", ".trash", ".git"}
SKIP_FILE_RE = re.compile(r"^(~.*|.*\.tmp|\.syncthing\..*|~syncthing~.*|Thumbs\.db|\.stignore|\.gitkeep)$")
MD_EXT = (".md",)

try:
    import yaml  # type: ignore
except Exception:  # pragma: no cover
    yaml = None

FM_RE = re.compile(r"\A---\s*\n(.*?)\n(?:---|\.\.\.)\s*(?:\n|\Z)", re.S)
CODE_RE = re.compile(r"```.*?```|`[^`\n]*`", re.S)
WIKI_RE = re.compile(r"!?\[\[([^\]\|#\^\n]*)(?:[#\^][^\]\|\n]*)?(?:\|[^\]\n]*)?\]\]")
MDLINK_RE = re.compile(r"\[[^\]\n]*\]\((?![A-Za-z][A-Za-z0-9+.-]*:|#)([^)\s]+?)\)")
TAG_RE = re.compile(r"(?<![\w/#&])#([\w][\w\-/]*)", re.U)
H1_RE = re.compile(r"^#\s+(.+)$", re.M)

WIN_BAD_CHARS = set('<>:"\\|?*')
WIN_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}

SCHEMA = """
CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, mtime REAL, size INTEGER, sha256 TEXT, is_md INTEGER);
CREATE TABLE IF NOT EXISTS notes(path TEXT PRIMARY KEY, title TEXT, fm TEXT, has_fm INTEGER, sketch TEXT, words INTEGER, fts_rowid INTEGER);
CREATE TABLE IF NOT EXISTS tags(path TEXT, tag TEXT);
CREATE TABLE IF NOT EXISTS links(src TEXT, target TEXT, resolved TEXT);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(path UNINDEXED, title, body, tokenize='unicode61 remove_diacritics 2');
CREATE INDEX IF NOT EXISTS tags_path ON tags(path);
CREATE INDEX IF NOT EXISTS tags_tag ON tags(tag);
CREATE INDEX IF NOT EXISTS links_src ON links(src);
CREATE INDEX IF NOT EXISTS links_res ON links(resolved);
"""


def connect(db=DB):
    con = sqlite3.connect(db, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    cols = [r[1] for r in con.execute("PRAGMA table_info(notes)")]
    if cols and "fts_rowid" not in cols:  # old schema: rebuild (index is derived data)
        con.executescript("DROP TABLE IF EXISTS files; DROP TABLE IF EXISTS notes; DROP TABLE IF EXISTS tags;"
                          "DROP TABLE IF EXISTS links; DROP TABLE IF EXISTS meta; DROP TABLE IF EXISTS fts;")
    con.executescript(SCHEMA)
    return con


def walk(root=VAULT):
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in SKIP_DIRS]
        for fn in fns:
            if SKIP_FILE_RE.match(fn):
                continue
            full = os.path.join(dp, fn)
            if os.path.islink(full) or not os.path.isfile(full):
                continue
            yield os.path.relpath(full, root).replace(os.sep, "/"), full


def sha256(full):
    h = hashlib.sha256()
    with open(full, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_frontmatter(text):
    m = FM_RE.match(text)
    if not m:
        return None, text
    raw = m.group(1)
    data = None
    if yaml is not None:
        try:
            data = yaml.safe_load(raw)
        except Exception:
            data = None
    if not isinstance(data, dict):
        data = {"_raw": raw}
    return data, text[m.end():]


SKETCH_K = 64


def sketch(text):
    """Bottom-k sketch of word 3-gram hashes (for near-duplicate detection)."""
    words = re.findall(r"\w+", text.lower())
    if len(words) < 3:
        return "", len(words)
    hs = {zlib.crc32(f"{words[i]} {words[i + 1]} {words[i + 2]}".encode()) for i in range(len(words) - 2)}
    return " ".join(map(str, sorted(hs)[:SKETCH_K])), len(words)


def fm_tags(fm):
    if not fm:
        return []
    t = fm.get("tags") or fm.get("tag") or []
    if isinstance(t, str):
        t = re.split(r"[,\s]+", t)
    return [str(x).lstrip("#") for x in t if str(x).strip()]


def _drop(con, rel, keep_file=False):
    row = con.execute("SELECT fts_rowid FROM notes WHERE path=?", (rel,)).fetchone()
    if row and row[0] is not None:
        con.execute("DELETE FROM fts WHERE rowid=?", (row[0],))
    con.execute("DELETE FROM notes WHERE path=?", (rel,))
    con.execute("DELETE FROM tags WHERE path=?", (rel,))
    con.execute("DELETE FROM links WHERE src=?", (rel,))
    if not keep_file:
        con.execute("DELETE FROM files WHERE path=?", (rel,))


def update(full=False, root=VAULT, con=None):
    own = con is None
    con = con or connect()
    known = {r[0]: (r[1], r[2]) for r in con.execute("SELECT path, mtime, size FROM files")}
    seen, changed = set(), 0
    for rel, fullp in walk(root):
        seen.add(rel)
        st = os.stat(fullp)
        if not full and rel in known and known[rel] == (st.st_mtime, st.st_size):
            continue
        changed += 1
        is_md = rel.lower().endswith(MD_EXT)
        con.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?)", (rel, st.st_mtime, st.st_size, sha256(fullp), int(is_md)))
        if rel in known:
            _drop(con, rel, keep_file=True)
        if not is_md:
            continue
        with open(fullp, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        fm, body = parse_frontmatter(text)
        h1 = H1_RE.search(body)
        title = os.path.splitext(os.path.basename(rel))[0]
        clean = CODE_RE.sub(" ", body)
        tags = set(fm_tags(fm)) | {t for t in TAG_RE.findall(clean) if not t.isdigit()}
        sh, nw = sketch(clean)
        cur = con.execute("INSERT INTO fts(path,title,body) VALUES(?,?,?)", (rel, title + (" " + h1.group(1) if h1 else ""), body))
        con.execute("INSERT INTO notes VALUES(?,?,?,?,?,?,?)", (rel, title, json.dumps(fm, ensure_ascii=False, default=str) if fm else None, int(fm is not None), sh, nw, cur.lastrowid))
        con.executemany("INSERT INTO tags VALUES(?,?)", [(rel, t) for t in sorted(tags)])
        targets = [m.strip() for m in WIKI_RE.findall(clean) if m.strip()]
        targets += [m for m in MDLINK_RE.findall(clean)]
        con.executemany("INSERT INTO links(src,target) VALUES(?,?)", [(rel, t) for t in targets])
    gone = set(known) - seen
    for rel in gone:
        _drop(con, rel)
    if changed or gone:
        resolve_links(con)
    con.execute("INSERT OR REPLACE INTO meta VALUES('updated', ?)", (str(time.time()),))
    con.commit()
    if own:
        con.close()
    return {"changed": changed, "removed": len(gone), "total": len(seen)}


def _norm(s):
    return unicodedata.normalize("NFC", s).lower()


def resolve_links(con):
    paths = [r[0] for r in con.execute("SELECT path FROM files")]
    by_path = {_norm(p): p for p in paths}
    by_base = {}
    for p in paths:
        base = _norm(os.path.basename(p))
        by_base.setdefault(base, []).append(p)
        if base.endswith(".md"):
            by_base.setdefault(base[:-3], []).append(p)
    rows = con.execute("SELECT rowid, src, target FROM links").fetchall()
    for rowid, src, target in rows:
        t = target.replace("%20", " ")
        cand = None
        nt = _norm(t)
        for key in (nt, nt + ".md", _norm(os.path.normpath(os.path.join(os.path.dirname(src), t)).replace(os.sep, "/"))):
            if key in by_path:
                cand = by_path[key]
                break
            if key + ".md" in by_path:
                cand = by_path[key + ".md"]
                break
        if not cand:
            hits = by_base.get(_norm(os.path.basename(t)), [])
            if hits:
                cand = sorted(hits, key=len)[0]
        con.execute("UPDATE links SET resolved=? WHERE rowid=?", (cand, rowid))


def resolve_note(con, name):
    n = _norm(name.strip())
    for (p,) in con.execute("SELECT path FROM files"):
        if _norm(p) in (n, n + ".md"):
            return p
    hits = [p for (p,) in con.execute("SELECT path FROM files") if _norm(os.path.basename(p)) in (n, n + ".md")]
    return sorted(hits, key=len)[0] if hits else None


def fts_query(q):
    terms = re.findall(r"\w+", q, re.U)
    return " ".join('"%s"' % t.replace('"', "") for t in terms) if terms else '""'


def search(con, q, limit=20):
    rows = con.execute(
        "SELECT path, title, snippet(fts, 2, '[', ']', ' … ', 18), bm25(fts) FROM fts WHERE fts MATCH ? ORDER BY bm25(fts) LIMIT ?",
        (fts_query(q), limit)).fetchall()
    return [{"path": r[0], "title": r[1], "snippet": r[2]} for r in rows]


def backlinks(con, note):
    p = resolve_note(con, note)
    if not p:
        return {"error": f"note not found: {note}"}
    return {"note": p, "backlinks": sorted({r[0] for r in con.execute("SELECT src FROM links WHERE resolved=? AND src<>?", (p, p))})}


def links(con, note):
    p = resolve_note(con, note)
    if not p:
        return {"error": f"note not found: {note}"}
    rows = con.execute("SELECT target, resolved FROM links WHERE src=?", (p,)).fetchall()
    return {"note": p, "links": [{"target": t, "resolved": r} for t, r in rows]}


def orphans(con):
    linked = {r[0] for r in con.execute("SELECT DISTINCT resolved FROM links WHERE resolved IS NOT NULL")}
    has_out = {r[0] for r in con.execute("SELECT DISTINCT src FROM links")}
    return [p for (p,) in con.execute("SELECT path FROM notes ORDER BY path") if p not in linked and p not in has_out
            and not p.startswith("_agent/")]


def broken_links(con):
    return [{"src": s, "target": t} for s, t in con.execute("SELECT src, target FROM links WHERE resolved IS NULL ORDER BY src")]


def no_frontmatter(con):
    return [p for (p,) in con.execute("SELECT path FROM notes WHERE has_fm=0 ORDER BY path")]


def recent(con, days=7):
    cutoff = time.time() - days * 86400
    return [{"path": p, "mtime": time.strftime("%Y-%m-%d %H:%M", time.localtime(m))}
            for p, m in con.execute("SELECT path, mtime FROM files WHERE mtime>=? ORDER BY mtime DESC", (cutoff,))]


def _shingles(rel, root=None):
    try:
        with open(os.path.join(root or VAULT, rel), encoding="utf-8", errors="replace") as f:
            w = re.findall(r"\w+", CODE_RE.sub(" ", f.read()).lower())
    except OSError:
        return set()
    return {" ".join(w[i:i + 3]) for i in range(len(w) - 2)}


def duplicates(con, min_jaccard=0.6, root=None):
    exact = {}
    for p, h in con.execute("SELECT path, sha256 FROM files"):
        exact.setdefault(h, []).append(p)
    exact_groups = [sorted(v) for v in exact.values() if len(v) > 1]
    names = {}
    for (p,) in con.execute("SELECT path FROM files"):
        names.setdefault(_norm(os.path.basename(p)), []).append(p)
    same_name = [sorted(v) for v in names.values() if len(v) > 1]
    exact_set = {p for g in exact_groups for p in g}
    sk = {p: set(map(int, k.split())) for p, k, w in con.execute("SELECT path, sketch, words FROM notes WHERE words>=30") if k}
    inv = {}
    for p, hs in sk.items():
        for h in hs:
            inv.setdefault(h, []).append(p)
    shared = {}
    for ps in inv.values():
        if len(ps) > 50:  # boilerplate shingle, ignore
            continue
        for i in range(len(ps)):
            for j in range(i + 1, len(ps)):
                key = tuple(sorted((ps[i], ps[j])))
                shared[key] = shared.get(key, 0) + 1
    near = []
    for (a_, b_), n in shared.items():
        if n < 6 or (a_ in exact_set and b_ in exact_set):
            continue
        a, b = _shingles(a_, root), _shingles(b_, root)
        jac = len(a & b) / len(a | b) if a | b else 0
        if jac >= min_jaccard:
            near.append({"a": a_, "b": b_, "jaccard": round(jac, 2)})
    return {"exact": exact_groups, "same_name": same_name, "near": near}


def winnames(con, max_len=200):
    issues, lower = [], {}
    for (p,) in con.execute("SELECT path FROM files"):
        lower.setdefault(_norm(p), []).append(p)
        for part in p.split("/"):
            stem = part.split(".")[0].upper()
            bad = sorted({c for c in part if c in WIN_BAD_CHARS or ord(c) < 32})
            if bad:
                issues.append({"path": p, "issue": "bad chars " + "".join(bad)})
            if part.endswith((".", " ")):
                issues.append({"path": p, "issue": "trailing dot/space"})
            if stem in WIN_RESERVED:
                issues.append({"path": p, "issue": "reserved name " + stem})
        if len(p) > max_len:
            issues.append({"path": p, "issue": f"path length {len(p)} > {max_len}"})
    for v in lower.values():
        if len(v) > 1:
            issues.append({"path": " | ".join(v), "issue": "case-insensitive collision"})
    return issues


def stats(con):
    one = lambda q: con.execute(q).fetchone()[0]
    upd = con.execute("SELECT v FROM meta WHERE k='updated'").fetchone()
    return {"files": one("SELECT count(*) FROM files"), "notes": one("SELECT count(*) FROM notes"),
            "bytes": one("SELECT coalesce(sum(size),0) FROM files"), "links": one("SELECT count(*) FROM links"),
            "broken_links": one("SELECT count(*) FROM links WHERE resolved IS NULL"),
            "tags": one("SELECT count(DISTINCT tag) FROM tags"),
            "updated": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(upd[0]))) if upd else None}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="vault-index")
    ap.add_argument("--root", default=VAULT)
    ap.add_argument("--db", default=DB)
    sp = ap.add_subparsers(dest="cmd", required=True)
    u = sp.add_parser("update"); u.add_argument("--full", action="store_true")
    s = sp.add_parser("search"); s.add_argument("query"); s.add_argument("--limit", type=int, default=20)
    for n in ("backlinks", "links"):
        sp.add_parser(n).add_argument("note")
    for n in ("orphans", "broken-links", "no-frontmatter", "duplicates", "winnames", "stats"):
        sp.add_parser(n)
    r = sp.add_parser("recent"); r.add_argument("--days", type=int, default=7)
    a = ap.parse_args(argv)
    con = connect(a.db)
    if a.cmd != "update":
        update(root=a.root, con=con)
    out = {
        "update": lambda: update(full=a.full, root=a.root, con=con),
        "search": lambda: search(con, a.query, a.limit),
        "backlinks": lambda: backlinks(con, a.note),
        "links": lambda: links(con, a.note),
        "orphans": lambda: orphans(con),
        "broken-links": lambda: broken_links(con),
        "no-frontmatter": lambda: no_frontmatter(con),
        "recent": lambda: recent(con, a.days),
        "duplicates": lambda: duplicates(con, root=a.root),
        "winnames": lambda: winnames(con),
        "stats": lambda: stats(con),
    }[a.cmd]()
    json.dump(out, sys.stdout, ensure_ascii=False, indent=1)
    print()


if __name__ == "__main__":
    main()
