"""Self-check for topic-slash-tools v0.2.5 without mutating live chats."""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import pathlib
import re
import sqlite3
import sys
import tempfile
import threading
import types
import urllib.request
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

    orig_urlopen = urllib.request.urlopen
    urllib.request.urlopen = _fake_urlopen
    try:
        err = mod._send_push(profile_home, "local-1", "My Topic", "Hello phone")
        assert err is None, err
        assert sent["url"] == "https://relay.example.test/notify"
        assert sent["auth"] == "Bearer k-123"
        assert sent["body"]["sealed_for"] == "k-123"
        assert sent["body"]["inner"]["hermes"]["profile"] == "work"
        assert sent["body"]["inner"]["thread_id"] == "local-1"
    finally:
        urllib.request.urlopen = orig_urlopen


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
    with sqlite3.connect(db_path) as con:
        con.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT)")
        con.execute("INSERT INTO messages (id, session_id, role, content) VALUES (7, 'local-u1', 'assistant', 'Final answer')")
    assert mod._last_assistant_id(uri_home, "local-u1") == 7
    assert mod._latest_assistant_reply(uri_home, "local-u1", 0) == (7, "Final answer")
    assert mod._latest_assistant_reply(uri_home, "local-u1", 7) == (0, "")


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


# 5. register(ctx) matches plugin.yaml provides_tools and returns JSON strings via _as_text
registered = {}
fake_ctx = SimpleNamespace(register_tool=lambda **kw: registered.__setitem__(kw["name"], kw))
mod.register(fake_ctx)

yaml_text = (repo_dir / "plugin.yaml").read_text(encoding="utf-8")
declared = re.findall(r"(?m)^\s*-\s+([a-z0-9_]+)\s*$", yaml_text.split("provides_tools:", 1)[1])
assert sorted(registered.keys()) == sorted(declared), (registered.keys(), declared)
assert registered["open_topic_chat"]["toolset"] == "topic_slash"
assert registered["run_slash"]["toolset"] == "topic_slash"
out_str = registered["open_topic_chat"]["handler"]({"prompt": ""})
assert isinstance(out_str, str) and "error" in json.loads(out_str)

print("SELF_CHECK_V025_OK")
