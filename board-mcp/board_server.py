"""The agentdesk MCP server in plain Python: the board for agents, without AgentDesk's own binary.

Endpoint security sometimes contains or deletes the unsigned agentdesk.exe. A contained copy keeps working, on a private
board nobody reads. This server opens the one real SQLite file with the standard library and nothing else, so discussion,
wiki, Work to Hire, search and questions keep working whatever happens to the exe.

It has the same server name, tools and answers as `agentdesk.exe mcp` (src/mcp.rs, src/tools.rs, src/db.rs, src/events.rs),
row for row, event log included. tests/test_board_server.py replays the recorded golden scenarios against it.

The tools that belong to the running app (goals, experiments, packets, permission proposals; see DELEGATED) are passed to
`agentdesk.exe ui`, but only after checking that the exe sees this same board.

  python -I board_server.py              the MCP server on stdio
  python -I board_server.py wait <id>    block until John replies on the thread, then print his reply

AGENTDESK_DATA (the board's folder), AGENTDESK_VAULT and AGENTDESK_EXE override the defaults.
"""
import json
import math
import os
import random
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOCAL = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
DATA = Path(os.environ.get("AGENTDESK_DATA") or os.path.join(LOCAL, "AgentDesk"))
EXE = Path(os.environ.get("AGENTDESK_EXE") or os.path.join(LOCAL, "AgentDeskApp", "bin", "agentdesk.exe"))

JOHN, HUMAN, AGENT = "john", "human", "agent"
CHANNELS = ("question", "discussion", "wiki", "work")
RECEIPT_KINDS = ("ack", "ack-note", "read-receipt")
QUESTION_WORDS = 500
ACK_BODY = "Acknowledged - your reply has been picked up."
# Tools that live in the app: its sessions, its packet pages, its settings writer.
DELEGATED = {"update_question", "filter_meeting_slots", "propose_permission_rule", "goal_create", "goal_approve",
             "goal_list", "goal_status", "goal_propose", "experiment_start", "experiment_done", "member_spawn", "member_done", "retire"}


class BoardError(Exception):
    """A refusal the agent reads as {"error": "..."}."""


# ---- time, JSON, the event log's ids (src/db.rs, src/events.rs)

TICK = None  # tests pin the clock: seconds after 2026-01-01, one per timestamp


def _iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def now_iso():
    global TICK
    if TICK is None:
        return _iso(time.time())
    TICK += 1
    return _iso(1767225600 + TICK - 1)


def dumps(v):
    return json.dumps(v, ensure_ascii=False)


def parse_obj(text):
    try:
        v = json.loads(text or "")
    except ValueError:
        return None
    return v if isinstance(v, dict) else None


def uuid7(hlc):
    b = bytearray((hlc >> 16).to_bytes(8, "big")[2:] + bytes(2) + random.getrandbits(64).to_bytes(8, "big"))
    b[6], b[7], b[8] = 0x70 | ((hlc >> 8) & 0x0F), hlc & 0xFF, 0x80 | (b[8] & 0x3F)
    h = b.hex()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def mentions(body):
    """@name tokens outside fenced code, '@' starting the token (so an e-mail address is not one)."""
    text, out = re.sub(r"(?s)```.*?```", "", body), []
    for i, ch in enumerate(text):
        if ch != "@" or (i and (text[i - 1].isalnum() or text[i - 1] in "_.")) or not re.match(r"[A-Za-z]", text[i + 1:i + 2]):
            continue
        name = ""
        for x in text[i + 1:]:
            if not (x.isalnum() or x in "_:#-"):
                break
            name += x
        if name not in out:
            out.append(name)
    return out


# ---- who is calling (src/identity.rs)

ANONYMOUS = {"", "agent", "ai", "anthropic", "assistant", "claude", "claude-code", "claude_code", "unknown", "none", "null"}


class Caller:
    def __init__(self, session_id=None, env_author=None, cwd=None, harness=None, pid=0):
        self.session_id, self.env_author, self.cwd, self.harness, self.pid = session_id, env_author, cwd, harness, pid

    @classmethod
    def from_env(cls):
        e = os.environ
        return cls(e.get("CLAUDE_CODE_SESSION_ID") or e.get("AGENTDESK_SESSION") or None, e.get("AGENTDESK_AUTHOR") or None,
                   os.getcwd(), "claude-code" if e.get("CLAUDECODE") else None, os.getpid())

    def resolve(self, requested):
        for name in (requested, self.env_author):
            if (name or "").strip().lower() not in ANONYMOUS:
                return name.strip()
        project = re.split(r"[/\\]", (self.cwd or "").rstrip("/\\"))[-1].strip() or "root"
        tag = "".join(c for c in (self.session_id or "") if c.isalnum())[:4].lower()
        return f"{(self.harness or '').strip() or 'agent'}:{project}" + (f"#{tag}" if tag else "")


# ---- the board (src/db.rs)

_NOT_RECEIPT = "COALESCE(json_extract(m.meta, '$.kind'), '') NOT IN ('ack', 'ack-note', 'read-receipt')"
WAITING = f"""(t.channel = 'question' AND t.status = 'open' AND (NOT (
 COALESCE((SELECT m.author_kind FROM messages m WHERE m.thread_id = t.id AND {_NOT_RECEIPT} ORDER BY m.id DESC LIMIT 1), 'human') = 'human')
 OR (COALESCE(CASE WHEN json_valid(t.meta) THEN json_extract(t.meta, '$.type') END, '') = 'packet'
 AND julianday('now') - julianday((SELECT m.ts FROM messages m WHERE m.thread_id = t.id AND {_NOT_RECEIPT}
 ORDER BY m.id DESC LIMIT 1)) > 30.0 / 1440.0)))"""
LIST_SQL = f"""SELECT t.*, COUNT(m.id) AS message_count,
 (SELECT body FROM messages WHERE thread_id=t.id ORDER BY id DESC LIMIT 1) AS last_body,
 (SELECT author FROM messages WHERE thread_id=t.id AND COALESCE(CASE WHEN json_valid(meta) THEN json_extract(meta,'$.kind') END,'')
   NOT IN ('ack','ack-note','read-receipt') ORDER BY id DESC LIMIT 1) AS last_author,
 (SELECT COALESCE(CASE WHEN a.state='posted' THEN 'picked-up' END, d.state, CASE WHEN a.message_id IS NOT NULL THEN 'pending' END, '') || '|' || h.ts
   FROM messages h LEFT JOIN acks a ON a.message_id=h.id LEFT JOIN deliveries d ON d.message_id=h.id
   WHERE h.thread_id=t.id AND h.author_kind='human' ORDER BY h.id DESC LIMIT 1) AS delivery,
 (CASE WHEN {WAITING} THEN 1 ELSE 0 END) AS waiting,
 (SELECT CASE WHEN lower(substr(ltrim(f.body,' *_#>'),1,4)) = 'done' AND substr(ltrim(f.body,' *_#>'),5,1) NOT GLOB '[A-Za-z]' THEN 'done' ELSE 'follow-up' END
   FROM messages f WHERE f.thread_id=t.id AND t.channel = 'question' AND f.author = t.opened_by AND f.author_kind <> 'human'
   AND COALESCE(CASE WHEN json_valid(f.meta) THEN json_extract(f.meta,'$.kind') END,'') NOT IN ('ack','ack-note','read-receipt')
   AND f.id > (SELECT MAX(h.id) FROM messages h WHERE h.thread_id = t.id AND h.author_kind = 'human') ORDER BY f.id DESC LIMIT 1) AS follow_up
 FROM (SELECT * FROM threads t%s ORDER BY t.updated_ts DESC, t.id DESC LIMIT :limit) t LEFT JOIN messages m ON m.thread_id = t.id
 GROUP BY t.id ORDER BY t.updated_ts DESC, t.id DESC"""
MSG_SQL = "SELECT m.*, t.subject, t.channel FROM messages m JOIN threads t ON t.id = m.thread_id "


class Board:
    def __init__(self, path):
        path = Path(path)
        if not path.is_file():  # never create one: an empty board would look like a working one
            raise BoardError(f"there is no board at {path}")
        self.path, self.depth = path, 0
        self.c = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.c.row_factory = sqlite3.Row
        self.c.execute("PRAGMA foreign_keys=ON")
        self.has_events = self.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'") is not None

    def rows(self, sql, **p):
        return [dict(r) for r in self.c.execute(sql, p).fetchall()]

    def one(self, sql, **p):
        r = self.c.execute(sql, p).fetchone()
        return None if r is None else r[0]

    def run(self, sql, **p):
        return self.c.execute(sql, p)

    def tx(self, fn):
        """One IMMEDIATE transaction; inside another it simply runs."""
        if self.depth:
            return fn()
        self.c.execute("BEGIN IMMEDIATE")
        self.depth = 1
        try:
            out = fn()
            self.c.execute("COMMIT")
            return out
        except BaseException:
            if self.c.in_transaction:
                self.c.execute("ROLLBACK")
            raise
        finally:
            self.depth = 0

    # -- the event log

    def event(self, kind, actor, actor_kind, thread_id=None, ref=None, body=None, data=None, ts=None):
        if not self.has_events:
            return
        self.run("INSERT OR IGNORE INTO event_marks (name, value) VALUES ('node', :v)", v=f"{random.getrandbits(64):016x}")
        origin = self.one("SELECT value FROM event_marks WHERE name='node'")
        seq = self.one("SELECT COALESCE(MAX(actor_seq), 0) + 1 FROM events WHERE origin=:o AND actor=:a", o=origin, a=actor)
        hlc = max(int(time.time() * 1000) << 16, (self.one("SELECT hlc FROM events ORDER BY seq DESC LIMIT 1") or 0) + 1)
        self.run("INSERT INTO events (id, ts, hlc, origin, actor, actor_kind, actor_seq, kind, thread_id, ref, body, data) "
                 "VALUES (:id,:ts,:hlc,:o,:a,:ak,:seq,:k,:t,:r,:b,:d)", id=uuid7(hlc), ts=ts or _iso(time.time()), hlc=hlc, o=origin, a=actor,
                 ak=actor_kind, seq=seq, k=kind, t=thread_id, r=ref, b=body,
                 d=None if data is None else json.dumps(data, ensure_ascii=False, separators=(",", ":")))

    def status_event(self, tid, status, actor, kind, ts):
        self.event("thread.status", actor, kind, tid, data={"status": status}, ts=ts)

    # -- writes

    def _insert_message(self, ts, tid, author, kind, body, reply_to, stored):
        mid = self.run("INSERT INTO messages (ts, thread_id, author, author_kind, body, reply_to, meta) VALUES (:ts,:t,:a,:k,:b,:r,:m)",
                       ts=ts, t=tid, a=author, k=kind, b=body, r=reply_to, m=stored).lastrowid
        data = {"message_id": mid}
        if reply_to is not None:
            data["reply_to"] = reply_to
        if "kind" in (parse_obj(stored) or {}):
            data["kind"] = parse_obj(stored)["kind"]
        self.event("msg.posted", author, kind, tid, f"message:{mid}", body, data, ts)
        return mid

    @staticmethod
    def _message_meta(meta, body):
        names = mentions(body)
        if names:
            return dumps({**(meta or {}), "mentions": names})
        return None if meta is None else dumps(meta)

    def _presence(self, author, kind):
        if kind == AGENT:
            self.run("INSERT INTO presence (author, seen_ts) VALUES (:a,:ts) ON CONFLICT(author) DO UPDATE SET seen_ts=excluded.seen_ts",
                     a=author, ts=now_iso())

    def kind_of(self, tid):
        kind = (parse_obj(self.one("SELECT meta FROM threads WHERE id=:t", t=tid)) or {}).get("type")
        if kind in ("run", "permission", "packet"):
            return kind
        try:
            return "permission" if self.one("SELECT id FROM permission_proposals WHERE thread_id=:t", t=tid) is not None else "ask"
        except sqlite3.Error:
            return "ask"

    @staticmethod
    def _check_length(channel, kind, body, question_kind):
        n = len(body.split())
        if channel == "question" and kind == AGENT and question_kind == "ask" and n > QUESTION_WORDS:
            raise BoardError(f"this question is {n} words; John asked for questions and replies in a question thread to stay under {QUESTION_WORDS}. "
                             "State the decision you need in a few sentences and put any supporting detail in a linked discussion thread or "
                             "document instead of in the question itself.")

    def check_not_settled(self, tid):
        """One question, one answer: after John's reply an agent gets one closing note."""
        t = self.rows("SELECT channel, status FROM threads WHERE id=:t", t=tid)
        if not t or t[0]["channel"] != "question" or (t[0]["status"] == "open" and self.kind_of(tid) in ("packet", "run")):
            return
        john = self.one("SELECT MAX(id) FROM messages WHERE thread_id=:t AND author_kind='human'", t=tid)
        if john is not None and self.one(
                "SELECT COUNT(*) FROM messages WHERE thread_id=:t AND id>:j AND author_kind<>'human' AND COALESCE(CASE WHEN json_valid(meta) "
                "THEN json_extract(meta,'$.kind') END,'') NOT IN ('ack','ack-note','read-receipt','phoenix','pr-request')", t=tid, j=john) >= 1:
            raise BoardError("John already answered this question and you have had your closing note: a question is one question and one answer. "
                             "If you need something else from him, ask a new question with ask_human.")

    def start_thread(self, channel, subject, by, body, meta=None, thread_id=None):
        """Post as an agent, on a new thread unless thread_id is given. Returns the thread id."""
        if channel not in CHANNELS:
            raise BoardError(f"channel must be one of {CHANNELS}, got '{channel}'")
        self._check_length(channel, AGENT, body, self.kind_of(thread_id) if thread_id is not None else (meta or {}).get("type", "ask"))

        def go():
            ts, tid = now_iso(), thread_id
            if tid is None:
                status = "open" if channel in ("question", "work") else "fyi"
                tid = self.run("INSERT INTO threads (created_ts, updated_ts, channel, subject, opened_by, status, meta) VALUES (:ts,:ts,:c,:s,:by,:st,:m)",
                               ts=ts, c=channel, s=subject, by=by, st=status, m=None if meta is None else dumps(meta)).lastrowid
                self.event("thread.created", by, AGENT, tid, data={"channel": channel, "subject": subject, "status": status}, ts=ts)
            elif self.run("UPDATE threads SET updated_ts=:ts WHERE id=:t", ts=ts, t=tid).rowcount != 1:
                raise BoardError(f"no such thread: {tid}")
            self._insert_message(ts, tid, by, AGENT, body, None, self._message_meta(meta, body))
            self._presence(by, AGENT)
            return tid
        return self.tx(go)

    def reply(self, tid, author, body, reply_to=None, meta=None, kind=AGENT):
        channel = self.one("SELECT channel FROM threads WHERE id=:t", t=tid)
        if channel is not None:
            self._check_length(channel, kind, body, self.kind_of(tid))

        def go():
            ts = now_iso()
            mid = self._insert_message(ts, tid, author, kind, body, reply_to, self._message_meta(meta, body))
            self.run("UPDATE threads SET updated_ts=:ts WHERE id=:t", ts=ts, t=tid)
            self._presence(author, kind)
            return mid
        return self.tx(go)

    def john_replies(self, tid, body):
        """Only the golden tests call this: no tool posts as John."""
        t = self.rows("SELECT channel, status FROM threads WHERE id=:t", t=tid)[0]
        mid = self.reply(tid, JOHN, body, kind=HUMAN)
        if t["channel"] == "question":
            if t["status"] == "open":
                self.run("UPDATE threads SET status='answered', updated_ts=:ts WHERE id=:t", ts=now_iso(), t=tid)
            if self.one("SELECT author_kind FROM messages WHERE thread_id=:t ORDER BY id LIMIT 1", t=tid) == AGENT:
                self.run("INSERT OR IGNORE INTO acks (message_id, thread_id, agent, state, created_ts) "
                         "SELECT :m, id, opened_by, 'pending', :ts FROM threads WHERE id=:t", m=mid, ts=now_iso(), t=tid)

    def _move_work(self, tid, agent, ts, meta, old, new):
        def go():
            moved = self.run("UPDATE threads SET status=:n, updated_ts=:ts, meta=:m WHERE id=:t AND channel='work' AND status=:o",
                             n=new, ts=ts, m=dumps(meta), t=tid, o=old).rowcount == 1
            if moved:
                self.status_event(tid, new, agent, AGENT, ts)
            return moved
        moved = self.tx(go)
        if moved:
            self._presence(agent, AGENT)
        return moved

    def _thread_meta(self, tid):
        if self.one("SELECT 1 FROM threads WHERE id=:t", t=tid) is None:
            raise BoardError(f"no such thread: {tid}")
        return parse_obj(self.one("SELECT meta FROM threads WHERE id=:t", t=tid)) or {}

    def claim(self, tid, agent):
        ts = now_iso()
        return self._move_work(tid, agent, ts, {**self._thread_meta(tid), "assignee": agent, "claimed_ts": ts}, "open", "claimed")

    def complete(self, tid, agent):
        ts, meta = now_iso(), self._thread_meta(tid)
        return meta.get("assignee") == agent and self._move_work(tid, agent, ts, {**meta, "completed_ts": ts}, "claimed", "done")

    def deliver_acks(self, who, c):
        """After every write: which session this author writes from, and the acks it owes John. Never fails the tool."""
        try:
            if c.session_id and who:
                self.run("INSERT INTO sessions(author, session_id, cwd, pid, channels, seen_ts) VALUES(:a,:s,:cwd,:pid,0,:ts) "
                         "ON CONFLICT(author) DO UPDATE SET session_id=excluded.session_id, cwd=excluded.cwd, pid=excluded.pid, "
                         "channels=excluded.channels, seen_ts=excluded.seen_ts", a=who, s=c.session_id, cwd=c.cwd, pid=c.pid, ts=now_iso())
            for row in self.rows("SELECT message_id FROM acks WHERE agent=:a AND state='pending' ORDER BY message_id", a=who):
                self.tx(lambda mid=row["message_id"]: self._ack(mid, who))
        except (sqlite3.Error, BoardError) as e:
            print(f"ack delivery failed for {who}: {e}", file=sys.stderr)

    def _ack(self, mid, who):
        ts = now_iso()
        if self.run("UPDATE acks SET state='posted', settled_ts=:ts WHERE message_id=:m AND agent=:a AND state='pending'", ts=ts, m=mid, a=who).rowcount != 1:
            return
        tid = self.one("SELECT thread_id FROM messages WHERE id=:m", m=mid)
        self.event("ack", who, AGENT, tid, f"message:{mid}", data={"state": "posted", "agent": who}, ts=ts)
        self.reply(tid, who, ACK_BODY, mid, {"kind": "ack", "ack_for": mid})

    def receipt(self, tid, who, body):
        """One read receipt per agent and thread, and only where someone else has written something."""
        if not any(r["author"] != who and (parse_obj(r["meta"]) or {}).get("kind") not in RECEIPT_KINDS
                   for r in self.rows("SELECT author, meta FROM messages WHERE thread_id=:t", t=tid)):
            return
        ts = now_iso()

        def go():
            if self.run("INSERT OR IGNORE INTO receipts (agent, thread_id, created_ts) VALUES (:a,:t,:ts)", a=who, t=tid, ts=ts).rowcount == 1:
                mid = self._insert_message(ts, tid, who, AGENT, body, None, dumps({"kind": "read-receipt"}))
                self.run("UPDATE receipts SET message_id=:m WHERE agent=:a AND thread_id=:t", m=mid, a=who, t=tid)
        try:
            self.tx(go)
        except sqlite3.Error as e:
            print(f"read receipt failed for {who} on #{tid}: {e}", file=sys.stderr)

    # -- reads

    def thread(self, tid):
        t = self.rows(f"SELECT t.*, (CASE WHEN {WAITING} THEN 1 ELSE 0 END) AS waiting FROM threads t WHERE id=:t", t=tid)
        if not t:
            raise BoardError(f"no such thread: {tid}")
        return {"thread": t[0], "messages": self.rows("SELECT * FROM messages WHERE thread_id=:t ORDER BY id", t=tid)}

    def threads(self, channel, status, limit, include_archived=True):
        where = [w for w, on in (("t.channel = :channel", channel), ("t.status = :status", status),
                                 ("t.status <> 'archived'", not include_archived and status != "archived")) if on]
        return self.rows(LIST_SQL % (" WHERE " + " AND ".join(where) if where else ""), channel=channel, status=status, limit=limit)

    def search(self, query, limit):
        """Full text plus substring, because hostnames tokenise badly. A query FTS cannot parse is a miss."""
        try:
            found = self.rows("SELECT m.*, t.subject, t.channel FROM messages_fts f JOIN messages m ON m.id = f.rowid JOIN threads t ON t.id = m.thread_id "
                              "WHERE messages_fts MATCH :q ORDER BY m.id DESC LIMIT :n", q=query, n=limit)
        except sqlite3.Error:
            found = []
        seen = {r["id"] for r in found}
        found += [r for r in self.rows(MSG_SQL + "WHERE m.body LIKE :q OR t.subject LIKE :q ORDER BY m.id DESC LIMIT :n", q=f"%{query}%", n=limit)
                  if r["id"] not in seen]
        return found[:limit]


# ---- the memory vault: BM25 over the notes (src/vault_search.rs), and the wiki mirror (python/agentdesk/vault.py)

STOP = set("the and for are was with that this from has have not but you its into can will then than also been all any our out use used when what "
           "how why who does did which there their they them these those your his her she him is of to in on at by as it be or an if so we do no up".split())
BODY_CHARS = 20000  # one huge note must not flood the caller's context


def vault_dir():
    if os.environ.get("AGENTDESK_VAULT"):
        return Path(os.environ["AGENTDESK_VAULT"])
    try:
        set_dir = json.loads((DATA / "settings.json").read_text(encoding="utf-8")).get("vault_dir")
    except (OSError, ValueError, AttributeError):
        set_dir = None
    return Path(set_dir) if set_dir else DATA / "vault"


def _stem(t):
    return t[:-1] if len(t) > 3 and t.endswith("s") and not t.endswith(("ss", "us", "is")) else t


def _tokens(s):
    return [_stem(w) for w in re.findall(r"[^\W_]+", s.lower()) if len(w) >= 2 and w not in STOP]


def _split_note(text):
    """The frontmatter lines, the body, and how many lines come before the body."""
    lines = text.lstrip("\ufeff").splitlines()
    if lines and lines[0].strip() == "---":
        for i, line in enumerate(lines[1:], 1):
            if line.strip() == "---":
                return lines[1:i], lines[i + 1:], i + 1
    return [], lines, 0


def _parse_note(rel, text, mtime, size):
    fm, body, _ = _split_note(text)
    keys, last = {}, None
    for line in fm:
        if line.lstrip().startswith("-") and last in ("tags", "tag"):
            keys[last] += " " + line.lstrip().lstrip("-")
        elif ":" in line:
            last, value = line.split(":", 1)
            last = last.strip().lower()
            keys.setdefault(last, value.strip())
    clean = {k: v.strip().strip("\"'") for k, v in keys.items()}
    name = rel.rsplit("/", 1)[-1].removesuffix(".md")
    title = clean.get("title") or next((ln[2:].strip() for ln in body if ln.startswith("# ")), name)
    summary = clean.get("summary") or clean.get("description") or ""
    tf = {}
    for part, weight in ((title, 5), (name, 5), (clean.get("tags", "") + " " + clean.get("tag", ""), 3), (summary, 3), ("\n".join(body), 1)):
        for t in _tokens(part):
            tf[t] = tf.get(t, 0) + weight
    links = {re.split(r"[|#]", x)[0].rsplit("/", 1)[-1].strip().removesuffix(".md").lower() for x in re.findall(r"\[\[(.*?)\]\]", text)}
    return {"p": rel, "m": mtime, "s": size, "t": title, "y": clean.get("type") or "note", "u": summary, "l": sorted(links - {""}),
            "n": sum(tf.values()), "f": tf}


_notes = {}  # path -> parsed note, kept for the life of the process


def _load_notes(vault):
    """Every note, re-read only when its time or size changed. The app's own index file is a warm start; it is never written here."""
    if not _notes:
        try:
            cached = json.loads((DATA / "vault_index.json").read_text(encoding="utf-8"))
            if cached.get("version") == 1 and cached.get("root") == str(vault):
                _notes.update((d["p"], d) for d in cached["docs"])
        except (OSError, ValueError, KeyError, AttributeError):
            pass
    out = []
    for folder, dirs, files in os.walk(vault):
        dirs[:] = [d for d in dirs if not d.startswith(".") and not (Path(folder) == Path(vault) and d in ("_meta", "log"))]
        for f in files:
            if f.endswith(".md"):
                path = Path(folder) / f
                rel = path.relative_to(vault).as_posix()
                try:
                    st = path.stat()
                    d = _notes.get(rel)
                    if d is None or (d["m"], d["s"]) != (st.st_mtime_ns, st.st_size):
                        d = _notes[rel] = _parse_note(rel, path.read_text(encoding="utf-8", errors="replace"), st.st_mtime_ns, st.st_size)
                    out.append(d)
                except OSError:
                    continue
    return out


def _read_note(vault, d):
    try:
        return (Path(vault) / d["p"]).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _snippet(text, d, terms):
    _, body, offset = _split_note(text)
    counts = [len(set(terms) & set(_tokens(ln))) for ln in body]
    if counts and max(counts) > 0:
        at = counts.index(max(counts))
    elif d["u"]:
        return d["u"][:240], [1, 1]
    else:
        at = next((i for i, ln in enumerate(body) if ln.strip()), 0)
    near = [(offset + i + 1, body[i].strip()) for i in range(at, min(at + 3, len(body))) if body[i].strip()]
    return " ".join(x for _, x in near)[:240], [offset + at + 1, near[-1][0] if near else offset + at + 1]


def search_vault(query, k=8, full=0):
    vault = vault_dir()
    if not vault.is_dir():
        return {"error": f"there is no vault at {vault}"}
    docs = _load_notes(vault)
    terms = list(dict.fromkeys(_tokens(query) or [_stem(w) for w in re.findall(r"[^\W_]+", query.lower())]))
    if not docs or not terms:
        return {"hits": [], "mode": "keyword"}
    avg = max(sum(d["n"] for d in docs) / len(docs), 1.0)
    idf = {}
    for t in terms:
        df = sum(t in d["f"] for d in docs)
        idf[t] = math.log(1 + (len(docs) - df + 0.5) / (df + 0.5))
    score = {}
    for i, d in enumerate(docs):
        norm = 1.2 * (0.25 + 0.75 * d["n"] / avg)
        hit = [t for t in terms if t in d["f"]]
        if hit:
            score[i] = sum(idf[t] * d["f"][t] * 2.2 / (d["f"][t] + norm) for t in hit) * (0.4 + 0.6 * len(hit) / len(terms))

    def best():
        return sorted(score, key=lambda i: (-score[i], docs[i]["p"]))
    # An identifier or the whole phrase, found as written, is strong evidence: the tokeniser split it.
    q = query.strip().lower()
    phrases = {w for w in q.split() if len(w) >= 4 and not w.isalnum()} | ({q} if len(q.split()) > 1 else set())
    for i in best()[:40] if phrases else []:
        text = _read_note(vault, docs[i]).lower()
        score[i] += sum(0.5 * sum(idf.get(t, 0) for t in _tokens(p)) for p in phrases if p in text)
    # One hop: a note linked to a strong match gets a little of its score.
    names, near = {}, {}
    for i, d in enumerate(docs):
        names.setdefault(d["p"].rsplit("/", 1)[-1].removesuffix(".md").lower(), []).append(i)
    for i, d in enumerate(docs):
        for j in (j for name in d["l"] for j in names.get(name, ()) if j != i):
            near.setdefault(i, []).append(j)
            near.setdefault(j, []).append(i)
    base = dict(score)
    for i in base:
        score[i] += 0.15 * max((base.get(j, 0) for j in near.get(i, ())), default=0)
    order = best()[:max(k, 0)]
    inline = full if full >= 0 else max(len(order) + full, 0)
    hits = []
    for n, i in enumerate(order):
        d, text = docs[i], _read_note(vault, docs[i])
        snip, lines = _snippet(text, d, terms)
        hits.append({"path": d["p"], "title": d["t"], "score": round(score[i] / score[order[0]], 4), "type": d["y"],
                     "summary": d["u"] or "(no summary)", "snippet": snip, "lines": lines})
        if n < inline:
            body = text.strip()
            hits[-1]["body"] = body if len(body) <= BODY_CHARS else body[:BODY_CHARS] + f"\n\n[cut: {len(body)} characters in all; read {vault / d['p']}]"
    return {"hits": hits, "mode": "keyword"}


def mirror_thread(board, tid):
    """A new wiki post into the vault, through the app's own module and its Memory Protocol checks."""
    half = next((p for p in (HERE / "python", HERE.parent / "python") if (p / "agentdesk" / "vault.py").is_file()), None)
    if half is None:
        return {"thread_id": tid, "status": "error", "reason": "the vault module (python/agentdesk) is not next to this server"}
    try:
        os.environ["AGENTDESK_DATA"], os.environ["AGENTDESK_VAULT"] = str(DATA), str(vault_dir())
        if str(half) not in sys.path:
            sys.path.insert(0, str(half))
        from agentdesk import vault
        return vault.mirror_thread(board.c, tid)
    except Exception as e:  # the post is already on the board: a mirror problem is reported, never raised
        return {"thread_id": tid, "status": "error", "reason": f"{type(e).__name__}: {e}"}


# ---- the tools (src/tools.rs)

def need(a, key):
    v = a.get(key)
    if v is None:
        raise BoardError(f"missing required argument: {key}")
    return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)


def need_int(a, key):
    v = a.get(key)
    if isinstance(v, str) and re.fullmatch(r"[+-]?\d+", v):
        return int(v)
    if isinstance(v, int) and not isinstance(v, bool):
        return v
    raise BoardError(f"missing or non-integer argument: {key}")


def opt(a, key):
    return a.get(key) if isinstance(a.get(key), str) else None


def opt_int(a, key, default=None):
    v = a.get(key)
    return v if isinstance(v, int) and not isinstance(v, bool) else default


def opt_bool(a, key, default):
    return a.get(key) if isinstance(a.get(key), bool) else default


def post_message(b, c, a):
    channel = need(a, "channel")
    if channel not in CHANNELS:
        raise BoardError(f"channel must be one of {list(CHANNELS)}, got '{channel}'")
    subject, body, who, tid = need(a, "subject"), need(a, "body"), c.resolve(opt(a, "author")), opt_int(a, "thread_id")
    if tid is not None:
        b.check_not_settled(tid)
    new = b.start_thread(channel, subject, who, body, None, tid)
    b.deliver_acks(who, c)
    out = {"ok": True, "thread_id": new}
    if channel == "wiki" and tid is None:
        out["vault"] = mirror_thread(b, new)
    return out


def wait_command(tid):
    return f'"{sys.executable}" -I "{Path(__file__).resolve()}" wait {tid}'


def has_script(body):
    """A non-empty fenced block in a shell John can run (tui::runner::extract_blocks)."""
    shells = {"powershell", "pwsh", "ps1", "ps", "bash", "zsh", "sh", "shell", "console", "cmd", "bat", "batch"}
    return any(m[1].strip().lower() in shells and m[2].strip() for m in re.finditer(r"(?ms)^[ \t]*```([^\n]*)\n(.*?)^[ \t]*```", body))


def ask_human(b, c, a):
    subject, body, who = need(a, "subject"), need(a, "body"), c.resolve(opt(a, "author"))
    meta = {k: v for k, v in (a.get("meta") if isinstance(a.get("meta"), dict) else {}).items() if k != "kind"}
    kind = meta.get("type", "ask")
    if kind == "packet":
        return delegate(b, "ask_human", {**a, "author": who})
    if kind == "permission":
        raise BoardError("a permission question is made by propose_permission_rule, which also records the rule John approves or rejects. Call that instead.")
    if kind not in ("ask", "run"):
        raise BoardError(f"meta.type must be one of ask, run, packet (permission has its own tool: propose_permission_rule), got {json.dumps(kind)}. "
                         "Call question_help for what each kind is.")
    if kind == "ask":
        meta.pop("type", None)
        if "?" not in body:
            raise BoardError("a question has to ask something: John answers questions, he does not read updates. Say what you need decided and end it "
                             "with the question (it must contain a '?'). If it is only news, post it to discussion instead.")
        then = ("It exits the moment John answers, which wakes you with his reply. Then carry on with other work or end your turn; do not poll.")
    else:
        if not has_script(body):
            raise BoardError("a run question needs the script in the body, in a fenced ```powershell, ```bash, ```sh or ```cmd block: John sees it in full "
                             "and runs it from the reader.")
        then = "John runs the script from the reader; it exits when he replies, usually with the output. Check the result yourself."
    tid = b.start_thread("question", subject, who, body, meta)
    b.deliver_acks(who, c)
    out = {"ok": True, "thread_id": tid, "wake_on_reply": {"command": wait_command(tid), "run_in_background": True},
           "next": "Start wake_on_reply.command now with Bash run_in_background=true. " + then}
    if kind == "run":
        out["type"] = kind
    return out


def read_thread(b, c, a):
    tid, who = need_int(a, "thread_id"), c.resolve(opt(a, "author"))
    data = b.thread(tid)
    b.receipt(tid, who, f"{who} picked this thread up.")
    return data


def answer_thread(b, c, a):
    tid, body, who = need_int(a, "thread_id"), need(a, "body"), c.resolve(opt(a, "author"))
    b.thread(tid)
    b.check_not_settled(tid)
    mid = b.reply(tid, who, body)
    b.deliver_acks(who, c)
    return {"ok": True, "thread_id": tid, "message_id": mid}


def open_questions(b, c, a):
    sql = ("SELECT id AS thread_id, subject, opened_by, created_ts, updated_ts FROM threads WHERE channel='question' AND status IN ('open', 'archived')"
           if opt_bool(a, "include_archived", False) else "SELECT * FROM open_questions")  # the app keeps the rule in this view
    out = {"open_questions": b.rows(sql + " ORDER BY updated_ts DESC")}
    if opt(a, "author"):
        out["torch_due"] = bool(b.one("SELECT torch_due FROM handoffs WHERE name=:n", n=c.resolve(opt(a, "author"))))
    return out


def pass_the_torch(b, c, a):
    handoff, who, ts = need(a, "handoff"), c.resolve(opt(a, "author")), now_iso()
    b.run("INSERT INTO handoffs (name, body, path, updated_ts, updated_by, torch_due) VALUES (:n, :b, NULL, :ts, :n, 0) ON CONFLICT(name) DO UPDATE SET "
          "body=excluded.body, path=excluded.path, updated_ts=excluded.updated_ts, updated_by=excluded.updated_by, torch_due=0", n=who, b=handoff, ts=ts)
    note, meta = f"**Handoff recorded** ({ts}).\n\n{handoff}", {"kind": "handoff"}
    bio = b.one("SELECT id FROM threads WHERE channel='discussion' AND subject=:s ORDER BY id LIMIT 1", s=f"bio: {who}")
    if bio is None:
        bio = b.start_thread("discussion", f"bio: {who}", who, note, meta)
    else:
        b.reply(bio, who, note, None, meta)
    b.deliver_acks(who, c)
    if os.environ.get("AGENTDESK_IDENTITY") and c.env_author and c.session_id:  # a session the app runs: it restarts from this message
        b.run("UPDATE identities SET phoenix_msg=(SELECT MAX(id) FROM messages WHERE thread_id=:t AND author=:a) "
              "WHERE name=:n AND claude_session_id=:s AND state='running'", t=bio, a=who, n=c.env_author, s=c.session_id)
    return {"ok": True, "name": who, "updated_ts": ts, "path": None, "bio_thread_id": bio}


def post_work(b, c, a):
    subject, body, claim, every, model = need(a, "subject"), need(a, "body"), opt(a, "claim") or "auto", opt(a, "every"), opt(a, "model")
    if opt(a, "claim") == "" or claim not in ("auto", "anyone"):
        raise BoardError(f"claim must be one of ['auto', 'anyone'], got '{opt(a, 'claim')}'")
    priority = opt_int(a, "priority", 2)
    if not 0 <= priority <= 4:
        raise BoardError(f"priority is 0 (urgent) to 4 (whenever), got {priority}")
    if model is not None and model not in ("haiku", "sonnet", "opus"):
        raise BoardError(f"model is haiku, sonnet or opus, got '{model}'")
    after = [p for p in re.split(r"[, ]", opt(a, "after") or "") if p]
    if not all(re.fullmatch(r"[+-]?\d+", p) for p in after):
        raise BoardError(f"after is work item ids separated by commas, got '{opt(a, 'after')}'")
    if every is not None and not re.fullmatch(r"\d{1,2}:\d{2}|\d+(\.\d+)?h?|\d+m", every.strip()):
        raise BoardError(f"every is HH:MM (daily, local time) or minutes like 30 or 2h, got '{every}'")
    meta = {"claim": claim}
    for key, value, on in (("recur", (every or "").strip(), every is not None), ("priority", priority, priority != 2), ("model", model, model is not None),
                           ("eager", True, opt_bool(a, "eager", False)), ("triage", True, opt_bool(a, "triage", False)), ("after", [int(p) for p in after], after)):
        if on:
            meta[key] = value
    who = c.resolve(opt(a, "author"))
    tid = b.start_thread("work", subject, who, body, meta)
    b.deliver_acks(who, c)
    return {"ok": True, "thread_id": tid, "claim": claim}


def claim_work(b, c, a):
    tid, who = need_int(a, "thread_id"), c.resolve(opt(a, "author"))
    claimed = b.claim(tid, who)
    b.deliver_acks(who, c)
    if claimed:
        b.receipt(tid, who, f"{who} took this work item.")
    return {"ok": True, "claimed": claimed}


def complete_work(b, c, a):
    tid, note, who = need_int(a, "thread_id"), need(a, "note"), c.resolve(opt(a, "author"))
    completed = b.complete(tid, who)
    if completed:
        b.reply(tid, who, note)
    b.deliver_acks(who, c)
    return {"ok": True, "thread_id": tid, "completed": completed}


def request_merge(b, c, a):
    given, who = need(a, "pr_url"), c.resolve(opt(a, "author"))
    m = re.match(r"(?i)^https?://(?:www\.)?github\.com/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/pull/(\d+)(?:[/?#].*)?$", given.strip())
    if not m:
        raise BoardError(f"not a GitHub pull request URL: '{given}' (expected https://github.com/<owner>/<repo>/pull/<number>)")
    repo, number, note, tid = f"{m[1]}/{m[2]}", int(m[3]), opt(a, "note"), opt_int(a, "thread_id")
    url = f"https://github.com/{repo}/pull/{number}"
    title = ((note or "").strip().splitlines() or [url])[0][:200]
    created = b.run("INSERT OR IGNORE INTO pull_requests (url, repo, number, title, requested_by, requested_ts, thread_id, state, source) "
                    "VALUES (:url,:repo,:n,:title,:by,:ts,:t,'open','agent-registered')",
                    url=url, repo=repo, n=number, title=title, by=who, ts=now_iso(), t=tid).rowcount > 0
    pr_id = b.one("SELECT id FROM pull_requests WHERE url=:u", u=url)
    if tid is not None and created:
        b.reply(tid, who, f"Asking John to merge {repo}#{number}: {url}" + (f"\n\n{note}" if note else ""), None, {"kind": "pr-request"})
    b.deliver_acks(who, c)
    return {"ok": True, "pr_id": pr_id, "url": url, "repo": repo, "number": number, "created": created}


def list_mentions(b, c, a):
    return {"mentions": b.rows("SELECT m.*, t.subject, t.channel FROM messages m JOIN threads t ON t.id = m.thread_id, json_each(m.meta, '$.mentions') je "
                               "WHERE m.meta IS NOT NULL AND json_valid(m.meta) AND json_extract(m.meta, '$.mentions') IS NOT NULL "
                               "AND lower(je.value) = lower(:n) ORDER BY m.id DESC LIMIT :l", n=c.resolve(opt(a, "name")), l=opt_int(a, "limit", 50))}


TOOLS = {
    "formatting_help": lambda b, c, a: (HERE / "formatting_help.md").read_text(encoding="utf-8").rstrip("\n"),
    "question_help": lambda b, c, a: (HERE / "question_help.md").read_text(encoding="utf-8").rstrip("\n"),
    "post_message": post_message, "ask_human": ask_human, "read_thread": read_thread, "answer_thread": answer_thread,
    "open_questions": open_questions, "pass_the_torch": pass_the_torch, "post_work": post_work, "claim_work": claim_work,
    "complete_work": complete_work, "request_merge": request_merge, "list_mentions": list_mentions,
    "list_threads": lambda b, c, a: {"threads": b.threads(opt(a, "channel"), opt(a, "status"), opt_int(a, "limit", 50), opt_bool(a, "include_archived", True))},
    "list_work": lambda b, c, a: {"work": b.threads("work", opt(a, "status"), opt_int(a, "limit", 100))},
    "search_messages": lambda b, c, a: {"results": b.search(need(a, "query"), opt_int(a, "limit", 20))},
    "recent_messages": lambda b, c, a: {"messages": b.rows(MSG_SQL + "ORDER BY m.id DESC LIMIT :n", n=opt_int(a, "limit", 30))},
    "search_vault": lambda b, c, a: search_vault(need(a, "query"), opt_int(a, "k", 8), opt_int(a, "full", 0)),
}


# ---- the app's own tools

def run_exe(tool, args):
    try:
        r = subprocess.run([str(EXE), "ui", tool, json.dumps(args)], stdin=subprocess.DEVNULL, capture_output=True, timeout=120,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired) as e:
        raise BoardError(f"{tool} needs the AgentDesk app, and {EXE} did not run ({type(e).__name__}). Discussion, wiki, work, search and plain "
                         "questions still work here.")
    text = r.stdout.decode("utf-8", "replace").strip()
    try:
        return json.loads(text)
    except ValueError:
        if text:
            return text
        raise BoardError(f"{tool}: the AgentDesk app gave no answer: {r.stderr.decode('utf-8', 'replace').strip()[:300]}")


def delegate(b, tool, args):
    """Ask the exe, once it has shown it sees this board: a contained one answers from a private copy and reports success."""
    low = b.one("SELECT COALESCE(MAX(id), 0) FROM messages")
    seen = run_exe("recent_messages", {"limit": 1})
    newest = max((m["id"] for m in (seen.get("messages") or [])), default=0) if isinstance(seen, dict) else -1
    if not low <= newest <= b.one("SELECT COALESCE(MAX(id), 0) FROM messages"):
        raise BoardError(f"{tool} was not run: agentdesk.exe is on a different board (its newest message is {newest}, this board's is {low}). Endpoint "
                         "security has probably contained it, so whatever it writes reaches nobody. Tell John; do not retry through the exe.")
    return run_exe(tool, args)


def call(b, c, tool, args):
    """One tool call. Always text: a failure is {"error": "..."}, as the agents expect."""
    try:
        out = delegate(b, tool, args) if tool in DELEGATED else TOOLS[tool](b, c, args)
    except BoardError as e:
        out = {"error": str(e)}
    except sqlite3.Error as e:
        out = {"error": f"database error: {e}"}
    except Exception as e:  # one bad call must not end the session's server
        out = {"error": f"{type(e).__name__}: {e}"}
    return out if isinstance(out, str) else json.dumps(out, indent=2, ensure_ascii=False)


# ---- MCP on stdio (src/mcp.rs), and `wait` (src/hooks.rs)

def tool_texts():
    return json.loads((HERE / "tools.json").read_text(encoding="utf-8"))


def handle(state, msg):
    """The reply to one message, or None for a notification."""
    if not isinstance(msg, dict) or not isinstance(msg.get("method"), str):
        bad = isinstance(msg, dict) and "id" in msg and "result" not in msg and "error" not in msg
        return {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32600, "message": "invalid request"}} if bad else None
    if msg.get("id") is None:
        return None
    method, params = msg["method"], msg.get("params") or {}

    def fail(code, text):
        return {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": code, "message": text}}
    if method == "initialize":
        asked = params.get("protocolVersion")
        result = {"protocolVersion": asked if asked in ("2024-11-05", "2025-03-26", "2025-06-18") else "2025-06-18", "capabilities": {"tools": {}},
                  "serverInfo": {"name": "agentdesk", "version": "python-1"}, "instructions": state["texts"]["instructions"]}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [{k: t[k] for k in ("name", "description", "inputSchema")} for t in state["texts"]["tools"]]}
    elif method == "tools/call":
        name, args = params.get("name"), params.get("arguments")
        if not isinstance(name, str):
            return fail(-32602, "tools/call needs a tool name")
        if name not in TOOLS and name not in DELEGATED:
            return fail(-32602, f"unknown tool: {name}")
        try:
            state["board"] = state.get("board") or Board(DATA / "agentdesk.db")
            text = call(state["board"], state["caller"], name, args if isinstance(args, dict) else {})
        except (BoardError, sqlite3.Error) as e:
            text = json.dumps({"error": str(e)}, indent=2)
        result = {"content": [{"type": "text", "text": text}]}
    else:
        return fail(-32601, f"method not found: {method}")
    return {"jsonrpc": "2.0", "id": msg["id"], "result": result}


def serve():
    state = {"texts": tool_texts(), "caller": Caller.from_env()}
    for line in sys.stdin.buffer:
        if not line.strip():
            continue
        try:
            reply = handle(state, json.loads(line))
        except ValueError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        if reply is not None:
            sys.stdout.buffer.write(json.dumps(reply, ensure_ascii=False).encode("utf-8", "replace") + b"\n")
            sys.stdout.buffer.flush()


def wait(b, tid, hours=12.0, every=2.0):
    after, until = b.one("SELECT COALESCE(MAX(id),0) FROM messages WHERE thread_id=:t", t=tid), time.monotonic() + hours * 3600
    while time.monotonic() < until:
        hit = b.rows("SELECT m.id, m.body, t.subject FROM messages m JOIN threads t ON t.id=m.thread_id "
                     "WHERE m.thread_id=:t AND m.id>:a AND m.author_kind='human' ORDER BY m.id LIMIT 1", t=tid, a=after)
        if hit:
            mid, ts = hit[0]["id"], now_iso()

            def go():
                b.run("INSERT OR REPLACE INTO deliveries(message_id, method, state, detail, ts) VALUES(:m, 'watcher', 'woke', NULL, :ts)", m=mid, ts=ts)
                b.event("delivery", "agentdesk", "system", tid, f"message:{mid}", data={"method": "watcher", "state": "woke"}, ts=ts)
            b.tx(go)
            return (f"[AgentDesk board] John replied on thread #{tid} ({hit[0]['subject']}):\n\n{hit[0]['body']}\n\n"
                    f"Read the thread (read_thread {tid}) for context, act on it, and answer on that thread.")
        time.sleep(every)
    return f"[AgentDesk board] no reply on #{tid} after {hours:g}h; check open_questions later."


if __name__ == "__main__":
    if sys.argv[1:2] == ["wait"] and len(sys.argv) == 3 and sys.argv[2].isdigit():
        sys.stdout.buffer.write((wait(Board(DATA / "agentdesk.db"), int(sys.argv[2])) + "\n").encode("utf-8", "replace"))
    elif len(sys.argv) == 1:
        serve()
    else:
        sys.exit(__doc__)
