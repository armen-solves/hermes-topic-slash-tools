"""Self-check for topic-slash-tools v0.2.6 without mutating live chats."""
from __future__ import annotations

import asyncio
import contextlib
import email.message
import importlib.util
import io
import json
import pathlib
import re
import sqlite3
import sys
import tempfile
import threading
import types
import urllib.error
import urllib.request
import urllib.response
from types import SimpleNamespace


# Minimal stub for hermes_constants before importing __init__.py
hc = types.ModuleType("hermes_constants")
hc.get_hermes_home = lambda: str(pathlib.Path.home() / ".hermes")
sys.modules["hermes_constants"] = hc

repo_dir = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("topic_slash_tools_mod", repo_dir / "__init__.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


# 1. _send_push: real Hermes pairing.json path, protect(), custom HERMES_HOME + profiles/work, fail-safe
with tempfile.TemporaryDirectory() as td:
    root = pathlib.Path(td)
    profile_home = root / "profiles" / "work"
    profile_home.mkdir(parents=True)

    # Missing pairing.json -> soft error string
    assert mod._send_push(profile_home, "local-1", "Title", "Body") == "push pairing.json not found"

    # Corrupt pairing.json -> soft error string, never raises
    pdir = root / "plugin-data" / "hermes-mobile-push"
    pdir.mkdir(parents=True)
    (pdir / "pairing.json").write_text("{bad-json", encoding="utf-8")
    err = mod._send_push(profile_home, "local-1", "Title", "Body")
    assert err and err.startswith("push error:"), err

    # Valid pairing.json, missing privacy.py -> soft error string, never raises
    (pdir / "pairing.json").write_text(
        json.dumps({"relay_url": "https://relay.example.test", "install_key": "k-123"}),
        encoding="utf-8",
    )
    err = mod._send_push(profile_home, "local-1", "Title", "Body")
    assert err and err.startswith("push error:"), err

    # Install stub privacy.py implementing protect(payload, install_key)
    priv_dir = root / "plugins" / "hermes-mobile-app-connector" / "push"
    priv_dir.mkdir(parents=True)
    (priv_dir / "privacy.py").write_text(
        "def protect(payload, install_key):\n"
        "    return {'v': 1, 'sealed_for': install_key, 'inner': payload}\n",
        encoding="utf-8",
    )

    sent = {}

    class _Resp:
        status = 200

        def read(self):
            return b'{"ok":true}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _fake_urlopen(req, timeout=15):
        sent["url"] = req.full_url
        sent["auth"] = req.get_header("Authorization")
        sent["body"] = json.loads(req.data.decode("utf-8"))
        return _Resp()

    orig_open = mod._NO_REDIRECT_OPENER.open
    mod._NO_REDIRECT_OPENER.open = _fake_urlopen
    try:
        err = mod._send_push(profile_home, "local-1", "My Topic", "Hello phone")
        assert err is None, err
        assert sent["url"] == "https://relay.example.test/notify"
        assert sent["auth"] == "Bearer k-123"
        assert sent["body"]["sealed_for"] == "k-123"
        assert sent["body"]["inner"]["hermes"]["profile"] == "work"
        assert sent["body"]["inner"]["thread_id"] == "local-1"
    finally:
        mod._NO_REDIRECT_OPENER.open = orig_open

    # Redirect check: _NO_REDIRECT_OPENER refuses 301/302/303/307/308 without forwarding Authorization
    for redir_code in (301, 302, 303, 307, 308):
        handlers_for_code = [type(h).__name__ for h in mod._NO_REDIRECT_OPENER.handle_error["http"].get(redir_code, [])]
        assert handlers_for_code == ["_NoRedirectHandler"], (redir_code, handlers_for_code)

    redir_cfg = {"code": 302, "location": None}
    stub_hits = []

    class _StubHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            stub_hits.append((req.get_method(), req.full_url, req.get_header("Authorization")))
            hdrs = email.message.Message()
            if redir_cfg["location"] is not None:
                hdrs["Location"] = redir_cfg["location"]
            fp = io.BytesIO(b"")
            resp = urllib.response.addinfourl(fp, hdrs, req.full_url, redir_cfg["code"])
            resp.msg = "Found"
            return resp

    test_opener = urllib.request.build_opener(_StubHTTPSHandler(), mod._NoRedirectHandler())
    redirect_cases = [
        (code, "https://other.example.test/capture")
        for code in (301, 302, 303, 307, 308)
    ] + [
        (302, None),
        (302, "http://[::1"),
    ]
    for code, location in redirect_cases:
        redir_cfg["code"] = code
        redir_cfg["location"] = location
        stub_hits.clear()
        req = urllib.request.Request(
            "https://relay.example.test/notify",
            data=b"{}",
            headers={"Authorization": "Bearer TOKEN-test", "Content-Type": "application/json"},
            method="POST",
        )
        raised = None
        raised_msg = ""
        fp_closed = None
        try:
            resp = test_opener.open(req, timeout=5)
            resp.close()
        except urllib.error.HTTPError as exc:
            raised = exc.code
            raised_msg = exc.msg
            exc.close()
            fp_closed = exc.fp.closed if exc.fp is not None else None
        assert raised == code, (code, location, raised)
        assert raised_msg.startswith("redirect blocked:"), (code, location, raised_msg)
        assert fp_closed is True, (code, location, fp_closed)
        assert len(stub_hits) == 1 and stub_hits[0][1] == "https://relay.example.test/notify", stub_hits

        # Also exercise the live _NO_REDIRECT_OPENER error dispatch directly
        hdrs = email.message.Message()
        if location is not None:
            hdrs["Location"] = location
        direct_fp = io.BytesIO(b"")
        try:
            mod._NO_REDIRECT_OPENER.error("http", req, direct_fp, code, "Found", hdrs)
            raise AssertionError("opener.error did not raise HTTPError")
        except urllib.error.HTTPError as exc:
            assert exc.code == code and exc.msg.startswith("redirect blocked:")
            exc.close()
            assert direct_fp.closed is True

    try:
        mod._NoRedirectHandler().redirect_request(
            urllib.request.Request("https://relay.example.test/notify"),
            None, 302, "Found", {}, "https://other.example.test/capture",
        )
        raise AssertionError("redirect_request did not raise HTTPError")
    except urllib.error.HTTPError as exc:
        assert exc.code == 302 and exc.msg.startswith("redirect blocked:")
        exc.close()


# 2. _owner_subject delegates to gateway.owner_identity.host_owner_subject
gw = types.ModuleType("gateway")
gw_owner = types.ModuleType("gateway.owner_identity")
gw_owner.host_owner_subject = lambda: "sid:S-1-5-21-test"
sys.modules["gateway"] = gw
sys.modules["gateway.owner_identity"] = gw_owner
assert mod._owner_subject() == "sid:S-1-5-21-test"


# 3. SQLite read-only URI handles special characters (# and %) in HERMES_HOME
with tempfile.TemporaryDirectory(prefix="hermes#50%test_") as td_uri:
    uri_home = pathlib.Path(td_uri)
    db_path = uri_home / "state.db"
    with contextlib.closing(sqlite3.connect(db_path)) as con:
        con.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT)")
        con.execute("INSERT INTO messages (id, session_id, role, content) VALUES (7, 'local-u1', 'assistant', 'Final answer')")
        con.commit()
    assert mod._last_assistant_id(uri_home, "local-u1") == 7
    assert mod._latest_assistant_reply(uri_home, "local-u1", 0) == (7, "Final answer")
    assert mod._latest_assistant_reply(uri_home, "local-u1", 7) == (0, "")

# 3b. _last_assistant_id fails closed (None) on locked or invalid database file, and returns 0 when missing
with tempfile.TemporaryDirectory() as td_lock:
    lock_home = pathlib.Path(td_lock)
    lock_db = lock_home / "state.db"
    with contextlib.closing(sqlite3.connect(lock_db)) as con:
        con.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT)")
        con.execute("INSERT INTO messages (id, session_id, role, content) VALUES (42, 'local-existing', 'assistant', 'OLD STALE ANSWER')")
        con.commit()
    with contextlib.closing(sqlite3.connect(lock_db, isolation_level=None, timeout=5)) as locker:
        locker.execute("BEGIN EXCLUSIVE")
        try:
            assert mod._last_assistant_id(lock_home, "local-existing") is None
        finally:
            locker.execute("ROLLBACK")

with tempfile.TemporaryDirectory() as td_bad:
    bad_home = pathlib.Path(td_bad)
    (bad_home / "state.db").write_bytes(b"not a valid sqlite database")
    assert mod._last_assistant_id(bad_home, "local-existing") is None

with tempfile.TemporaryDirectory() as td_empty:
    empty_home = pathlib.Path(td_empty)
    assert mod._last_assistant_id(empty_home, "local-new") == 0


# 4. Owner-loop tests: _create_chat_row, _is_session_idle (queued vs idle + fail-closed), _handle_run_slash
owner_loop = asyncio.new_event_loop()
loop_tid_holder = {}
ready_evt = threading.Event()


def _run_owner_loop():
    asyncio.set_event_loop(owner_loop)
    loop_tid_holder["tid"] = threading.get_ident()
    ready_evt.set()
    owner_loop.run_forever()


loop_thread = threading.Thread(target=_run_owner_loop, daemon=True)
loop_thread.start()
ready_evt.wait(timeout=5)
owner_tid = loop_tid_holder["tid"]

try:
    pending_state = {"rows": [{"status": "queued"}], "raise": False}
    trace = {}
    scope_homes = []
    appended = []
    titles = []
    wakes = []
    seen_actors = []
    exec_return = {"value": {"type": "reply", "text": "ok"}}

    class _FakePlatform(str):
        LOCAL = "local"

    gw_cfg = types.ModuleType("gateway.config")
    gw_cfg.Platform = _FakePlatform

    gw_auto = types.ModuleType("gateway.session_automation")

    async def _admit_route_wake(runner, adapter, source, text, kind, meta):
        return True

    gw_auto.admit_route_wake = _admit_route_wake

    class _FakeAuthority:
        profile_id = "default"
        epoch = 3
        persistence = "stub-persistence"
        sessions = {}
        runner = SimpleNamespace(_adapter_for_source=lambda s: object())

        def _pending_rows(self, ref):
            trace["pending_tid"] = threading.get_ident()
            if pending_state["raise"]:
                raise RuntimeError("boom")
            return list(pending_state["rows"])

    authority = _FakeAuthority()

    gw_auth = types.ModuleType("gateway.session_authorities")
    gw_auth.owner_scope = lambda auth: contextlib.nullcontext()

    gw_contract = types.ModuleType("gateway.session_contract")
    gw_contract.SessionActor = lambda subj, pid, caps, src: SimpleNamespace(
        subject=subj, profile_id=pid, caps=caps, source=src
    )
    gw_contract.SessionRef = lambda pid, sid: SimpleNamespace(profile_id=pid, session_id=sid)

    gw_cron = types.ModuleType("gateway.session_cron")
    gw_cron.owner_for_home = lambda home: (authority, owner_loop)

    gw_local = types.ModuleType("gateway.session_local")

    def _stage(auth, actor, params):
        trace["stage_tid"] = threading.get_ident()
        trace["create_subject"] = actor.subject
        return {"session_id": "local-created1"}

    def _commit(store, *, epoch, receipt):
        trace["commit_tid"] = threading.get_ident()

    gw_local.stage_local_session = _stage
    gw_local.commit_local_session = _commit

    gw_rec = types.ModuleType("gateway.session_local_recovery")

    def _restore(auth, sid):
        trace["restore_tid"] = threading.get_ident()
        return SimpleNamespace(session_id=sid)

    gw_rec.restore_local_session = _restore
    gw_rec.local_adapter_map = lambda auth: {"local": object()}

    gw_pers = types.ModuleType("gateway.session_persistence")
    gw_pers.authority_persistence = lambda auth: auth.persistence

    gw_cmds = types.ModuleType("gateway.session_commands")

    async def _exec_cmd(conn, ref, cmd_obj, dispatch=True):
        seen_actors.append((cmd_obj["name"], conn.actor.caps, conn.actor.subject, ref.session_id))
        return exec_return["value"]

    gw_cmds.execute_command = _exec_cmd

    pers_msg = types.ModuleType("persistence.conversation.messages")
    pers_msg.NewMessage = lambda **kw: SimpleNamespace(**kw)

    class _FakeStore:
        def __init__(self):
            self.sessions = SimpleNamespace(
                get=lambda sid: SimpleNamespace(id=sid, title="Old Title"),
                set_title=lambda sid, t: titles.append((sid, t)),
            )
            self.messages = SimpleNamespace(
                append=lambda sid, msg: appended.append((sid, msg.role, msg.content)),
            )

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    pers_asm = types.ModuleType("persistence_assembly")
    pers_asm.profile_scope = lambda profile=None, *, home=None: (scope_homes.append(home) or home)
    pers_asm.open_persistence = lambda scope: _FakeStore()

    sys.modules.update({
        "gateway.config": gw_cfg,
        "gateway.session_authorities": gw_auth,
        "gateway.session_automation": gw_auto,
        "gateway.session_contract": gw_contract,
        "gateway.session_cron": gw_cron,
        "gateway.session_local": gw_local,
        "gateway.session_local_recovery": gw_rec,
        "gateway.session_persistence": gw_pers,
        "gateway.session_commands": gw_cmds,
        "persistence": types.ModuleType("persistence"),
        "persistence.conversation": types.ModuleType("persistence.conversation"),
        "persistence.conversation.messages": pers_msg,
        "persistence_assembly": pers_asm,
    })

    # 4a. _create_chat_row runs stage & restore on owner loop, commit off-loop, uses _owner_subject and home=home
    custom_home = pathlib.Path("/tmp/fake-slash-home")
    sid, err = mod._create_chat_row(custom_home, "Side Task", note_body="Plain note")
    assert err is None and sid == "local-created1", (sid, err)
    assert trace["stage_tid"] == owner_tid
    assert trace["restore_tid"] == owner_tid
    assert trace["commit_tid"] != owner_tid
    assert trace["create_subject"] == "sid:S-1-5-21-test"
    assert scope_homes[-1] == custom_home
    assert appended[-1] == ("local-created1", "assistant", "Plain note")
    assert titles[-1] == ("local-created1", "Side Task")

    # 4b. _is_session_idle runs on owner loop, treats queued rows as busy, idle when empty, fails closed on error
    assert mod._is_session_idle(custom_home, "local-created1", owner_loop) is False
    assert trace["pending_tid"] == owner_tid
    pending_state["rows"] = []
    assert mod._is_session_idle(custom_home, "local-created1", owner_loop) is True
    pending_state["raise"] = True
    assert mod._is_session_idle(custom_home, "local-created1", owner_loop) is False
    pending_state["raise"] = False

    # 4c. _handle_run_slash: blocked commands, deny capability, skill/send directives
    orig_wake = mod._wake_chat
    orig_is_skill = mod._is_live_skill_command

    async def _fake_wake(home, chat_id, text):
        wakes.append((chat_id, text))
        return None

    mod._wake_chat = _fake_wake
    mod._is_live_skill_command = lambda home, cmd: cmd == "my-live-skill"
    try:
        # Blocked command
        r_blk = mod._handle_run_slash({"command": "approve"}, session_id="local-caller")
        assert "error" in r_blk and "blocked" in r_blk["error"]

        # Unknown command
        r_unk = mod._handle_run_slash({"command": "nonexistent"}, session_id="local-caller")
        assert "error" in r_unk and "allowed" in r_unk

        # Non-deny allowed built-in: no session:approve
        exec_return["value"] = {"type": "reply", "text": "healthy"}
        r_stat = mod._handle_run_slash({"command": "status"}, session_id="local-caller")
        assert r_stat["ok"] is True and r_stat["kind"] == "builtin"
        assert "session:approve" not in seen_actors[-1][1]
        assert seen_actors[-1][2] == "sid:S-1-5-21-test"

        # deny: grants session:approve
        r_deny = mod._handle_run_slash({"command": "deny"}, session_id="local-caller")
        assert r_deny["ok"] is True
        assert "session:approve" in seen_actors[-1][1]

        # type="send" (e.g. /plan) submits turn into target chat
        wakes.clear()
        exec_return["value"] = {"type": "send", "message": "Draft a step-by-step plan."}
        r_plan = mod._handle_run_slash({"command": "plan", "session_id": "local-other"}, session_id="local-caller")
        assert r_plan["ok"] is True and r_plan["submitted"] is True and r_plan["submit_error"] is None
        assert wakes == [("local-other", "Draft a step-by-step plan.")]

        # type="skill" targeting ANOTHER chat submits turn via _wake_chat
        wakes.clear()
        exec_return["value"] = {"type": "skill", "name": "my-live-skill", "message": "Follow skill instructions."}
        r_sk_other = mod._handle_run_slash({"command": "my-live-skill", "session_id": "local-other"}, session_id="local-caller")
        assert r_sk_other["ok"] is True and r_sk_other["kind"] == "skill" and r_sk_other["submitted"] is True
        assert wakes == [("local-other", "Follow skill instructions.")]

        # type="skill" on SAME active chat does NOT call _wake_chat; returns inline
        wakes.clear()
        r_sk_same = mod._handle_run_slash({"command": "my-live-skill"}, session_id="local-caller")
        assert r_sk_same["ok"] is True and r_sk_same["kind"] == "skill" and r_sk_same["submitted"] is False
        assert "inline" in r_sk_same["note"]
        assert r_sk_same["result"]["message"] == "Follow skill instructions."
        assert wakes == []

        # M1: type="skill" targeting another chat with session_id=None or "" still submits via _wake_chat
        wakes.clear()
        r_sk_none = mod._handle_run_slash({"command": "my-live-skill", "session_id": "local-other"}, session_id=None)
        assert r_sk_none["ok"] is True and r_sk_none["kind"] == "skill"
        assert r_sk_none["submitted"] is True and r_sk_none["submit_error"] is None
        assert wakes == [("local-other", "Follow skill instructions.")]

        wakes.clear()
        r_sk_empty = mod._handle_run_slash({"command": "my-live-skill", "session_id": "local-other"}, session_id="")
        assert r_sk_empty["ok"] is True and r_sk_empty["submitted"] is True
        assert wakes == [("local-other", "Follow skill instructions.")]

        wakes.clear()
        r_sk_same_explicit = mod._handle_run_slash({"command": "my-live-skill", "session_id": "local-caller"}, session_id="local-caller")
        assert r_sk_same_explicit["submitted"] is False
        assert wakes == []
    finally:
        mod._wake_chat = orig_wake
        mod._is_live_skill_command = orig_is_skill

    # 4d. H2: exception safety & zero bogus phone push on failed wake / authority refusal / db error
    class _ReceiptRefused(ValueError):
        pass

    push_calls = []
    orig_send_push = mod._send_push
    orig_get_home = mod.get_hermes_home
    orig_restore = gw_rec.restore_local_session
    orig_stage = gw_local.stage_local_session
    orig_open_pers = pers_asm.open_persistence

    def _spy_push(*a, **kw):
        push_calls.append((a, kw))
        return None

    mod._send_push = _spy_push
    mod.get_hermes_home = lambda: str(custom_home)
    try:
        # H2a: nonexistent session_id + wake_ai=True, notify=True -> clean wake_error, zero push
        def _refuse_nonexistent(auth, sid):
            if sid == "local-nonexistent":
                raise _ReceiptRefused("storage_unavailable")
            return orig_restore(auth, sid)

        gw_rec.restore_local_session = _refuse_nonexistent
        push_calls.clear()
        r_h2a = mod._handle_open_topic_chat(
            {"session_id": "local-nonexistent", "prompt": "Check inbox", "wake_ai": True, "notify": True},
            session_id="local-caller",
        )
        assert r_h2a["ok"] is False, r_h2a
        assert "storage_unavailable" in r_h2a["wake_error"], r_h2a
        assert r_h2a["report_back"] is False, r_h2a
        assert r_h2a["push_error"] is None, r_h2a
        assert push_calls == [], push_calls
        gw_rec.restore_local_session = orig_restore

        # H2b: new chat created + wake refused + notify=True -> zero push (prompt was never written)
        async def _refused_wake(home, chat_id, text):
            return f"local chat {chat_id}: wake refused"

        mod._wake_chat = _refused_wake
        push_calls.clear()
        r_h2b = mod._handle_open_topic_chat(
            {"title": "Refused Task", "prompt": "Do work", "wake_ai": True, "notify": True},
            session_id="local-caller",
        )
        assert r_h2b["ok"] is False, r_h2b
        assert r_h2b["wake_error"] == "local chat local-created1: wake refused", r_h2b
        assert push_calls == [], push_calls
        mod._wake_chat = orig_wake

        # H2c: wake_ai=False, notify=True success still sends push after note is saved
        push_calls.clear()
        r_h2c = mod._handle_open_topic_chat(
            {"session_id": "local-existing", "prompt": "Saved note", "wake_ai": False, "notify": True},
            session_id="local-caller",
        )
        assert r_h2c["ok"] is True, r_h2c
        assert len(push_calls) == 1, push_calls

        # H2d: _create_chat_row & _append_assistant_note exception safety -> error dict, zero push
        push_calls.clear()
        gw_local.stage_local_session = lambda auth, actor, params: (_ for _ in ()).throw(_ReceiptRefused("storage_unavailable"))
        r_h2d_create = mod._handle_open_topic_chat({"title": "X", "prompt": "Y"}, session_id="local-caller")
        assert "error" in r_h2d_create and "storage_unavailable" in r_h2d_create["error"], r_h2d_create
        assert push_calls == [], push_calls
        gw_local.stage_local_session = orig_stage

        push_calls.clear()
        pers_asm.open_persistence = lambda scope: (_ for _ in ()).throw(RuntimeError("db error"))
        r_h2d_append = mod._handle_open_topic_chat(
            {"session_id": "local-existing", "prompt": "Y", "wake_ai": False},
            session_id="local-caller",
        )
        assert "error" in r_h2d_append and "db error" in r_h2d_append["error"], r_h2d_append
        assert push_calls == [], push_calls
        pers_asm.open_persistence = orig_open_pers

        # 4f. v0.2.6 show_header toggle (default False, string "false", True) for wake_text and report_back
        captured_wakes = []
        captured_rb = []
        orig_spawn_rb = mod._spawn_report_back

        async def _capture_wake(home, chat_id, text):
            captured_wakes.append((chat_id, text))
            return None

        mod._wake_chat = _capture_wake
        mod._spawn_report_back = lambda home, t_sid, p_sid, ttl, after_id, lp, timeout_s=300, show_header=False: captured_rb.append(
            (t_sid, p_sid, ttl, show_header)
        )
        try:
            # Default show_header=False on create
            r_clean_new = mod._handle_open_topic_chat(
                {"title": "Clean Chat", "prompt": "You are an elite engineer."},
                session_id="local-caller",
            )
            assert r_clean_new["ok"] is True and r_clean_new["show_header"] is False
            assert captured_wakes[-1] == ("local-created1", "You are an elite engineer.")
            assert captured_rb[-1] == ("local-created1", "local-caller", "Clean Chat", False)

            # Explicit string "false" on continue
            r_clean_cont = mod._handle_open_topic_chat(
                {"session_id": "local-existing", "prompt": "Next step only.", "show_header": "false"},
                session_id="local-caller",
            )
            assert r_clean_cont["ok"] is True and r_clean_cont["show_header"] is False
            assert captured_wakes[-1] == ("local-existing", "Next step only.")
            assert captured_rb[-1][3] is False

            # Explicit show_header=True on create
            r_hdr_new = mod._handle_open_topic_chat(
                {"title": "Audit Chat", "prompt": "Check logs.", "show_header": True},
                session_id="local-caller",
            )
            assert r_hdr_new["ok"] is True and r_hdr_new["show_header"] is True
            assert captured_wakes[-1][1].startswith('[New topic chat "Audit Chat" (from local-caller) -- delegated task from main agent, not the user.]\n\nCheck logs.')
            assert captured_rb[-1] == ("local-created1", "local-caller", "Audit Chat", True)

            # Explicit show_header=True on continue
            r_hdr_cont = mod._handle_open_topic_chat(
                {"session_id": "local-existing", "prompt": "Continue work.", "show_header": "true"},
                session_id="local-caller",
            )
            assert r_hdr_cont["ok"] is True and r_hdr_cont["show_header"] is True
            assert captured_wakes[-1][1].startswith("[Continued topic chat (from local-caller) -- delegated task from main agent, not the user.]\n\nContinue work.")
            assert captured_rb[-1][3] is True

            # Empty strings and NaN fall back to defaults
            r_defaults = mod._handle_open_topic_chat(
                {"session_id": "local-existing", "prompt": "hi", "wake_ai": "", "notify": "", "report_back": "", "show_header": float("nan")},
                session_id="local-caller",
            )
            assert r_defaults["ok"] is True
            assert r_defaults["wake_ai"] is True
            assert r_defaults["report_back"] is True
            assert r_defaults["show_header"] is False
            assert captured_rb[-1][3] is False

            # String "false" / "0" disable wake_ai and notify
            push_calls.clear()
            r_str_no_wake = mod._handle_open_topic_chat(
                {"session_id": "local-existing", "prompt": "Quiet note", "wake_ai": "false", "notify": "0"},
                session_id="local-caller",
            )
            assert r_str_no_wake["ok"] is True and r_str_no_wake["wake_ai"] is False
            assert push_calls == [], push_calls

            # notify="" with wake_ai=False falls back to default True (sends push)
            push_calls.clear()
            r_empty_notify = mod._handle_open_topic_chat(
                {"session_id": "local-existing", "prompt": "Alert note", "wake_ai": False, "notify": ""},
                session_id="local-caller",
            )
            assert r_empty_notify["ok"] is True and r_empty_notify["wake_ai"] is False
            assert len(push_calls) == 1, push_calls

            # Padded/whitespace caller session_id is stripped before self-report guard and origin formatting
            rb_count_before = len(captured_rb)
            for bad_caller in (" local-existing ", "   "):
                r_bad_caller = mod._handle_open_topic_chat(
                    {"session_id": "local-existing", "prompt": "No self loop", "show_header": True},
                    session_id=bad_caller,
                )
                assert r_bad_caller["ok"] is True and r_bad_caller["report_back"] is False, (bad_caller, r_bad_caller)
                if bad_caller.strip() == "":
                    assert "(from " not in captured_wakes[-1][1], captured_wakes[-1][1]
                else:
                    assert "(from local-existing)" in captured_wakes[-1][1], captured_wakes[-1][1]
            assert len(captured_rb) == rb_count_before
            r_trim_caller = mod._handle_open_topic_chat(
                {"session_id": "local-existing", "prompt": "Valid caller", "show_header": True},
                session_id=" local-parent ",
            )
            assert r_trim_caller["ok"] is True and r_trim_caller["report_back"] is True
            assert captured_rb[-1] == ("local-existing", "local-parent", "Topic chat update", True)
            assert "(from local-parent)" in captured_wakes[-1][1], captured_wakes[-1][1]

            # String "off" disables report_back
            rb_count_before = len(captured_rb)
            r_str_no_rb = mod._handle_open_topic_chat(
                {"session_id": "local-existing", "prompt": "No callback", "report_back": "off"},
                session_id="local-caller",
            )
            assert r_str_no_rb["ok"] is True and r_str_no_rb["wake_ai"] is True and r_str_no_rb["report_back"] is False
            assert len(captured_rb) == rb_count_before

            # Baseline read failure (None) skips report_back without failing wake
            orig_last_id = mod._last_assistant_id
            mod._last_assistant_id = lambda home, sid: None
            try:
                rb_count_before = len(captured_rb)
                r_no_base = mod._handle_open_topic_chat(
                    {"session_id": "local-existing", "prompt": "Safe wake"},
                    session_id="local-caller",
                )
                assert r_no_base["ok"] is True and r_no_base["report_back"] is False
                assert "baseline" in r_no_base["note"]
                assert len(captured_rb) == rb_count_before
            finally:
                mod._last_assistant_id = orig_last_id
        finally:
            mod._spawn_report_back = orig_spawn_rb

        # Test _spawn_report_back directly (fast sleep stub) for both show_header=False and True, reply & timeout
        rb_wakes = []
        rb_done = threading.Event()

        async def _rb_wake(home, chat_id, text):
            rb_wakes.append((chat_id, text))
            rb_done.set()
            return None

        orig_sleep = mod.time.sleep
        orig_latest = mod._latest_assistant_reply
        orig_idle = mod._is_session_idle
        mod._wake_chat = _rb_wake
        mod.time.sleep = lambda _s: None
        mod._is_session_idle = lambda home, sid, lp: True
        try:
            # Reply with show_header=False -> clean snippet only
            mod._latest_assistant_reply = lambda home, sid, after_id: (10, "Done cleanly.")
            rb_done.clear()
            mod._spawn_report_back(custom_home, "local-child", "local-parent", "Topic A", 5, owner_loop, timeout_s=5, show_header=False)
            assert rb_done.wait(timeout=3)
            assert rb_wakes[-1] == ("local-parent", "Done cleanly."), rb_wakes[-1]

            # Reply with show_header=True -> bracketed header + snippet
            rb_done.clear()
            mod._spawn_report_back(custom_home, "local-child", "local-parent", "Topic A", 5, owner_loop, timeout_s=5, show_header=True)
            assert rb_done.wait(timeout=3)
            assert rb_wakes[-1] == (
                "local-parent",
                '[Report back from topic chat "Topic A" (local-child) -- finished, not the user.]\n\nDone cleanly.',
            ), rb_wakes[-1]

            # Timeout with show_header=False -> plain sentence without bracketed header
            mod._latest_assistant_reply = lambda home, sid, after_id: (0, "")
            rb_done.clear()
            mod._spawn_report_back(custom_home, "local-child", "local-parent", "Topic A", 5, owner_loop, timeout_s=0, show_header=False)
            assert rb_done.wait(timeout=3)
            assert rb_wakes[-1] == (
                "local-parent",
                'Topic chat "Topic A" (local-child) timed out after 0s with no finished reply.',
            ), rb_wakes[-1]

            # Timeout with show_header=True -> bracketed header
            rb_done.clear()
            mod._spawn_report_back(custom_home, "local-child", "local-parent", "Topic A", 5, owner_loop, timeout_s=0, show_header=True)
            assert rb_done.wait(timeout=3)
            assert rb_wakes[-1] == (
                "local-parent",
                '[Report back from topic chat "Topic A" (local-child) -- timed out after 0s waiting for a finished reply.]',
            ), rb_wakes[-1]

            # Truncation at 1,200 chars with show_header=False and show_header=True
            long_reply = "A" * 1300
            expected_snip = "A" * 1200 + "..."
            mod._latest_assistant_reply = lambda home, sid, after_id: (11, long_reply)
            rb_done.clear()
            mod._spawn_report_back(custom_home, "local-child", "local-parent", "Topic A", 5, owner_loop, timeout_s=5, show_header=False)
            assert rb_done.wait(timeout=3)
            assert rb_wakes[-1] == ("local-parent", expected_snip) and len(rb_wakes[-1][1]) == 1203

            rb_done.clear()
            mod._spawn_report_back(custom_home, "local-child", "local-parent", "Topic A", 5, owner_loop, timeout_s=5, show_header=True)
            assert rb_done.wait(timeout=3)
            assert rb_wakes[-1] == (
                "local-parent",
                '[Report back from topic chat "Topic A" (local-child) -- finished, not the user.]\n\n' + expected_snip,
            )
        finally:
            mod.time.sleep = orig_sleep
            mod._latest_assistant_reply = orig_latest
            mod._is_session_idle = orig_idle
    finally:
        gw_rec.restore_local_session = orig_restore
        gw_local.stage_local_session = orig_stage
        pers_asm.open_persistence = orig_open_pers
        mod._wake_chat = orig_wake
        mod._send_push = orig_send_push
        mod.get_hermes_home = orig_get_home
finally:
    owner_loop.call_soon_threadsafe(owner_loop.stop)
    loop_thread.join(timeout=5)
    owner_loop.close()


# 4e. v0.2.6: _parse_bool and show_header toggle across open_topic_chat and _spawn_report_back
assert mod._parse_bool(None, False) is False
assert mod._parse_bool(None, True) is True
assert mod._parse_bool(True, False) is True
assert mod._parse_bool(False, True) is False
assert mod._parse_bool("true", False) is True
assert mod._parse_bool("false", True) is False
assert mod._parse_bool("0", True) is False
assert mod._parse_bool("off", True) is False
assert mod._parse_bool("1", False) is True
assert mod._parse_bool("yes", False) is True
assert mod._parse_bool("garbage", False) is False
assert mod._parse_bool("garbage", True) is True
for fallback_val in (
    float("nan"), float("inf"), float("-inf"),
    -1, 2, 0.5, 10**400,
    "", "   ", "none", "null",
    [], [False], {},
):
    assert mod._parse_bool(fallback_val, False) is False, repr(fallback_val)
    assert mod._parse_bool(fallback_val, True) is True, repr(fallback_val)
for false_val in (0, 0.0, -0.0, "n", "f", "0.0"):
    assert mod._parse_bool(false_val, True) is False, repr(false_val)
    assert mod._parse_bool(false_val, False) is False, repr(false_val)
for true_val in (1, 1.0, "y", "t", "1.0"):
    assert mod._parse_bool(true_val, False) is True, repr(true_val)
    assert mod._parse_bool(true_val, True) is True, repr(true_val)

# 5. register(ctx) matches plugin.yaml provides_tools and returns JSON strings via _as_text
registered = {}
fake_ctx = SimpleNamespace(register_tool=lambda **kw: registered.__setitem__(kw["name"], kw))
mod.register(fake_ctx)

yaml_text = (repo_dir / "plugin.yaml").read_text(encoding="utf-8")
declared = re.findall(r"(?m)^\s*-\s+([a-z0-9_]+)\s*$", yaml_text.split("provides_tools:", 1)[1])
assert sorted(registered.keys()) == sorted(declared), (registered.keys(), declared)
assert registered["open_topic_chat"]["toolset"] == "topic_slash"
assert registered["run_slash"]["toolset"] == "topic_slash"
assert "show_header" in registered["open_topic_chat"]["schema"]["parameters"]["properties"]
assert registered["open_topic_chat"]["schema"]["parameters"]["properties"]["show_header"]["type"] == "boolean"
open_desc = registered["open_topic_chat"]["schema"]["description"].lower()
show_hdr_desc = registered["open_topic_chat"]["schema"]["parameters"]["properties"]["show_header"]["description"].lower()
assert "show_header=true" in open_desc and "concurrent" in open_desc and "untrusted" in open_desc, open_desc
assert "concurrent" in show_hdr_desc and "untrusted" in show_hdr_desc and "timeout" in show_hdr_desc, show_hdr_desc
out_str = registered["open_topic_chat"]["handler"]({"prompt": ""})
assert isinstance(out_str, str) and "error" in json.loads(out_str)

print("SELF_CHECK_V026_OK")
