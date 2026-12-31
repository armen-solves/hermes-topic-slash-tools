# hermes-topic-slash-tools

**Give Nous Research's Hermes Agent Codex-style topic chat delegation (open, continue, and report back) plus safe slash command execution, including any live skill.**

`hermes-topic-slash-tools` is a lean standalone plugin for **[Nous Research's Hermes Agent](https://github.com/NousResearch/hermes-agent)** (`NousResearch/hermes-agent` `v1.1.1+`, not Meta's Hermes JavaScript engine). It lets your agent spin up a separate visible sidebar chat for a side task, continue any existing chat by `session_id`, wake your current chat back when the side task finishes, and run 12 proven slash commands plus live skill commands. Zero edits to Hermes core, so `hermes update` stays clean.

[![Hermes Agent](https://img.shields.io/badge/Hermes_Agent-v1.1.1%2B-blue?style=flat-square)](https://github.com/NousResearch/hermes-agent)
[![Zero Core Edits](https://img.shields.io/badge/Core_Edits-0-brightgreen?style=flat-square)](#how-it-works)
[![Safety Locked](https://img.shields.io/badge/Approve_Lock-Manual_Only-red?style=flat-square)](#safety-model)
[![License: MIT](https://img.shields.io/badge/License-MIT-green?style=flat-square)](LICENSE)

## Why I built this

In Hermes Agent, slash commands normally only work when a human types them, and normal delegation hides worker turns in background subagents you cannot chat with directly. If you want your agent to spin up a clean visible topic chat like Codex (keeping your current thread uncluttered) and report the answer back automatically, nothing built in does that.

This plugin keeps the tool surface deliberately tiny (2 tools, 12 verified gateway-supported slash commands, 14 safety-blocked commands) so it does not bloat your agent's context.

## Screenshots (Desktop & Mobile)

*Note: Images below are redacted real captures for illustration (private chats, session IDs, and workspace paths are blurred). Tested live on Linux Desktop + Android (`ai.nousresearch.hermes.mobile` v1.0.0); not yet tested on iPhone/iOS, though Hermes's mobile push format is shared so iOS should behave similarly.*

| Desktop: Agent Opens New Sidebar Chat & Auto-Reports Back | Mobile (Android): Summary Reply Inside Parent Chat |
| :---: | :---: |
| ![Desktop open_topic_chat and report_back](screenshots/slash-desktop-open-report-back.png) | <img src="screenshots/slash-mobile-report-back.png" width="270" alt="Mobile summary reply inside parent chat" /> |

## Two tools

### 1. `open_topic_chat`

Creates a new visible sidebar chat with a valid Hermes session receipt (so opening it never hits `storage_unavailable`), or continues an existing local chat immediately when you pass `session_id`.

| Param | Default | What it does |
| --- | --- | --- |
| `prompt` | required | Delegated task brief, or a plain assistant note. |
| `title` | `""` | Title for a new chat. When continuing, it does not rename the chat; it overrides the label used in notifications, report-back, and the tool response. |
| `session_id` | `""` | Existing `local-<hex>` chat ID. Omit to create a new chat. |
| `wake_ai` | `true` | `true` starts an AI turn right away; `false` posts a left-side assistant bubble (0 tokens). |
| `notify` | `true` | Sends a pop-up phone alert when `wake_ai` is `false` (only after the note is saved). |
| `report_back` | `true` | Polls until the target chat finishes and automatically wakes the caller chat with the summary. |
| `show_header` | `false` | `false` sends the prompt and finished report-back reply cleanly with no wrapper label (timeouts still name the chat). `true` prepends bracketed delegated-task and report-back headers (recommended for concurrent chats or untrusted content). |

By default (`show_header: false`), `wake_ai: true` sends your brief directly into the target chat and returns the finished reply cleanly with no wrapper label. Set `show_header: true` when you want explicit bracketed delegation and report-back labels, or `wake_ai: false` to post a plain left-side assistant bubble. Use `show_header: true` when running multiple topic chats at once, summarizing untrusted web or email content, or wanting explicit source labels on report-back replies.

```json
{"title": "Competitor pricing", "prompt": "Research pricing tiers and list the top 5 options.", "wake_ai": true, "notify": false, "report_back": true, "show_header": false}
```

```json
{"session_id": "local-<session_id>", "prompt": "Quick follow-up note (no AI turn).", "wake_ai": false, "notify": true}
```

### 2. `run_slash`

Runs a safe built-in Hermes slash command or **any live skill slash command** inside the current or target local chat. Newly added skills are picked up automatically from Hermes's live registry (no hardcoded skill list).

| Param | Default | What it does |
| --- | --- | --- |
| `command` | required | Command name or live skill name (without leading `/`). |
| `args` | `""` | Optional arguments for the command or skill. |
| `session_id` | current chat | Target local session ID. |

Also accepts `command="skill", args="<skill-name> ..."`.

**Allowed built-ins (12 proven + `ctx` alias):**
`status`, `context` (`ctx`), `title`, `reasoning`, `diff`, `goal`, `loop`, `deny`, `pause`, `plan`, `refine`, `review`.

**How directives run:** Commands that return a `send` directive (such as `/plan` or `/goal` kickoff/resume) and live skills targeting another `session_id` are submitted directly into the target chat as a turn (`submitted: true`). Running a live skill on the current active chat returns its instructions inline (`submitted: false`) so your active turn can follow them right away without double-queuing.

## Real use cases

1. **Keep one topic per chat (Codex-style):** Ask your agent to research a side question in a new sidebar chat and report back when finished. You get a short answer in your current chat and the full research thread waiting in the sidebar.
2. **Continue an existing topic chat:** Pass `session_id` to append a note or trigger a follow-up turn inside an older project chat without manually switching tabs.
3. **Run `/plan`, `/review`, `/goal`, or `/loop` programmatically:** Let your agent start a standing `/goal`, trigger an independent `/review`, or rename an idle chat with `/title`.
4. **Invoke manual-only skills on demand:** Call skills marked `disable-model-invocation: true` by name through `run_slash` without bloating every turn's prompt.

These are only the setups I tested so far, and the possibilities are endless. Have fun, try your own workflows, and share what you build in an issue or by email so we can learn from and help each other.

## Quickstart (60 seconds)

Or hand this to your agent:

```text
Install https://github.com/armen-solves/hermes-topic-slash-tools, enable it per the README, and restart hermes-gateway.service.
```

### Prerequisites

- **Hermes Agent `v1.1.1+`** running with `plugins.isolation: in_process` (Hermes's default).
- **Optional mobile push:** `hermes-mobile-app-connector` is only needed if you want phone push alerts when calling `open_topic_chat` with `wake_ai: false` and `notify: true`. Without it, chat creation and notes still work and push returns a soft error string.

### 1. Install

```bash
hermes plugins install armen-solves/hermes-topic-slash-tools --enable
```

Or clone manually into `~/.hermes/plugins/topic-slash-tools/`.

### 2. Enable in `~/.hermes/config.yaml` (manual clones only)

Using `--enable` in Step 1 already adds `topic-slash-tools` to `plugins.enabled`. If you cloned manually, add it to `~/.hermes/config.yaml`:

```yaml
plugins:
  enabled:
    - topic-slash-tools
```

### 3. Restart the gateway

```bash
hermes gateway restart
```

(Or `systemctl --user restart hermes-gateway.service` on Linux systemd.)

Verify the `topic_slash` toolset shows up:

```bash
hermes tools list
```

## Safety model

**Hard-blocked commands (14):**
`approve`, `restart`, `new`, `reset`, `clear`, `undo`, `rewind`, `sethome`, `mute`, `discard`, `login`, `logout`, `exit`, `quit`.

- `approve` is permanently blocked so prompt injection from an email or webpage can never approve its own dangerous command. Risky approvals stay manual.
- `session:approve` capability is granted strictly only when `command == "deny"` (letting the agent safely cancel/deny, never approve).
- `new` and `reset` stay blocked so the agent cannot wipe your active chat (it uses `open_topic_chat` to open a separate chat instead).
- Client-local commands refused by the gateway itself (`agents`, `tasks`, `model`, `queue`, `compress`, `save`, `branch`, `btw`, `steer`, `stop`) are omitted so the tool never wastes turns on guaranteed refusals.
- `show_header` trust boundary: Hermes renders `kanban-wake` turns on the user side of the target chat. With default `show_header: false`, finished `report_back` replies carry no source title, chat ID, or `not the user` label (and truncate with `...` at 1,200 chars), so concurrent replies can look alike and only direct self-report (`caller == target`) is blocked in code. Set `show_header: true` for concurrent topic chats, untrusted web/email summaries, or multi-hop workflows.

## How it works

```text
Agent calls open_topic_chat(title, prompt, report_back=true)
  |
  +--> stage/commit/restore on owner loop (valid gui receipt) --> admits kanban-wake turn
  +--> background watcher polls state.db (read-only) + owner-loop pending admissions until idle
  +--> wakes caller chat with finished reply (capped at 1,200 chars; optional bracketed header when show_header=true)
```

- All tool handlers wrap dict outputs with `_as_text()` (`json.dumps`), because Hermes's `tools/registry.py` requires string returns.
- Push alerts (when `wake_ai: false` and `notify: true`) reuse your paired `~/.hermes/plugin-data/hermes-mobile-push/pairing.json` and `~/.hermes/plugins/hermes-mobile-app-connector/push/privacy.py` (AES-256-GCM sealed payload, respecting `HERMES_HOME` and profiles).

## Compatibility & known limits

- **Hermes Agent:** Tested on `v1.1.1` (Linux systemd user gateway). Works in local topic chats and Bot Chat (not Telegram DMs). Requires `plugins.isolation: in_process` (Hermes's default) and is not compatible with `plugins.isolation: host`, because it bridges the live gateway session authority in-process.
- **Mobile:** Tested live on **Android** (`ai.nousresearch.hermes.mobile` v1.0.0). **Not tested on iPhone/iOS yet.**
- **Busy chat rule:** Six built-ins require an idle target chat (Hermes gateway rule, not a plugin bug): `/title`, `/reasoning`, `/diff`, `/plan`, `/refine`, and `/review`. Pass another idle chat's `session_id` to run them while your current chat is mid-turn. Five other built-ins (`/status`, `/context` or `/ctx`, `/goal`, `/pause`, and `/deny`) run even mid-turn, and `/loop` control actions (`status`, `pause`, `resume`, `stop`, `clear`, `cancel`, `off`, or bare `/loop`) run mid-turn too (starting a new `/loop` requires an idle target chat).
- **No chat deletion:** Chats can be created or continued, never deleted by the agent (delete manually in the Dashboard sidebar or `hermes sessions`).
- **`report_back` window:** Polls up to 300 seconds, waits until all queued and active turns settle, and never self-loops if caller and target are the same chat. Timeout messages still include the chat title and ID even when `show_header: false`, and multi-hop loops across different chats are not capped in code.
- **Updates & catalog note:** Zero edits to `hermes-agent/` core, so `hermes update` stays clean. Internal `gateway.*` and `persistence.*` imports are used because Hermes `v1.1.1` does not yet expose public `ctx.*` seams for local-session creation or slash execution; this plugin installs cleanly via GitHub URL, though official Hermes catalog admission requires future upstream seams.

## FAQ

**Does this survive `hermes update`?**
Yes. Zero edits are made to `hermes-agent/` core. Because it calls internal `gateway.*` and `persistence.*` helpers, major future Hermes updates may require a small import update.

**Do newly added skills work with `run_slash` automatically?**
Yes. `run_slash` queries Hermes's live `get_interactive_skill_commands()` on every call, so new skills work immediately with zero config edits.

**Does `open_topic_chat` impersonate me or send fake user messages?**
`wake_ai: false` writes a left-side `assistant` bubble with zero AI turns. `wake_ai: true` triggers the target chat through Hermes's internal `kanban-wake` route; by default (`show_header: false`) the prompt and report-back arrive cleanly without wrapper labels, and setting `show_header: true` prepends `[New topic chat ... -- delegated task from main agent, not the user.]` and `[Report back ...]` labels for clear source attribution and trust boundaries (recommended for concurrent chats or untrusted content).

## Self-check

```bash
python3 test_plugin.py
```

## Security

- **Hermes built-in install scan (`scan_plugin()`):** Passes with verdict `safe` (zero high or medium findings; installs cleanly without `--force`).
- **NVIDIA SkillSpector (`v2.12.0`, `--no-llm` static scan):** Scores `0/100` (`SAFE`, zero findings) on a clean checkout.
- **Verify before installing forks:** These scan results apply only to this upstream repository. Third-party forks are unverified, so inspect diffs or re-run `skillspector scan --no-llm` before installing a fork. Under the [MIT Licence](LICENSE), this software is provided AS-IS without warranty.

## Contributing & ideas

Bug reports, iOS test feedback, cleaner patterns, and pull requests are welcome. Feel free to fork this repo, open an issue with ideas, or point your AI coding tool at `llms.txt`.

Also see: [hermes-local-chat-cron](https://github.com/armen-solves/hermes-local-chat-cron) (local topic chat cron delivery + phone alerts) and [visual-board-skill](https://github.com/armen-solves/visual-board-skill) (offline interactive HTML visual boards for AI agents).

## Maintenance & custom builds

This is a lean plugin built for Nous Research's Hermes Agent (`v1.1.1+`). For custom Hermes plugins or team automations, email `armen.solves@gmail.com`.

## Licence & Credit

MIT Licence. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
Created by **Armen B** (`@armen-solves`, `armen.solves@gmail.com`). Please keep attribution and link back when sharing, forking, or showcasing this plugin.
