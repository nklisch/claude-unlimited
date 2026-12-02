# Architecture

How Claude Unlimited is put together. Start with [`README.md`](../README.md) for what it
does; this is the map for someone about to change it.

See [`docs/adr/`](adr/) for why specific calls were made, and
[`CONTRIBUTING.md`](../CONTRIBUTING.md) for the rules a change has to follow.

## The shape

One process, one loopback port, two jobs:

```
Claude Code ──▶ 127.0.0.1:4317 ──┬──▶ /api/*  the Dashboard's own API
                                 ├──▶ /       the Dashboard itself
                                 └──▶ *       the live proxy, forwarded upstream
```

The two namespaces never share auth logic. `/api/*` is CSRF- and Host-checked and never
touches a provider credential. Everything else is checked against the local placeholder
token and never sees the Dashboard's CSRF token.

Because the proxy is the catch-all, **any path the daemon does not explicitly recognise is
forwarded upstream**. Adding a Dashboard route means adding it to `_VIEW_ROUTES` in
`daemon.py` and `VIEW_ROUTES` in `static/app.js`, which a test holds to agreement.

## Profile kinds

A Profile is one account. Three kinds share the same rotation, thresholds and Dashboard:

| kind | What it is | How it talks upstream |
|---|---|---|
| `oauth` | A Claude Pro/Max subscription | Proxied byte-for-byte to Anthropic |
| `api` | An Anthropic API key or compatible gateway | Proxied byte-for-byte |
| `codex` | A ChatGPT/Codex subscription | Translated to and from OpenAI's Responses API |

They differ in credential handling, transport and quota signals. A change verified on one
kind is not verified on the others — this is the project's most repeated defect.

## Module map

**Request path** — everything a live session touches.

- `gateway.py` — orchestrates one request: pick a Profile, send it, classify the answer,
  rotate and retry on failure. The one place the three kinds branch.
- `router.py` — the pure rotation decision. No I/O, no clock of its own, fully unit tested.
- `observation.py` / `openai_observation.py` — turn a provider response into one of a small
  set of facts: usage snapshot, quota exhausted, rate limit, auth invalid, unavailable.
- `proxy.py` / `upstream.py` — build and send the real upstream request, substitute the
  credential, strip hop-by-hop headers, rewrite `metadata.user_id`.
- `openai_bridge.py` — the codex path: owns its own HTTPS call and response translation.
- `openai_translate.py` — pure Anthropic ⇄ OpenAI shape mapping, both directions.
- `wire_formats.py` — which endpoint shape a Profile speaks, and how to translate to it.
- `usage_tracking.py` — tees the response to count tokens without altering a byte of it.
- `session_tokens.py` — the per-session credential behind `code --profile` and
  `code --distribute`. Resolves to a `SessionGrant`: a pin, or distribute mode.
- `project_attribution.py` — what a request says about itself: the project it came from,
  the session it belongs to, and whether a subagent or the main agent sent it.

**State**

- `config.py` — the `Profile`/`Pool` model and atomic on-disk persistence. Profiles save
  via `asdict()` but load by explicit enumeration, so the load side is what drifts.
- `profiles.py` — the only place config.json and the keychain are coordinated. Validates
  everything a caller may set, because `load_pool()` coerces on read.
- `secret_store/` — credentials, one backend per OS behind one interface.
- `runtime_state.py` — the Dashboard-visible slice of live state, across restarts. A
  display cache: rotation state itself deliberately does not persist.
- `usage_history.py` / `pricing.py` — per-request tokens and estimated cost.
- `activity.py` — the append-only event log behind the Activity page.
- `export_import.py` — encrypted bundles. The only user of `cryptography`.

**Surface**

- `daemon.py` — the HTTP server and every route.
- `static/` — the Dashboard. Plain HTML/CSS/JS, no build step.
- `locales/*.json` — one flat key→string map per language. A missing key falls back to
  English; a key in only one file is a bug a test catches.
- `cli.py` — daemon lifecycle, the interactive logins, `code`, `desktop`, `purge`.
- `daemon_installer/` — auto-start, one backend per OS behind one interface.
- `notifications.py` — OS-native desktop notifications, no dependency.
- `updater.py` — checks, verifies and installs releases.
- `connection_test.py` — the Profiles menu's "Test connection".

## How a request flows

1. Claude Code sends a normal Anthropic request to the loopback port.
2. `gateway.handle()` recovers any expired cooldowns, then asks `router.choose()` for a
   Profile.
3. The credential is fetched from the OS keychain and substituted in.
4. For `oauth`/`api` the request is relayed as-is; for `codex` it is translated.
5. The response is classified into an `Observation` and folded back into rotation state.
6. On quota exhaustion the next eligible Profile is tried, invisibly — the client sees one
   request and one answer.
7. The body streams back untouched while a tee counts tokens for the usage history.

## Memory bounds

A conversation body can be many megabytes and several arrive at once, so the request path
holds memory by construction. A `/v1/messages` body is parsed at most once per request: the
daemon parses it to decide streaming and hands the dict to `Gateway.handle`, and branch
identification, the capacity guard, model lanes, ECO, primitive speech, the empty-block
filter, the upstream request and the Codex bridge all share it (a lazy parse stands in when
the daemon did not). It is re-serialised at most once, only when something changed it, and
the request's buffers are released before the response streams. HTTP worker threads are
pooled with a bounded idle count, upstream HTTPS connections share one SSL context, SSE
capture normalises line endings and caps an undelimited buffer, usage-history aggregates
are cached and updated incrementally with a small SQLite page cache, and Codex reasoning
state is capped in size and age. On Linux with glibc the daemon caps the allocator's arenas
and mmap threshold and trims free heap pages, rate-limited, so freed request buffers go
back to the system.

## Rotation rules

- Requests stay on the current Profile — *sticky* — until it crosses its
  `switch_threshold` or `weekly_switch_threshold` or hits a real quota limit.
- When rotation picks the next Profile, `router.rotation_key` orders the candidates: Claude
  subscriptions (`kind == "oauth"`) share one band, the best priority among them, and
  within it the soonest reset of the requested model's window comes first (that model's own
  weekly window when the readback has one, else the account's weekly reset), with priority
  only breaking ties. API and Codex Profiles keep their own priority. The same order picks
  the account "Go back to your first-choice account" returns to, and a new branch's account
  after the spreading count.
- Claude OAuth profiles can set `check_five_hour_limit` to `false` to ignore
  five-hour usage for rotation. It defaults to `true`, including for older
  configurations. Weekly and model limits and actual provider rejections still
  apply. Codex and API profiles ignore this setting. Usage polling continues.
- A brief rate limit is a cooldown, never a state change away from eligible.
- An unrecognised HTTP 403 (an ended subscription, a revoked permission) is treated as the
  provider being unavailable: the account cools down with escalating backoff and the request
  fails over, and the 403 is relayed only when no other account can take it. It is never
  AUTH_INVALID, since refreshing a still-valid token would flip the account straight back.
- An HTTP error never moves the rotation pointer or a model lane.
- A cooldown honours a real `Retry-After`; with none, it backs off exponentially, because
  retrying a rate-limited endpoint every minute never lets the window clear.
- When a window resets, the Profile rejoins rotation automatically.
- An account whose credential was rejected shows "needs re-auth" and tries its own refresh
  token to recover, rather than waiting for a manual re-login.

## Branches: sessions and subagents

A Claude Code session is not one caller. The main agent and every subagent it spawns issue
their own requests, and Claude Code labels them: `x-claude-code-agent-id` is sent **only by
a subagent** (absence means the main agent), and it is stable for that subagent's whole
life. The session id — body `metadata.user_id.session_id`, header as fallback — is shared
by the whole lineage. Together they form a **branch key**: `(session_id, agent_id)`, with
`agent_id = "main"` for the main agent.

Branches matter because the prompt cache is per-account. Rotating a branch to a different
account costs a full cache miss; keeping a branch on one account keeps it warm. So the
gateway holds `_branch_pins`: a bounded, TTL'd `branch key → profile` map (1 h, 512
entries, LRU). It is a routing preference, never a guarantee — a pin whose Profile went
ineligible, was already attempted this request, or was deleted is dropped, and the request
falls through to normal rotation.

Precedence for one request, first match wins:

1. **Session pin** (`code --profile`) — every request in the terminal, main and subagents
   alike, goes to that one Profile.
2. **Live branch pin** — this branch already has a warm account. (`branch_pinned`)
3. **Forced-for-subagents Profile** — if a subagent sent this and some Profile carries
   `forced_for_subagents`, and it is eligible. (`subagent_forced`)
4. **New branch assignment** — `router.choose_for_new_branch()` picks the least-loaded
   eligible Profile and the choice is remembered as this branch's pin. Only in distribute
   mode, or for a subagent when a forced Profile exists but is not currently eligible.
   (`branch_assigned`)
5. **Normal rotation** — `router.choose()`, sticky-until-threshold.

Orthogonal to that order: **model lanes.** The usage readback is the only source of truth
for whether an account has room for a model. A per-model weekly window (Anthropic's
`weekly_scoped` rows, e.g. Fable) counts as spent at the profile's *weekly* switch
threshold while it is still running. A Codex account has no room for a request when the
GPT target that request resolves to on that profile is reported unavailable. The gateway
resolves this per request into `RequestFit.no_room` and `RequestFit.bucket` (the
request's model family), and both choosers filter on `router.has_room()`. Nothing is
written into `state`.

- **Room.** A request never goes to an account without room for its model while another
  account has room. With none, it is served where it would have gone
  (`model_limit_no_alternative`). Attempted accounts are excluded before that fallback.
- **Fable reservation.** The winner is picked by the ordinary rules first: sticky current,
  the reset-first rotation order, or the branch ordering. Then a non-Fable request on a
  Claude subscription that still has Fable is handed to a Claude subscription that has
  spent its Fable week, the first of them in that same order, so the soonest reset
  (`router.reserves_fable`, `fable_spent_subscriptions`; `model_room_handover`). The room
  filter comes before the order and the reservation after it. The swap is only ever between oauth Profiles, so it never
  moves work to a paid key or a GPT-answered account the priority order wouldn't have
  picked.
- **Lanes.** While a family is spent on some enabled account (or a lane still holds
  affinity), its requests route on `Gateway._lane_profile_ids[family]` instead of the
  general pointer. Whenever a family becomes constrained, its lane is seeded with the
  general pointer before any request is routed, so Fable stays where it last ran even if a
  Sonnet turn moves the general pointer first. A lane request never moves the general
  pointer. It commits its lane only on a successful `POST /v1/messages`, through one
  helper for both response paths. A lane is dropped once its family is no longer spent
  anywhere *and* it sits on the general pointer's account. Lanes live in memory only.
- **Branches.** A lane request uses the pin key `branch + (family,)`, seeded from the
  branch's own pin. A pin is given up for room or reservation only when
  `choose_for_new_branch()`, with the same filters, would put it somewhere that has room
  (and, for the reservation, on a Fable-spent Claude subscription). A subagent on the
  forced-subagent Profile is never moved by lane policy. Live-agent counts count unique
  `(session, agent)` pairs.
- **Reading the model.** Only while a family is spent somewhere, a lane exists, or the body
  was already parsed (the daemon parses every `POST /v1/messages` body once, to decide
  streaming): the shared parse, else a 4 KB prefix peek, else the request's one lazy parse,
  which everything after routing reuses. The body is never parsed twice for it.
- Steps 1 and 3 are honoured regardless, with one Activity line per (account, family). A
  bare 429 still cools down the whole account and requests a usage re-read: it doesn't say
  which model was refused, and the readback does.
- **Manual switches.** Take over (`_manual_profile_id`) covers every model except Fable and
  is held against in-flight requests and the reservation, but not against a spent model: a
  request whose model the taken-over account has spent routes in its lane. Seeding the Fable
  lane at the previous account when the take over moves the pointer keeps Fable put. Take
  over Fable (`take_over_fable`) only moves the Fable lane's pointer and is refused where
  the readback has Fable spent. A lane commit is compare-and-set against the pointer the
  request started from, so a turn already in flight cannot undo a switch.

Distribute mode is `grant.distribute OR settings.distribute_sessions_default` — the
per-session `code --distribute` flag, or the global Settings toggle. OR-ed, never assigned,
so the setting can only turn distribution on; `_branch_decision` reads it from the pool it
already loaded, so toggling takes effect on the next request without a restart. `cli.code()`
reads the same setting, only so the interactive profile picker doesn't pin a session that
was meant to distribute.

`forced_for_subagents` is a per-Profile flag, at most one holder pool-wide (`config.py`
refuses a second on save, and `load_pool` normalizes a file carrying several to the first
enabled holder — the one routing uses — so a bad file can't wedge every later save).
Claiming it is refused while another *enabled* Profile holds it; a disabled holder routes
nothing, so its flag moves to the claimant. It is asymmetric on purpose: it steers subagents only, so a
Claude orchestrator can run its subagents on a Codex account. If that account is
exhausted or disabled, subagents fall to step 4 rather than failing.

Branch routing bypasses the "Rotated" global-pointer update the way a session pin does: a
branch choosing its own account must not move the pointer every other session follows.
Because that traffic never moves `current_profile_id`, the Dashboard reads
`Gateway.live_agent_counts()` (`live_agents` in `/api/status` and `/api/profiles`) to show
which accounts are actually serving agents. When a live pin has to be re-assigned because
its account stopped being eligible, `_record_branch_move` logs every move and fires the
"rotated" notification at most once per source account every
`BRANCH_MOVE_NOTIFY_INTERVAL_SECONDS`. The branch key itself — a full JSON parse of the
request body — is only computed when a per-branch mode can apply to the request.

## Usage freshness checks

`usage_probe.py` reads subscription usage from the providers' read-only endpoints —
`api.anthropic.com/api/oauth/usage` for oauth Profiles, `chatgpt.com/backend-api/wham/usage`
for subscription codex Profiles — and converts each response into the same rate-limit
headers a real response carries, so `daemon._record_ping` feeds it through the ordinary
observation path. Anthropic readings can contain either or both account windows;
a weekly reading remains usable when the five-hour window is absent. Missing
windows are never invented as zero usage. `Scheduler` reads each enabled account
about every five minutes, including while idle, with at most two reads per
30-second tick. Its persisted endpoint polling clock is independent of passive
response observations. A 429 backs off 15 min → 6 h
and pauses the provider; 401/403 backs off 1 h → 24 h without touching the Profile's state;
other failures 5 min → 1 h. Backoff persists in `usage_probe_state.json`. Tokens are
refreshed only through the existing per-Profile refresh clocks. Off switch:
`Settings.keep_usage_fresh`.

## Usage tracking

Each recorded event also carries `requested_model` whenever the client asked for a
different model than the one that served it — a codex-kind Profile answers as `gpt-*`, so
without it the log cannot distinguish a Fable request from an Opus one.

`usage_tracking.py` is a **strict tee**. Every chunk read from upstream is yielded onward
unmodified and in order; a separate copy is parsed for token counts. Every parse is
guarded, so a malformed body costs a usage record and never the response.

Recording happens once the body is fully forwarded, on the committed (non-retry) path
only. A client that disconnects mid-stream simply gets no usage record.

## Model parity (codex only)

Claude Code asks for a Claude model; something has to choose which GPT model answers and
how hard it reasons. `openai_models.py` owns that mapping and Settings → Models parity
edits it. A Profile with its own override ignores the list.

The parity is an **explicit ordered list** (`Settings.model_parity`) of rows
`{claude_model, model, effort, claude_effort}`; the saved list IS what a codex Profile
advertises at `GET /v1/models` and therefore what `/model` offers. Empty means the default
four (fable/opus/sonnet/haiku family heads). A legacy sparse-dict config is migrated to the
list at read time by `openai_models.normalize_parity` (no on-load rewrite; the file keeps
its old shape until the next save). `claude_effort` is injected as `output_config.effort`
onto oauth/api-served `/v1/messages` requests, gated per model by
`openai_models.apply_claude_effort` so an unsupported model (Haiku, Sonnet ≤4.5) is never
sent a value that would 400. Dropdown order is the catalogue rank (cost/generation desc).

Codex quota is spent on reasoning tokens produced × model tier, not on context size — see
[ADR 0007](adr/0007-codex-quota-is-driven-by-reasoning-not-context.md).

## The Claude desktop app

`claude-unlimited desktop` points the desktop app's inference at the pool. The app calls
this third-party inference mode and runs it from a **separate** userData directory,
`~/Library/Application Support/Claude-3p/`, which is why none of it appears in the normal
profile. The settings live in `configLibrary/<uuid>.json` with a `_meta.json` naming the
applied entry.

Two constraints shape the command:

- The app loads this config at startup and rewrites parts of it on exit, so it must be
  fully stopped before anything is written. `desktop` quits it gracefully, waits, writes,
  then relaunches. If it will not quit, the command refuses rather than writing something
  about to be overwritten.
- One backup is taken before the first modification and never overwritten. `--revert`
  restores it, and `purge` restores it too — purge deletes the directory that backup lives
  in, so without that the app would be left pointing at a gateway that no longer exists.

## Environment parity with plain `claude`

`claude-unlimited code` must give a project exactly what plain `claude` gives it. It adds
only `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN` and the model labels, then `execvp`s the
same binary in the same directory. It never sets `CLAUDE_CONFIG_DIR` — that is used only
by the `add-account`/`reauth` subprocesses — so `~/.claude`, `CLAUDE.md`, skills, agents
and session history are the user's real ones.

One unavoidable difference: setting `ANTHROPIC_AUTH_TOKEN` makes Claude Code treat this as
a custom auth source, which disables claude.ai-hosted connectors. Locally-configured MCP
servers are unaffected. This is inherent to routing through a custom base URL — the proxy
has to authenticate its callers, or any local process could spend the pool.

## OS support

Three backends exist behind each interface. macOS is the only one verified on real
hardware; see [ADR 0005](adr/0005-windows-linux-backends-unverified-first-cut.md) for what
that means and [`CONTRIBUTING.md`](../CONTRIBUTING.md#os-support-status) for what to check
if you are the first to run it elsewhere.

| | macOS | Linux | Windows |
|---|---|---|---|
| Credentials | Keychain ✅ | Secret Service | DPAPI |
| Auto-start | launchd ✅ | systemd --user | Task Scheduler |
| Notifications | osascript ✅ | notify-send | PowerShell toast |

## Not built yet

- **Signed releases.** The updater proves a download matches the commit GitHub names for
  its tag, which shows it came from this repository's history. It does not prove
  authorship; a detached signature could layer on top.
- **Real-hardware verification of Linux and Windows.** The code exists and is unit tested.

## Testing

```bash
python3 -m pytest tests/
```

Tests never reach the network, the real keychain, `~/.claude`, or the real `claude`
binary — anything that talks to a provider is injected, so the suite runs offline and
cannot spend anyone's quota.
