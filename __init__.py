"""Two separate update-safe agent tools (zero core edits, independent of local-chat-cron):

1. ``open_topic_chat(prompt, title="", session_id="", wake_ai=True, notify=True, report_back=True, show_header=False)``
   - Without ``session_id``: creates a brand-new visible sidebar chat via Hermes's
     owner-loop stage/commit/restore flow (receipt-backed, no ``storage_unavailable``).
   - With ``session_id``: continues that existing local topic chat immediately (no cron workaround).
   - ``wake_ai=True`` admits a ``kanban-wake`` turn sending ``prompt`` directly by default
     (set ``show_header=True`` to prepend the bracketed delegated-task and report-back headers);
     ``wake_ai=False`` appends a clean left-side ``role="assistant"`` bubble.

2. ``run_slash(command, args="", session_id=None)``
   - Dispatches 12 proven built-in Hermes slash commands (plus alias ``ctx``) through ``execute_command()``.
   - Dynamically resolves ANY live skill slash command (including manual-only skills like
     ``example-skill`` and any new skill added later) via ``get_interactive_skill_commands()``
     (also supports ``command="skill", args="<name> ..."``).
   - Submits ``send`` directives (e.g. ``/plan``, ``/goal``) and cross-chat ``skill`` directives into
     the target chat; returns same-chat skill instructions inline so it never double-queues.
   - Hard-blocks 14 destructive or safety-bypass commands (incl. ``approve``, ``restart``,
     ``new``, ``reset``, ``clear``). Grants ``session:approve`` strictly only for ``deny``.
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime as _dt
import importlib.util
import json
import logging
import math
import os
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

_BLOCKED_COMMANDS = frozenset({
    "approve", "restart",
    "new", "reset", "clear", "undo", "rewind",
    "sethome", "mute", "discard", "login", "logout", "exit", "quit",
})

_ALLOWED_COMMANDS = frozenset({
    "goal", "loop", "status", "context", "ctx",
    "title", "reasoning", "plan", "refine", "review",
    "diff", "pause", "deny",
})

_USER_AGENT = "topic-slash-tools/0.2.6"
_PRIVACY_LOCK = threading.Lock()
_PRIVACY_MODS: dict[Path, Any] = {}


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url, code, f"redirect blocked: {msg}", headers, fp
        )

    def http_error_302(self, req, fp, code, msg, headers):
        raise urllib.error.HTTPError(
            req.full_url, code, f"redirect blocked: {msg}", headers, fp
        )

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _parse_bool(value: Any, default: bool) -> bool:
    """Safely parse boolean flags from LLM tool arguments (handles 'false'/'0'/'off')."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return default
        if value == 0:
            return False
        if value == 1:
            return True
        return default
    if isinstance(value, str):
        low = value.strip().lower()
        if low == "":
            return default
        if low in ("true", "1", "1.0", "yes", "y", "t", "on"):
            return True
        if low in ("false", "0", "0.0", "no", "n", "f", "off"):
            return False
    return default


def _profile_name(home: Path) -> str:
    return home.name if home.parent.name == "profiles" else "default"


def _hermes_root(home: Path) -> Path:
    return home.parent.parent if home.parent.name == "profiles" else home


def _owner_subject() -> str:
    try:
        from gateway.owner_identity import host_owner_subject

        return host_owner_subject()
    except Exception:
        return f"uid:{os.getuid()}" if hasattr(os, "getuid") else "uid:1000"


def _load_privacy_module(root: Path):
    p = (root / "plugins" / "hermes-mobile-app-connector" / "push" / "privacy.py").resolve()
    with _PRIVACY_LOCK:
        mod = _PRIVACY_MODS.get(p)
        if mod is None:
            if not p.is_file():
                raise ImportError(f"push privacy helper not found: {p}")
            spec = importlib.util.spec_from_file_location(f"topic_slash_push_privacy_{len(_PRIVACY_MODS)}", p)
            if spec is None or spec.loader is None:
                raise ImportError(f"cannot load push privacy helper from {p}")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _PRIVACY_MODS[p] = mod
        return mod


def _send_push(home: Path, session_id: str, title: str, body: str, kind: str = "reply") -> Optional[str]:
    """Send one AES-256-GCM sealed push via Hermes's paired relay. Never raises."""
    try:
        root = _hermes_root(home)
        pairing_path = root / "plugin-data" / "hermes-mobile-push" / "pairing.json"
        if not pairing_path.is_file():
            return "push pairing.json not found"
        pairing = json.loads(pairing_path.read_text(encoding="utf-8"))
        relay_url = str(pairing.get("relay_url") or "").rstrip("/")
        install_key = str(pairing.get("install_key") or "")
        if not relay_url.startswith("https://") or not install_key:
            return "push relay_url/install_key missing or not https"
        privacy = _load_privacy_module(root)
        payload = {
            "title": "Hermes",
            "subtitle": (title or "Topic chat update").strip()[:100],
            "body": (body or "").strip()[:600] or "New topic chat update.",
            "kind": kind,
            "thread_id": session_id,
            "hermes": {
                "kind": "agent_end" if kind == "reply" else kind,
                "profile": _profile_name(home),
                "platform": "local",
                "source": "gui",
                "session_id": session_id,
            },
        }
        safe = privacy.protect(payload, install_key)
        req = urllib.request.Request(
            f"{relay_url}/notify",
            data=json.dumps(safe).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {install_key}",
                "Content-Type": "application/json",
                "User-Agent": _USER_AGENT,
            },
            method="POST",
        )
        with _NO_REDIRECT_OPENER.open(req, timeout=15) as resp:
            status = resp.status
            raw = resp.read().decode("utf-8", "replace")[:300]
        if status >= 300:
            return f"push HTTP {status}: {raw}"
        return None
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        return f"push HTTP {code}"
    except Exception as exc:
        return f"push error: {type(exc).__name__}"


async def _create_session_on_loop(authority, actor, params):
    """Stage and publish on the owner event loop, matching Hermes core's session_controls split."""
    from gateway.session_authorities import owner_scope
    from gateway.session_local import commit_local_session, stage_local_session
    from gateway.session_local_recovery import restore_local_session
    from gateway.session_persistence import authority_persistence

    with owner_scope(authority):
        staged = stage_local_session(authority, actor, params)
    if isinstance(staged, dict):
        await asyncio.to_thread(
            commit_local_session,
            authority_persistence(authority),
            epoch=authority.epoch,
            receipt=staged,
        )
        with owner_scope(authority):
            return restore_local_session(authority, staged["session_id"])
    return staged


def _create_chat_row(home: Path, title: str, *, note_body: Optional[str] = None) -> tuple[Optional[str], Optional[str]]:
    from gateway.session_contract import SessionActor
    from gateway.session_cron import owner_for_home
    from persistence.conversation.messages import NewMessage
    from persistence_assembly import open_persistence, profile_scope

    owner = owner_for_home(home)
    if owner is None:
        return None, "no gateway in this process owns local sessions (requires plugins.isolation: in_process)"
    authority, loop = owner
    cwd = str(Path.home())
    stamp = _dt.datetime.now().strftime("%b %d %H:%M")
    clean_title = (title or "New topic").strip()[:100]
    actor = SessionActor(
        _owner_subject(),
        authority.profile_id,
        frozenset({"session:create", "session:submit", "session:read", "session:control"}),
        "topic-slash-tools",
    )
    params = {
        "source": "gui",
        "request_id": f"topic-tool-{secrets.token_hex(12)}",
        "cwd": cwd,
    }
    try:
        ref = asyncio.run_coroutine_threadsafe(_create_session_on_loop(authority, actor, params), loop).result(timeout=30)
        sid = ref.session_id
        with open_persistence(profile_scope(home=home)) as store:
            if note_body is not None:
                store.messages.append(sid, NewMessage(role="assistant", content=note_body))
            for candidate in (clean_title, f"{clean_title} · {stamp}"):
                try:
                    store.sessions.set_title(sid, candidate)
                    break
                except Exception:
                    continue
        return sid, None
    except Exception as exc:
        return None, f"failed to create topic chat: {exc}"


def _append_assistant_note(home: Path, session_id: str, content: str) -> tuple[Optional[str], Optional[str]]:
    """Append a clean left-side ``role='assistant'`` bubble to an existing local chat."""
    from persistence.conversation.messages import NewMessage
    from persistence_assembly import open_persistence, profile_scope

    try:
        with open_persistence(profile_scope(home=home)) as store:
            sess = store.sessions.get(session_id)
            if sess is None:
                return None, f"session not found: {session_id}"
            store.messages.append(session_id, NewMessage(role="assistant", content=content))
            title = getattr(sess, "title", None) or "Topic chat update"
        return title, None
    except Exception as exc:
        return None, f"failed to append note to {session_id}: {exc}"


async def _wake_chat(home: Path, chat_id: str, text: str) -> Optional[str]:
    from gateway.config import Platform
    from gateway.session_authorities import owner_scope
    from gateway.session_automation import admit_route_wake
    from gateway.session_cron import owner_for_home
    from gateway.session_local_recovery import local_adapter_map, restore_local_session

    owner = owner_for_home(home)
    if owner is None:
        return f"local chat {chat_id}: no gateway in this process owns its session (requires plugins.isolation: in_process)"
    authority, _loop = owner
    try:
        with owner_scope(authority):
            live = authority.sessions.get(chat_id)
            if live is None or live.source is None or live.source.platform == Platform.LOCAL:
                restore_local_session(authority, chat_id)
            live = authority.sessions.get(chat_id)
            if live is None or live.source is None:
                return f"local chat {chat_id}: session not found"
            source = live.source
            adapter = (
                local_adapter_map(authority)[Platform.LOCAL]
                if source.platform == Platform.LOCAL
                else authority.runner._adapter_for_source(source)
            )
            admitted = await admit_route_wake(
                authority.runner, adapter, source, text, "kanban-wake", {}
            )
        return None if admitted else f"local chat {chat_id}: wake refused"
    except Exception as exc:
        return f"local chat {chat_id}: {exc}"


def _is_live_skill_command(home: Path, cmd: str) -> bool:
    """Dynamically check Hermes's live interactive skill slash list (picks up newly added skills automatically)."""
    try:
        from agent.skill_commands import get_interactive_skill_commands, resolve_slash_key
        from gateway.run import _profile_runtime_scope

        with _profile_runtime_scope(home):
            skills = get_interactive_skill_commands()
            return resolve_slash_key(cmd, skills) is not None
    except Exception as exc:
        logger.debug("live skill slash check failed for %s: %s", cmd, exc)
        return False


def _last_assistant_id(home: Path, session_id: str) -> Optional[int]:
    db = home / "state.db"
    if not db.is_file():
        return 0
    try:
        with contextlib.closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as con:
            row = con.execute(
                "SELECT COALESCE(MAX(id), 0) FROM messages WHERE session_id=? AND role='assistant'",
                (session_id,),
            ).fetchone()
            return int(row[0] or 0) if row else 0
    except Exception:
        return None


def _latest_assistant_reply(home: Path, session_id: str, after_id: int) -> tuple[int, str]:
    db = home / "state.db"
    if not db.is_file():
        return 0, ""
    try:
        with contextlib.closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as con:
            row = con.execute(
                "SELECT id, COALESCE(content, '') FROM messages "
                "WHERE session_id=? AND role='assistant' AND id>? AND TRIM(COALESCE(content, '')) != '' "
                "ORDER BY id DESC LIMIT 1",
                (session_id, after_id),
            ).fetchone()
            if row:
                return int(row[0]), str(row[1]).strip()
            return 0, ""
    except Exception:
        return 0, ""


def _is_session_idle(home: Path, session_id: str, loop) -> bool:
    """Check pending admissions on the owner event loop. Fails closed (False) on any error."""
    from gateway.session_authorities import owner_scope
    from gateway.session_contract import SessionRef
    from gateway.session_cron import owner_for_home

    async def _check() -> bool:
        owner = owner_for_home(home)
        if owner is None:
            return False
        authority, _owner_loop = owner
        with owner_scope(authority):
            ref = SessionRef(authority.profile_id, session_id)
            return not authority._pending_rows(ref)

    try:
        return bool(asyncio.run_coroutine_threadsafe(_check(), loop).result(timeout=5))
    except Exception:
        return False


def _spawn_report_back(
    home: Path,
    target_sid: str,
    parent_sid: str,
    title: str,
    after_id: int,
    loop,
    timeout_s: int = 300,
    show_header: bool = False,
) -> None:
    def _watch() -> None:
        deadline = time.monotonic() + timeout_s
        time.sleep(3.0)
        reply_text = ""
        while time.monotonic() < deadline:
            msg_id, txt = _latest_assistant_reply(home, target_sid, after_id)
            if msg_id > after_id and txt and _is_session_idle(home, target_sid, loop):
                reply_text = txt
                break
            time.sleep(2.0)
        if reply_text:
            snippet = reply_text[:1200] + ("..." if len(reply_text) > 1200 else "")
            if show_header:
                msg = (
                    f'[Report back from topic chat "{title}" ({target_sid}) -- finished, not the user.]\n\n'
                    f"{snippet}"
                )
            else:
                msg = snippet
        else:
            if show_header:
                msg = (
                    f'[Report back from topic chat "{title}" ({target_sid}) -- timed out after {timeout_s}s waiting for a finished reply.]'
                )
            else:
                msg = (
                    f'Topic chat "{title}" ({target_sid}) timed out after {timeout_s}s with no finished reply.'
                )
        try:
            err = asyncio.run_coroutine_threadsafe(_wake_chat(home, parent_sid, msg), loop).result(timeout=20)
            if err:
                logger.warning("report_back wake failed for parent %s: %s", parent_sid, err)
        except Exception as exc:
            logger.warning("report_back exception for parent %s: %s", parent_sid, exc)

    t = threading.Thread(target=_watch, name=f"report-back-{target_sid[:12]}", daemon=True)
    t.start()


def _handle_open_topic_chat(args: dict[str, Any], session_id: Optional[str] = None, **kwargs) -> dict[str, Any]:
    target_sid = str(args.get("session_id") or "").strip()
    caller_sid = str(session_id or "").strip()
    title = str(args.get("title") or "").strip()
    prompt = str(args.get("prompt") or "").strip()
    wake_ai = _parse_bool(args.get("wake_ai"), True)
    notify = _parse_bool(args.get("notify"), True)
    report_back = _parse_bool(args.get("report_back"), True)
    show_header = _parse_bool(args.get("show_header"), False)

    if not prompt:
        return {"error": "prompt is required."}
    if not target_sid and not title:
        return {"error": "Provide title (to open a new chat) or session_id (to continue an existing chat)."}

    from gateway.session_cron import owner_for_home

    home = Path(get_hermes_home())
    owner = owner_for_home(home)
    if owner is None:
        return {"error": "open_topic_chat must run in-process inside the Hermes gateway (requires plugins.isolation: in_process)"}
    _authority, loop = owner

    is_continue = bool(target_sid)
    if is_continue:
        sid = target_sid
        push_title = title or "Topic chat update"
        if not wake_ai:
            found_title, note_err = _append_assistant_note(home, sid, prompt)
            if note_err:
                return {"error": note_err}
            push_title = title or found_title or push_title
    else:
        sid, err = _create_chat_row(home, title, note_body=None if wake_ai else prompt)
        if err or not sid:
            return {"error": err or "failed to create topic chat"}
        push_title = title

    wake_err = None
    push_err = None
    reporting_back = False
    report_back_skipped = False
    if wake_ai:
        want_report_back = bool(report_back and caller_sid and caller_sid != sid)
        before_last_id = _last_assistant_id(home, sid) if want_report_back else 0
        if show_header:
            origin = f" (from {caller_sid})" if caller_sid else ""
            header = (
                f"[Continued topic chat{origin} -- delegated task from main agent, not the user.]"
                if is_continue
                else f'[New topic chat "{title}"{origin} -- delegated task from main agent, not the user.]'
            )
            wake_text = f"{header}\n\n{prompt}"
        else:
            wake_text = prompt
        try:
            wake_err = asyncio.run_coroutine_threadsafe(_wake_chat(home, sid, wake_text), loop).result(timeout=20)
        except Exception as exc:
            wake_err = str(exc)
        if wake_err is None and want_report_back:
            if before_last_id is None:
                logger.warning("report_back skipped for %s: could not read baseline assistant id from state.db", sid)
                report_back_skipped = True
            else:
                _spawn_report_back(home, sid, caller_sid, push_title, before_last_id, loop, show_header=show_header)
                reporting_back = True
    elif notify:
        push_err = _send_push(home, sid, push_title, prompt, kind="reply")

    note = (
        "Continued existing topic chat."
        if is_continue
        else "Created new sidebar chat and kept the current chat untouched."
    )
    if report_back_skipped:
        note += " Report-back skipped because state.db baseline could not be read."

    return {
        "ok": wake_err is None,
        "action": "continued" if is_continue else "created",
        "session_id": sid,
        "title": push_title,
        "role_used": "delegated_system_wake" if wake_ai else "assistant",
        "wake_ai": wake_ai,
        "report_back": reporting_back,
        "show_header": show_header,
        "wake_error": wake_err,
        "push_error": push_err,
        "note": note,
    }


def _handle_run_slash(args: dict[str, Any], session_id: Optional[str] = None, **kwargs) -> dict[str, Any]:
    raw_cmd = str(args.get("command") or "").strip().lstrip("/").lower()
    raw_arg = str(args.get("args") or "").strip()
    target_sid = str(args.get("session_id") or session_id or "").strip()

    if not raw_cmd:
        return {"error": "command is required (e.g. status, goal, title, skill name)."}

    # Support explicit `/skill <name> [args]` form
    if raw_cmd == "skill":
        parts = raw_arg.split(None, 1)
        if not parts:
            return {"error": "Pass the skill name in args, e.g. command='skill', args='example-skill'."}
        raw_cmd = parts[0].lstrip("/").lower()
        raw_arg = parts[1] if len(parts) > 1 else ""

    if raw_cmd in _BLOCKED_COMMANDS:
        return {"error": f"/{raw_cmd} is blocked for safety. Ask the user to type it manually (use open_topic_chat instead of /new)."}
    if not target_sid:
        return {"error": "No target session_id available."}

    from gateway.session_authorities import owner_scope
    from gateway.session_commands import execute_command
    from gateway.session_contract import SessionActor, SessionRef
    from gateway.session_cron import owner_for_home

    home = Path(get_hermes_home())
    owner = owner_for_home(home)
    if owner is None:
        return {"error": "run_slash must run in-process inside the Hermes gateway (requires plugins.isolation: in_process)"}
    authority, loop = owner

    is_skill = False
    if raw_cmd not in _ALLOWED_COMMANDS:
        if _is_live_skill_command(home, raw_cmd):
            is_skill = True
        else:
            return {
                "error": f"/{raw_cmd} is not in the allowed built-in list and did not match any live skill slash command.",
                "allowed": sorted(_ALLOWED_COMMANDS),
            }

    caps = {"session:read", "session:control", "session:submit"}
    if raw_cmd == "deny":
        caps.add("session:approve")
    actor = SessionActor(
        _owner_subject(),
        authority.profile_id,
        frozenset(caps),
        "topic-slash-tools",
    )
    ref = SessionRef(authority.profile_id, target_sid)
    conn = SimpleNamespace(authority=authority, actor=actor, transport_id="topic-slash-tools")

    async def _run():
        with owner_scope(authority):
            return await execute_command(conn, ref, {"name": raw_cmd, "arg": raw_arg}, dispatch=True)

    try:
        res = asyncio.run_coroutine_threadsafe(_run(), loop).result(timeout=30)
    except Exception as exc:
        return {"error": f"/{raw_cmd} failed: {exc}"}

    if isinstance(res, dict) and res.get("type") in ("skill", "send") and res.get("message"):
        directive_type = res.get("type")
        caller_sid = str(session_id or "").strip()
        if directive_type == "send" or (directive_type == "skill" and target_sid != caller_sid):
            try:
                submit_err = asyncio.run_coroutine_threadsafe(
                    _wake_chat(home, target_sid, str(res["message"])), loop
                ).result(timeout=20)
            except Exception as exc:
                submit_err = str(exc)
            compact = {
                k: (v[:400] + "..." if k == "message" and isinstance(v, str) and len(v) > 400 else v)
                for k, v in res.items()
            }
            return {
                "ok": submit_err is None,
                "command": f"/{raw_cmd}",
                "kind": "skill" if is_skill else "builtin",
                "session_id": target_sid,
                "submitted": submit_err is None,
                "submit_error": submit_err,
                "result": compact,
            }
        return {
            "ok": True,
            "command": f"/{raw_cmd}",
            "kind": "skill" if is_skill else "builtin",
            "session_id": target_sid,
            "submitted": False,
            "note": "Skill prompt returned inline for the current turn; follow result.message directly, or pass another session_id to run it in a separate chat.",
            "result": res,
        }

    return {"ok": True, "command": f"/{raw_cmd}", "kind": "skill" if is_skill else "builtin", "session_id": target_sid, "result": res}


_OPEN_SCHEMA = {
    "name": "open_topic_chat",
    "description": (
        "Open a brand-new visible sidebar topic chat (like Codex) OR continue an existing local chat "
        "by passing session_id. With wake_ai=true, sends prompt cleanly by default (set show_header=true "
        "to prepend bracketed delegated-task and report-back headers; recommended for concurrent chats "
        "or untrusted web/email summaries so replies carry clear source and trust boundaries). "
        "With wake_ai=false, posts a clean left-side assistant bubble plus an optional pop-up phone alert."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "Short clear title when opening a new chat (optional when session_id is given)."},
            "session_id": {"type": "string", "description": "Optional existing local-<hex> chat ID to continue immediately instead of creating a new chat."},
            "prompt": {"type": "string", "description": "Delegated task brief or assistant note to send into that chat."},
            "wake_ai": {"type": "boolean", "description": "If true (default), start an AI turn in the target chat right away."},
            "notify": {"type": "boolean", "description": "If true (default), send a pop-up phone alert when wake_ai is false (only after the note is saved)."},
            "report_back": {"type": "boolean", "description": "If true (default) and wake_ai is true, watch for the finished reply and automatically wake the caller chat with the result."},
            "show_header": {"type": "boolean", "description": "If false (default), send the prompt and finished report-back reply cleanly with no wrapper header (timeout notices still name the topic chat). If true, prepend bracketed delegated-task and report-back headers; recommended for concurrent chats, untrusted external content, or multi-hop workflows."},
        },
        "required": ["prompt"],
    },
}

_SLASH_SCHEMA = {
    "name": "run_slash",
    "description": (
        "Run a safe built-in Hermes slash command OR any live skill slash command (newly added skills "
        "are picked up automatically, including manual-only skills, or via "
        "command='skill', args='<name>'). Works in any local topic chat or Bot Chat and accepts session_id. "
        "Blocks approve, restart, new, reset, clear, undo, rewind, sethome, mute, discard, login, logout, exit, quit."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "command": {"type": "string", "description": "Slash command or live skill name without the leading slash (e.g. status, title, example-skill, or skill)."},
            "args": {"type": "string", "description": "Optional arguments for the command or skill."},
            "session_id": {"type": "string", "description": "Optional target local session ID; defaults to the current chat."},
        },
        "required": ["command"],
    },
}


def _as_text(handler):
    """Tool handlers must return a str; a bare dict is rejected by tools/registry."""

    def wrapped(args, session_id=None, **kwargs):
        out = handler(args, session_id=session_id, **kwargs)
        if isinstance(out, str):
            return out
        return json.dumps(out, ensure_ascii=False, default=str)

    wrapped.__name__ = getattr(handler, "__name__", "wrapped")
    return wrapped


def register(ctx) -> None:
    ctx.register_tool(
        name="open_topic_chat",
        toolset="topic_slash",
        schema=_OPEN_SCHEMA,
        handler=_as_text(_handle_open_topic_chat),
        description="Open a new sidebar topic chat or continue an existing one via session_id.",
    )
    ctx.register_tool(
        name="run_slash",
        toolset="topic_slash",
        schema=_SLASH_SCHEMA,
        handler=_as_text(_handle_run_slash),
        description="Run 12 proven built-in slash commands (+ alias ctx) or any live skill slash command (blocked: approve, restart, new, reset, clear).",
    )
    logger.info("topic-slash-tools v0.2.6 registered open_topic_chat and run_slash")
