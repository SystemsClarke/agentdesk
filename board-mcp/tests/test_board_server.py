"""board_server.py against throwaway boards: `python board-mcp/tests/test_board_server.py`.

The golden scenarios are the ones src/parity.rs replays: the recorded answers and final table rows of the original server,
from testdata/golden. Nothing outside a temp folder is read or written, and the real agentdesk.exe is never started.
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
GOLDEN = REPO / "testdata" / "golden"
TMP = Path(tempfile.mkdtemp(prefix="board-mcp-"))
os.environ.update(AGENTDESK_DATA=str(TMP / "data"), AGENTDESK_VAULT=str(TMP / "vault"), AGENTDESK_EXE=str(TMP / "no-such.exe"))
for name in ("AGENTDESK_IDENTITY", "AGENTDESK_AUTHOR"):
    os.environ.pop(name, None)
sys.path.insert(0, str(HERE.parent))
import board_server as s  # noqa: E402
import sync_texts  # noqa: E402

TABLES = ("threads", "messages", "presence", "acks", "receipts", "pull_requests", "work_events", "handoffs", "sessions", "deliveries")
WHO = {
    "alpha": s.Caller("a1b2c3d4-0000", None, r"C:\parity\proj-alpha", "claude-code", 4242),
    "beta": s.Caller("Be-7a-99", None, r"C:\parity\proj-beta", "claude-code", 4242),
    "crew": s.Caller("c0ffee", "builder", r"C:\parity\crew", "claude-code", 4242),
    "bare": s.Caller(None, None, r"C:\parity\proj-bare", None, 4242),
}


def words(n):
    return " ".join(["word"] * n)


def ask(n):
    return words(n - 1) + " ok?"


FOUND = ("Found it on build-01.vispero.local, see @builder and @claude-code:proj-beta#be7a, not user@example.com.\n```\n@echo off\n```")
SCENARIOS = {
    "PostReadReplyAndReceipts": [
        ("formatting_help", "alpha", {}),
        ("post_message", "alpha", {"channel": "chat", "subject": "x", "body": "y"}),
        ("post_message", "alpha", {"channel": "discussion", "subject": "Findings", "body": FOUND}),
        ("post_message", "beta", {"channel": "discussion", "subject": "", "body": "Thanks, on it.", "author": "claude", "thread_id": 5}),
        ("post_message", "alpha", {"channel": "discussion", "subject": "", "body": "?", "thread_id": 999}),
        ("post_message", "alpha", {"channel": "wiki", "subject": "Trap: flag X is off", "body": "Because."}),
        ("post_message", "alpha", {"channel": "wiki", "subject": "FAIL note", "body": "Boom."}),
        ("post_message", "alpha", {"channel": "wiki", "subject": "", "body": "More.", "thread_id": 6}),
        ("read_thread", "beta", {"thread_id": 5}),
        ("read_thread", "beta", {"thread_id": 5}),
        ("read_thread", "alpha", {"thread_id": 6}),
        ("read_thread", "alpha", {"thread_id": 999}),
        ("read_thread", "alpha", {"thread_id": 3}),
        ("answer_thread", "crew", {"thread_id": 5, "body": "Builder here."}),
        ("answer_thread", "bare", {"thread_id": 999, "body": "?"}),
        ("recent_messages", "alpha", {"limit": 5}),
        ("recent_messages", "alpha", {}),
    ],
    "QuestionsWaitingAndAcks": [
        ("open_questions", "alpha", {}),
        ("ask_human", "alpha", {"subject": "Restart?", "body": "Can I restart @builder's host? Ünïcode ✓",
                                "meta": {"kind": "sneaky", "priority": 2, "ratio": 1.5, "whole": 1, "tags": ["a", "ü"], "mentions": ["x"]}}),
        ("ask_human", "beta", {"subject": "Too long", "body": ask(501)}),
        ("ask_human", "beta", {"subject": "Just fits", "body": ask(500)}),
        ("ask_human", "beta", {"subject": "Just news", "body": "Build 12 finished green."}),
        ("open_questions", "alpha", {}),
        ("open_questions", "alpha", {"include_archived": True}),
        ("list_threads", "alpha", {"channel": "question", "include_archived": False}),
        ("list_threads", "alpha", {"status": "answered"}),
        ("list_threads", "alpha", {"limit": 3}),
        ("john", 5, "Yes, go ahead."),
        ("open_questions", "alpha", {}),
        ("list_threads", "alpha", {"channel": "question"}),
        ("read_thread", "alpha", {"thread_id": 5}),
        ("answer_thread", "alpha", {"thread_id": 5, "body": "Done, restarted."}),
        ("open_questions", "alpha", {}),
        ("answer_thread", "alpha", {"thread_id": 5, "body": "One more thing."}),
        ("list_threads", "alpha", {"channel": "question"}),
        ("answer_thread", "alpha", {"thread_id": 6, "body": words(501)}),
        ("post_message", "alpha", {"channel": "discussion", "subject": "", "body": words(501), "thread_id": 6}),
        ("john", 6, "No."),
        ("open_questions", "beta", {}),
    ],
    "WorkQueue": [
        ("post_work", "alpha", {"subject": "x", "body": "y", "claim": "mine"}),
        ("post_work", "alpha", {"subject": "Build it", "body": "Please build."}),
        ("list_work", "alpha", {}),
        ("list_work", "alpha", {"status": "open"}),
        ("claim_work", "beta", {"thread_id": 5}),
        ("claim_work", "crew", {"thread_id": 5}),
        ("claim_work", "crew", {"thread_id": 4}),
        ("complete_work", "crew", {"thread_id": 5, "note": "Not mine."}),
        ("complete_work", "beta", {"thread_id": 5, "note": "Built."}),
        ("complete_work", "beta", {"thread_id": 5, "note": "Again."}),
        ("claim_work", "beta", {"thread_id": 999}),
        ("complete_work", "beta", {"thread_id": 999, "note": "?"}),
        ("list_work", "alpha", {"status": "done"}),
        ("read_thread", "alpha", {"thread_id": 5}),
    ],
    "RequestMerge": [
        ("request_merge", "alpha", {"pr_url": "https://gitlab.com/x/y/merge_requests/1"}),
        ("request_merge", "alpha", {"pr_url": " https://www.GitHub.com/palencharj/agentdesk/pull/007/files ", "thread_id": 1,
                                    "note": "  Fix the thing\nDetails here."}),
        ("request_merge", "beta", {"pr_url": "https://github.com/palencharj/agentdesk/pull/7", "thread_id": 1, "note": "dupe"}),
        ("request_merge", "alpha", {"pr_url": "http://github.com/a/b/pull/9?diff=split"}),
        ("request_merge", "alpha", {"pr_url": "https://github.com/a/b/pull/11", "thread_id": 999}),
        ("read_thread", "beta", {"thread_id": 1}),
        ("recent_messages", "alpha", {"limit": 3}),
    ],
    "RequestMergeBlankNoteFallsBackToUrl": [
        ("request_merge", "alpha", {"pr_url": "https://github.com/a/b/pull/10", "thread_id": 1, "note": "   "}),
    ],
    "TorchAndMentions": [
        ("open_questions", "crew", {"author": "builder"}),
        ("open_questions", "alpha", {"author": "claude"}),
        ("pass_the_torch", "crew", {"handoff": "Owns X. Next: Y."}),
        ("open_questions", "crew", {"author": "builder"}),
        ("pass_the_torch", "alpha", {"handoff": "Mid-way through Z."}),
        ("list_threads", "alpha", {"channel": "discussion"}),
        ("post_message", "alpha", {"channel": "discussion", "subject": "ping", "body": "ping @claude-code:proj-beta#be7a and @Builder"}),
        ("list_mentions", "alpha", {"name": "builder"}),
        ("list_mentions", "alpha", {"name": "BUILDER", "limit": 1}),
        ("list_mentions", "beta", {}),
    ],
    "Search": [
        ("post_message", "alpha", {"channel": "discussion", "subject": "Deploy log", "body": "deploy step one"}),
        ("post_message", "beta", {"channel": "discussion", "subject": "", "body": "deploy step two, then builder", "thread_id": 5}),
        ("search_messages", "alpha", {"query": "deploy"}),
        ("search_messages", "alpha", {"query": "deploy", "limit": 2}),
        ("search_messages", "alpha", {"query": "build-01.vispero"}),
        ("search_messages", "alpha", {"query": '"unbalanced'}),
        ("search_messages", "alpha", {"query": "builder", "limit": 1}),
        ("search_messages", "alpha", {"query": "o", "limit": -1}),
        ("search_messages", "alpha", {"query": "nothingmatches"}),
        # the recording's three search_vault steps ran against a fake vault; test_vault covers the real search
    ],
}


def board(name):
    folder = TMP / name
    folder.mkdir()
    shutil.copy(GOLDEN / "seed.db", folder / "agentdesk.db")
    return s.Board(folder / "agentdesk.db")


def fake_mirror(b, tid):
    subject = b.one("SELECT subject FROM threads WHERE id=:t", t=tid)
    if "FAIL" in subject:
        return {"thread_id": tid, "status": "error", "reason": f"RuntimeError('vault down: {subject}')"}
    return {"thread_id": tid, "status": "mirrored", "note": f"notes/{subject}.md", "reasons": []}


def pretty(v):
    return json.dumps(v, indent=1, ensure_ascii=False)  # key order counts too


def test_golden():
    real = s.mirror_thread, s.wait_command
    s.mirror_thread, s.wait_command = fake_mirror, lambda tid: f"wait {tid}"
    try:
        for name, steps in SCENARIOS.items():
            golden, b, s.TICK = json.loads((GOLDEN / f"{name}.json").read_text(encoding="utf-8")), board(name), 1000
            for i, (op, who, args) in enumerate(steps):
                if op == "john":
                    b.john_replies(who, args)
                    continue
                got = s.call(b, WHO[who], op, args)
                if op != "formatting_help":  # its text was changed on purpose since the recording
                    assert pretty(json.loads(got)) == pretty(golden["steps"][i]), f"{name} step {i} {op}\n{pretty(golden['steps'][i])}\n--- got\n{got}"
            for t in TABLES:
                rows = b.rows(f"SELECT * FROM {t} ORDER BY rowid")
                assert pretty(rows) == pretty(golden["tables"][t]), f"{name}: table {t}\n{pretty(golden['tables'][t])}\n--- got\n{pretty(rows)}"
    finally:
        s.TICK = None
        s.mirror_thread, s.wait_command = real


def test_texts_match_the_app():
    for name, text in zip(sync_texts.NAMES, sync_texts.texts()):
        assert (HERE.parent / name).read_text(encoding="utf-8") == text, f"{name} is stale: run board-mcp/sync_texts.py"
    names = {t["name"] for t in s.tool_texts()["tools"]}
    assert names == set(s.TOOLS) | s.DELEGATED, names ^ (set(s.TOOLS) | s.DELEGATED)


def test_no_board_is_an_error_not_a_new_file():
    state = {"texts": s.tool_texts(), "caller": WHO["alpha"]}
    r = s.handle(state, {"id": 1, "method": "tools/call", "params": {"name": "recent_messages"}})
    assert "there is no board" in r["result"]["content"][0]["text"] and not (TMP / "data" / "agentdesk.db").exists()


def test_exe_tools_check_the_board_first():
    b, real, ran = board("delegate"), s.run_exe, []
    assert "still work here" in s.call(b, WHO["alpha"], "goal_list", {})  # no exe at all
    newest = b.one("SELECT MAX(id) FROM messages")

    def exe(seen):
        def run(tool, args):
            ran.append(tool)
            return {"messages": [{"id": seen}]} if tool == "recent_messages" else {"goals": []}
        return run
    try:
        for seen, ok in ((newest, True), (newest - 1, False), (newest + 50, False)):
            ran.clear()
            s.run_exe = exe(seen)
            out = s.call(b, WHO["alpha"], "goal_list", {})
            assert (json.loads(out) == {"goals": []}) is ok and ("goal_list" in ran) is ok, (seen, out)
            assert ok or "different board" in out
    finally:
        s.run_exe = real


def test_vault():
    s._notes.clear()
    os.environ["AGENTDESK_VAULT"] = str(REPO / "testdata" / "vault")
    try:
        def paths(q):
            return [h["path"] for h in s.search_vault(q, 10)["hits"]]
        assert paths("docker agent")[0] == "notes/gocd-agent-docker.md" and "notes/docker-cleanup.md" in paths("docker agent")
        assert paths("kubernetes")[:2] == ["notes/cluster-ops.md", "notes/random-journal.md"]
        assert paths("build-01.example.local")[0] == "notes/host-layout.md"
        assert paths("sync")[0] == "notes/obsidian-sync.md"
        assert paths("sync").index("notes/vault-conflicts.md") < paths("sync").index("notes/backup-rotation.md")
        h = s.search_vault("build-01.example.local", 5, 1)["hits"]
        assert (h[0]["title"], h[0]["type"], h[0]["summary"], h[0]["score"], h[0]["lines"][0]) == ("Host layout", "reference", "where the agents run", 1.0, 7)
        assert "build-01.example.local runs the agents" in h[0]["snippet"] and "body" in h[0] and "body" not in h[1]
        assert s.search_vault("quetzalcoatl")["hits"] == []
    finally:
        os.environ["AGENTDESK_VAULT"] = str(TMP / "vault")


def test_over_stdio_with_events_and_wait():
    """The server as Claude Code runs it, on a board with an event log; two writers at once; `wait` wakes on John's reply."""
    data = TMP / "data"
    data.mkdir()
    shutil.copy(GOLDEN / "seed.db", data / "agentdesk.db")
    con = sqlite3.connect(data / "agentdesk.db")
    con.executescript("""PRAGMA journal_mode=WAL;
        CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, ts TEXT NOT NULL, hlc INTEGER NOT NULL,
          origin TEXT NOT NULL, actor TEXT NOT NULL, actor_kind TEXT NOT NULL, actor_seq INTEGER NOT NULL, kind TEXT NOT NULL, thread_id INTEGER,
          ref TEXT, body TEXT, data TEXT, UNIQUE(origin, actor, actor_seq));
        CREATE TABLE event_marks (name TEXT PRIMARY KEY, value TEXT NOT NULL);""")
    env = {**os.environ, "CLAUDE_CODE_SESSION_ID": "feedbeef", "CLAUDECODE": "1"}
    cmd = [sys.executable, "-I", str(HERE.parent / "board_server.py")]

    def rpc(*calls):
        lines = [{"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}, {"method": "notifications/initialized"}]
        lines += [{"jsonrpc": "2.0", "id": i, "method": m, "params": p} for i, (m, p) in enumerate(calls, 1)]
        r = subprocess.run(cmd, input="\n".join(json.dumps(x) for x in lines).encode(), env=env, capture_output=True, timeout=60)
        assert r.returncode == 0 and not r.stderr, r.stderr.decode()
        return [json.loads(x) for x in r.stdout.splitlines()][1:]

    def post(n):
        return "tools/call", {"name": "post_message", "arguments": {"channel": "discussion", "subject": f"S{n}", "body": f"héllo ✓ {n}", "author": f"w{n}"}}
    listed, bad, posted, asked = rpc(("tools/list", {}), ("tools/call", {"name": "nope"}), post(0),
                                     ("tools/call", {"name": "ask_human", "arguments": {"subject": "Go?", "body": "May I go?"}}))
    assert len(listed["result"]["tools"]) == len(s.TOOLS) + len(s.DELEGATED) and bad["error"]["code"] == -32602
    assert json.loads(posted["result"]["content"][0]["text"])["ok"]
    tid = json.loads(asked["result"]["content"][0]["text"])["thread_id"]
    threads = [threading.Thread(target=rpc, args=[post(n)] * 20) for n in (1, 2, 3)]
    waiter = subprocess.Popen(cmd + ["wait", str(tid)], env=env, stdout=subprocess.PIPE)
    [t.start() for t in threads]
    [t.join() for t in threads]
    s.Board(data / "agentdesk.db").john_replies(tid, "Yes ✓")
    try:
        out = waiter.communicate(timeout=15)[0].decode()
    finally:
        waiter.kill()
    assert "Yes ✓" in out, out
    q = con.execute
    assert q("SELECT COUNT(*) FROM messages WHERE body LIKE 'héllo%'").fetchone()[0] == 61
    assert q("SELECT COUNT(*) FROM events WHERE kind='msg.posted' AND actor LIKE 'w%'").fetchone()[0] == 61
    hlc = [r[0] for r in q("SELECT hlc FROM events ORDER BY seq")]
    assert hlc == sorted(set(hlc)) and q("SELECT COUNT(DISTINCT origin) FROM events").fetchone()[0] == 1
    assert q("SELECT method, state FROM deliveries ORDER BY rowid DESC").fetchone() == ("watcher", "woke")
    assert q("PRAGMA integrity_check").fetchone()[0] == "ok"
    con.close()


if __name__ == "__main__":
    failed = 0
    for name, fn in [(n, f) for n, f in globals().items() if n.startswith("test_")]:
        t = time.time()
        try:
            fn()
            print(f"ok    {name} ({time.time() - t:.1f}s)")
        except Exception as e:
            failed += 1
            print(f"FAIL  {name}: {type(e).__name__}: {str(e)[:3000]}")
    shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(1 if failed else 0)
