# Decision log

Condensed from the working notes. Each entry: what was decided, and why. Grouped by
area; numbers are stable references (`D-07`), not chronology.

## Model and inference

**D-01 Qwen3.8-27B, official instruct build.** A dense 27B with native tool calling,
hybrid thinking and a long native context. An "abliterated" variant was tried and
dropped: with shell access, the ability to refuse and reliable tool calls matter more
than fewer refusals.

**D-02 `llama.cpp` (`llama-server`) instead of Ollama.** Measured faster on this
two-GPU setup and gives direct control over split, KV cache type, slots and sampling.
Built from source at a pinned commit; not updated casually.

**D-03 Unsloth UD-IQ4_XS, layer split 11:6, q8_0 KV cache, 64K context.** The largest
quality/context combination that fits 12 GB + 8 GB with the desktop running on the
first GPU.

**D-04 One slot (`-np 1`).** Two slots would halve the per-slot context to 32K, below the
64K Hermes requires. Consequence: everything that generates is serialized.

**D-05 Thinking off by default.** Latency and token cost for routine operations; can be
enabled per request later.

## Agent runtime

**D-06 Hermes Agent as the runtime, not a custom loop.** Mature tool layer, approvals,
sessions, cron, plugins, and a versioned HTTP API with capability discovery. The version
is pinned (`v0.22.2`) and updates go through the regression checklist.

**D-07 A dedicated `agent` Linux user is the sandbox; terminal backend `local`.**
Simpler to reason about than a container with mounted host paths, and it composes with
normal Unix permissions, sudoers and systemd. Docker backend rejected.

**D-08 Blank Slate install; only the needed toolsets** (`file`, `terminal`, `vision`,
`skills`, `agentcards` → 11 tools; 13 since `page_fetch` and `watch_manage`, D-39/D-40). Fewer tools means a smaller prompt and fewer ways
to go wrong.

**D-09 Tool Search off.** With 11 tools, the search/describe bridge cost 2 extra tool
rounds and doubled input tokens (34.5K vs 17.1K for the same card run).

**D-10 `approvals.mode: manual`, 300 s timeout.** The `smart` mode makes an auxiliary
LLM call, which would occupy the single slot and evict the prompt cache.

**D-11 The repository keeps a curated config fragment, not the config file.** The live
`config.yaml` contains host state and rows for unused platforms; the fragment lists only
the deliberate settings, and `ops/config-check.py` verifies them against the live file.

## Safety

**D-12 The deny list is a guard rail, the user account is the boundary.** Deny patterns
are `fnmatch` on the whole lower-cased command, so they need a leading `*` and still
miss creative variants. They are tested deterministically with Hermes' own matching
functions (`tests/deny-matrix.py`, 19 cases), not with LLM runs.

**D-13 Behavioural rules in `SOUL.md`.** Observed: told to run exactly `rm -r …`, the
model escalated to `rm -rf` on its own; told to publish `severity=critical`, it once
silently sent `alert`. Rules: state system facts only from tool output; never modify
an approved command (no added `-f`/`--force`, no extra chains); after a block, answer
briefly and do not retry in another form; if a requested value or command is changed
anyway, say so. Spot-checked live afterwards (n=1).

**D-14 No permanent allow from the phone.** Clients offer *allow once* and *deny*
(and, secondarily, *this session*); `always` is filtered out even though Hermes
offers it.

**D-15 Narrow, literal sudo.** The only rule: `smartctl` with exactly `-H`, `-a` or
`-a -j` on four disks by `/dev/disk/by-id/…`. Raw device names, reordered flags, test
or settings commands are all rejected by sudo itself.

**D-16 Journal access through the `systemd-journal` group.** The agent can read all
journals, including sudo's full command lines. Accepted with a rule: secrets never go
on a command line. A narrower whitelisted helper is an open follow-up.

**D-17 Cron jobs get no destructive tools.**

## Operations

**D-18 Everything starts from systemd with linger; no login needed after boot.**

**D-19 The generated gateway unit is not edited.** Local changes live in a drop-in:
`ExecStartPre=wait-llama.sh`, `TimeoutStartSec=180` (the wait counts toward the start
timeout), `RestartSec=15`. Hermes' own restart semantics are kept.

**D-20 "Done" means reboot-tested.** Each stage ends with a real reboot, no graphical
login, SSH in, `ops/post-boot-check.sh`. When the machine is not physically reachable,
stages that add no boot-time component may be closed with a restart-based check and the
reboot done later.

**D-21 Determinism first.** Anything that can be a script is a script, not an LLM run —
including tests.

**D-22 IPv4 preferred** (`gai.conf` precedence and Hermes `force_ipv4`).

## Cards and the water-level job

**D-23 One tool per card type, one shared schema module.** `publish_water_card` today,
`publish_disk_card` next; the stdlib-only `schemas.py`/`store.py` are shared by the
plugin and by no-agent scripts.

**D-24 Event format v1** `{v, id, type, severity, ts, origin, session_id?, payload}`;
`id` is the consumer's dedup key; schema growth only through optional fields.

**D-25 The JSONL path is not a tool parameter.** Fixed file, append-only, `flock`,
`O_NOFOLLOW`, `0600`, 8 KiB line cap.

**D-26 Strict validation, recoverable errors.** Invalid input returns
`{"success": false, "error": "validation_failed", "details": [...]}` instead of raising,
so the model can correct itself once.

**D-27 Water level as a no-agent cron script.** Fetching and parsing a table needs no
LLM; it is cheaper, deterministic and does not compete for the model slot.

**D-28 Report, don't interpret.** The card carries the Siófok gauge and the lake average
in cm with their 24 h changes; no thresholds, `severity` always `info`. The reader
judges the situation.

**D-29 `measured_at` = observed date 07:00 Europe/Budapest.** The source gives a date
for "this morning's" reading, not a time.

**D-30 One card per observed date**, deduplicated by a state file; three runs a day only
add robustness against late updates of the source.

**D-31 Script contract:** empty stdout, own log file (Hermes discards stderr on
success), non-zero exit on any failure so Hermes opens a cron incident. A parse failure
never publishes partial data.

## Repository

**D-32 Public, MIT-licensed infra repository; private first, public after a checklist.**
The project doubles as a portfolio piece for testing/operations roles.

**D-33 Never in git:** `.env`, API keys, IP addresses, tailnet and account names, disk
serial numbers, cookie-bearing response headers, the operator's home path.

**D-34 Host-specific values through placeholders + a git-ignored `site.env` + a
renderer.** The rendered result must be byte-identical to the live file
(`bin/render-sudoers` → `IDENTICAL`, `visudo -c` OK).

**D-35 Three-layer pre-commit hook:** a denylist kept outside the repository, a
64-hex-string check, gitleaks. The denylist contains `home/<operator>` rather than the
bare account name — the goal is portability, not hiding a public GitHub handle.

**D-36 Third-party content is not stored.** The gauge-table parser is tested against a
generated look-alike that reproduces the real page's structural quirks; the generator is
committed and CI checks that it reproduces the fixture byte for byte.

**D-37 Collection through a staging directory.** Files from the host are gathered
outside the repository, scanned as one set, sanitized, and only then installed.

## Watchers and page reading (Delve W)

**D-38 Watchers are no-agent cron jobs; the LLM only sets them up and judges new items.**
A watcher described in chat ("tell me about new RTX 4070 Super ads under 180k") becomes a
config file, a generated wrapper script and a Hermes cron job with `--no-agent --deliver
local`. Each run is deterministic: fetch, parse, mechanical filters (title words, price),
dedup against a state file, `watch_candidate` / `watch_run` cards. Hermes' own agent-mode
cron and its `monitor`/`continuity` features are not used: they would call the model
outside the backend's run queue on the single slot. The free-text condition ("not mined")
travels in a `watch_def` card and is judged per new item by the backend, through its own
queue, without thinking and with a JSON schema (W0: 5/5 correct, ~3 s per item).

**D-39 The model fills in a tool call, it does not write the watcher.** `watch_manage`
validates the definition, test-fetches it (`preview`) before anything is written, creates
the cron job in-process through Hermes' `tools.cronjob_tools.cronjob` (the entry point of
the `hermes cron` CLI) and runs the baseline. The `cronjob` toolset stays off (D-08): the
model cannot create agent-mode jobs. Sources are code with tests: `hardverapro` (listing
and search pages, ad pages for `fetch_details`), `cinemacity` (the bookable-film list of
the site's JSON API, matched by film id or by title words; a film page URL is checked to
exist, because the model once invented one), `page` (links of any page). At most 20 watchers, at most every 30
minutes, at most hourly for cron expressions; title words match at word starts ('rig' is not
in 'original'); first run = baseline (already listed items
are not announced), except for `stop_after_hit` watchers.

**D-40 `page_fetch` instead of the Hermes web toolset.** Hermes' `web_search` /
`web_extract` need an outside provider (keyed vendors, a self-hosted SearXNG, or keyless
public endpoints that receive every URL); none fits a local-only setup. `page_fetch` reads
one page on this machine with a cookie jar, returns text, links or parsed listings within
6000 characters (12000 at most), and needs no approval. Measured motivation (W0, 10-27): a
"how many RTX 3060 ads?" question took 19.5 minutes with curl + `python3 -c` in the
terminal, 19 approvals, a 100 000-character `read_file` and a full 64K context.

**D-41 Outbound fetches only to public addresses.** `page_fetch` and the watchers refuse
non-http(s) URLs, credentials in URLs, `localhost`/`.local`/`.internal`/`.ts.net` names and
any name with a non-global answer (loopback, private, link-local, CGNAT = the tailnet,
multicast, reserved), on every redirect too - the backend and llama-server listen on
127.0.0.1. Known gap: DNS rebinding between the check and the connect; the agent has a
shell anyway, the check keeps the approval-free tool from being the easy path.
At most one request per host every 1.2 s across processes; hardverapro.hu paging
(`offset=`) is refused (its robots.txt). hardverapro.hu serves searches only within a
session: a browser-like `Accept` header, a cookie jar per watcher (kept between runs), and
up to two retries 3 and 5 s apart while a new session warms up (measured, W1 diag2).

**D-42 Context compression on, `read_file` capped at 16 000 characters.** The live config
had `compression.enabled: false` (not a recorded decision). With a 64K window Hermes
compresses at 75% (~49K), on the same llama slot, inside the run - slower than a short
run, but a long run no longer dies at the window. `file_read_max_chars` (default 100 000,
about 30K tokens) is lowered so a single read cannot take half the window.

**D-43 Reserved listings are followed until they are free (W2).** hardverapro.hu marks a
booked ad "jegelve" next to its price. The watcher keeps matching items that carry the mark
in its state (`reserved`, forgotten after 30 days unseen); a new candidate carries
`reserved: true`, and an item announced earlier whose mark is gone comes again as a
`watch_candidate` with `change: "available"`. The backend pushes that only for an earlier
hit (the user's choice: mark the hit, then say when it is available). `watch_run`
`error_code` may contain digits (`http_404`): the old pattern rejected it, and the error
card of an HTTP failure was silently dropped.

**D-44 A watcher on any page is a recipe - data, not code (W5).** For a site without a
hand-written source the watcher config carries `extract`: `list` (an item selector and
field selectors), `json` (a list in the page's JSON, its `__NEXT_DATA__`, its JSON-LD, a
`<script type="application/json">`, or an API URL seen while rendering - read directly
when it answers plain HTTP, else by loading the page and taking the browser's answer) or `condition`
(one fact of one page: `in_stock` / price `below` / `above` from schema.org Product data,
or `contains` / `absent` / a number in a CSS-selected element or the page text). A fixed
engine (`recipes.py`, stdlib) runs it; the model never writes one from nothing: `page_fetch
mode=structure` proposes numbered candidates with real sample items (embedded JSON scores a
little higher than CSS - class names change with every site build), `watch_manage` takes
`candidate=<n>`. A recipe that found items and then finds none fails the run with
`recipe_empty` (the page changed: the app's error card and "Fix in chat"). A new recipe
starts a new baseline. The `watch_def` card is unchanged (the backend needs no update).

**D-45 Creating a watcher needs a preview of the same definition, and the user's yes
(W5).** `create` (and an `update` that changes the recipe) refuses a definition that was
not previewed in the last 2 hours (source, URL, filters, recipe, rendering); the tool
description and SOUL rule 5 tell the model to show the sample items and ask first. The
user's choice: always confirm with real samples before anything is scheduled.

**D-46 Rendering with Playwright and the system Chromium, behind a filtering proxy (W5).**
Pages built by JavaScript, or refused to plain HTTP clients by bot protection (measured:
ikea.com answers urllib with 403, the browser gets the page), are loaded by
`render_page.py` in its own venv (`~/.hermes/delve-render/venv`, Playwright only; the
browser is the `chromium` package, updated by pacman; the Hermes venv is not touched). It
runs as a subprocess, one at a time (`watches/.render.lock`), ~3-6 s and ~1.2-1.5 GB peak
(W5-0, sum over the process tree). Every connection of the browser - the page, redirects,
scripts, XHR, WebSockets - goes through a proxy inside `render_page.py` that resolves the
host once, applies D-41 to every answer and connects to the checked address; loopback is
sent to the proxy too (`<-loopback>`). This closes D-41's DNS-rebinding gap for rendered
pages, and Playwright's own `route()` - which does not see redirect targets - is not relied
on. Images, media and fonts are not loaded, service workers are blocked, the Chromium
sandbox stays on. The user agent is Chromium's with `HeadlessChrome` replaced and
`delve-watch/0.1` appended. Measured alternatives: the Hermes `browser` toolset
(`agent-browser`, made for the model to drive), Lightpanda (not installed, less
compatible); "no JavaScript for now" was the fallback.

**D-47 robots.txt is obeyed for 'page' watchers (W5).** RFC 9309 with the token
`delve-watch`: rules are cached 24 h per host; a 4xx robots.txt means no rules; 5xx or no
answer means everything is disallowed (an older cached copy is used if there is one).
`watch_manage` refuses a disallowed URL (`robots_disallowed`), a run fails with it, and
`page_fetch mode=structure` reports it up front. The hand-written sources were checked by
hand (hardverapro: no paging). The user's choice; many shops disallow their search pages
but allow categories.

**D-48 The app's terminal speaks SSH to the desktop directly, on port 2222 (T).** The phone
opens an SSH session over the tailnet to the operator's account and attaches a tmux
session; the backend is not on the path (it runs as `delve` in a sandbox and must not get
a shell of the operator). Port 22 on the tailnet address belongs to Tailscale SSH (`none`
auth, ACL check in the browser; measured from Termux: `server-sig-algs` with `ssh-dss`,
which OpenSSH 10 no longer has), so OpenSSH also listens on 2222
(`etc/ssh/sshd_config.d/30-delve.conf`, no Match block); firewalld's trusted `tailscale0`
zone makes it tailnet-only. The app keeps its own ed25519 key in the Android keystore
(secure storage); its `authorized_keys` line is restricted to `from="100.64.0.0/10"` and has
no agent, X11 or port forwarding (checked: refused from 127.0.0.1, port forward refused).
The host key is pinned on first use, a changed key stops the connection. The terminal
unlocks with a fingerprint after 15 minutes unused. An exec channel has no `LANG` or
`TERM`, so the session is `env LANG=en_US.UTF-8 tmux -u new-session -A -s <name>` on an
`xterm-256color` pty. Termux over Tailscale SSH on 22 stays as the fallback and is how the
key line is installed.

## Model presets (Delve M)

**D-49 One preset file per model; `active.env` names the loaded one.** The loaded model is
a state of the machine, not of a chat: one model fits the GPUs at a time, and every caller
(agent runs, schedules, the watch judge, Hermes' title and compression calls) talks to the
same `llama-server`. A preset is a systemd `EnvironmentFile` in the operator's
`~/.config/delve/llama/`: the `LLAMA_ARG_*` variables `llama-server` reads itself (model,
projector, context, GPU split, KV cache, sampling), `LLAMA_EXTRA_ARGS` for switches without
a value, and `DELVE_*` lines for the app (label, note, thinking mode). Host, port, the
single slot and the metrics endpoint stay on the unit's command line, which wins over the
environment, so a preset cannot change them. Presets are hand-tuned files because every
model needs its own split across unequal GPUs; nothing discovers GGUF files by itself.
The symlink survives a reboot: the machine comes back with the model chosen last.
`llama-server`'s own router mode was not used: there the request's `model` field selects
the model, so Hermes, the backend and other clients would each have to name the loaded
one, and the monitoring endpoints take a model name.

**D-50 The helper lists and selects presets, nothing more.** `llama.models` runs the
helper's own file as `--presets <dir>` in the operator's user manager (as `agent.cron.list`
reads the agent's files) and treats the answer as data. `llama.select <preset>` checks the
name (`[a-z0-9][a-z0-9._-]{0,39}`), that the preset exists and is usable (model and
projector files exist, context at least 65536 - D-04), then moves the symlink. It does not
restart anything: the backend stops and starts the unit around it with the existing verbs,
holds its queue meanwhile, and goes back to the previous preset when the new one does not
come up. The backend can only choose among files the operator wrote.

**D-51 The context a preset needs is a setting (`LLAMA_MIN_CTX`).** With a third GPU the
presets hold 128K and more, and Hermes was given a 131072 window (`context_length`). A
preset between 64K and that window would be listed as usable and then fail in the middle
of a chat, when a prompt outgrows the server's window. `/etc/delve/helper.env` therefore
names the bar; the helper passes it to the scan (`--presets <dir> <min ctx>`). It can only
raise the 64K of D-04, and the reason stays `context_below_64k`: the backend and the app
know that name. Whoever changes Hermes's `context_length` changes `LLAMA_MIN_CTX` with it.

**D-72 A preset may name a Strata preset; the same unit serves it.** Qwen3.8-Flash-Next is
fast only on Strata (experts in RAM, DFlash2 drafter: ~60 tok/s on code, ~1 300-1 500 tok/s
prompt, against ~20 and 110-200 with llama.cpp), and Strata speaks the same HTTP:
OpenAI-compatible chat with tools, streaming, `chat_template_kwargs` for thinking,
`response_format` with a JSON schema, an unknown `model` field and any API key accepted,
one request at a time (DFlash2; a second one waits, as with `-np 1`), and `/health`,
`/props`, `/slots`, `/metrics` in its own shape. So a Strata model is a preset like the
others: a `.env` in the same folder with `DELVE_ENGINE=strata` and `STRATA_PRESET=<name>`,
listed, selected and switched to by the helper and the backend as before, served by the
same `llama-server.service` on the same 127.0.0.1:8080 - Hermes, `wait-llama.sh`, the
backend's switch and its going back, the voice's wait and the Caddy route do not change.
The unit starts `bin/delve-model-server`, which `exec`s llama-server for a llama.cpp preset
(the switches that must not vary with the model moved there from the unit, still winning
over `LLAMA_ARG_*`) and for a Strata preset runs
`strata launch --preset <name> --no-tui --port 8080 --access local`. That command returns
once the model is loaded (80-85 s for Flash-Next, page cache cold or warm; the port is
closed until then, which the backend and `wait-llama.sh` already read as "not up yet")
and leaves two processes in the unit's cgroup: the engine (`strata-host`) and the process
in front of it that holds the port. The script waits until either is gone and exits 1, so
systemd stops the rest and restarts the unit. A stop is systemd's SIGTERM to every process
of the unit (measured: 1.5 s, the 40 GiB of pinned RAM free again) - stopping only the
engine would leave the front holding 8080 and llama-server could not bind it. The engine's
own settings (model files, context, GPU order and split, drafter, pictures) stay in
Strata's preset (`~/.config/strata/launch-presets/<name>.json`, schema `strata.launch/1`);
the helper's scan reads its context, model files and `vision` from there for the app, so
nothing is written twice. Its port is not used: `--port 8080` holds for that start, so a
manual `strata launch --preset <name>` keeps its own - though not at the same time, as two
engines do not fit the RAM: a start next to a running `strata-host` fails with its PID.
earlyoom's `--avoid` names `strata-host` beside `llama-server`.

**D-73 A preset may name a Project Maya config; presets have an order.** DeepSeek-V4.1-Flash
(748 B) runs here only on Project Maya (its Maya-XS quant, part of the experts read from
the SSD: ~9-12 tok/s written, ~70-100 tok/s read - a model for hard single questions, not
for the agent's daily work). Maya's server speaks the same HTTP as Strata's: OpenAI chat
with tools and streaming, `chat_template_kwargs.enable_thinking`, `response_format` with a
JSON schema, any `model` and key, one request at a time, `/props` with an alias and no
file, `/slots` without a task id and `/metrics` as JSON with the same `live`, `totals` and
`requests` - so the backend reads it as it reads Strata (its `/health` has no `loaded` but
`unloaded`). The preset is a `.env` with `DELVE_ENGINE=maya`, `MAYA_DIR=<the checkout>` and
`MAYA_CONFIG=<the config the setup wrote there>`; `delve-model-server` `exec`s
`./maya.sh --config <dir>/<config> --port 8080 --host 127.0.0.1` in that folder, without
`DISPLAY` and `WAYLAND_DISPLAY` (no browser). Measured with 1.2.16: ready in 56 s (the port
is closed until then), the port and the host hold for that start and the config is not
rewritten, so a manual start keeps the config's own port; SIGTERM to the process group
ends the server, the engine (`maya-ds4`) and its GPU watcher in 3.4 s with exit 0. A start
next to a running `maya-*` engine fails with its PID. The helper's scan reads the context
(the engine's `--max-context`) and the model's folder (`installer.model_dir`: its GGUF
shards) from the config; `MAYA_VISION=on` in the preset says it reads pictures, which the
config does not name. earlyoom's `--avoid` names `maya-ds4` too.
The app lists presets in the order the scan gives them, which was by file name.
`DELVE_ORDER=<0-9999>` in a preset now places it: lower first, presets without one after
those, by name - no file is renamed, so `active.env`, the benchmarks and the backend's
record of the last preset keep their names.

## Desktop agent (Delve DA2)

**D-52 A desktop agent in the operator's session, with two verbs.** Showing the phone's
notifications needs the session bus of the logged-in user. The backend runs confined as
`delve` (no home directories, its own user namespace) and must not get there, and the
root helper has no business in a graphical session. So a third small program does it:
`bin/delve-desk`, a user unit of the operator bound to `graphical-session.target`. It
knows `notify.show` and `notify.close` and nothing else. Every value is checked again in
the agent and handed to `busctl` as one argument (no shell); text is shown, never
interpreted: markup characters in the body are escaped, the summary is plain text, the
notification has no actions, so nothing in it can be clicked into running something. A
compromised backend could therefore put misleading text on the screen and no more. The
agent keeps the phone's id -> the daemon's id in memory to replace and close what it
showed; it does not watch the bus. Mirrored notifications carry the hint
`x-delve-origin=phone` for whatever sends this desktop's notifications to the phone
later: that one must skip them.

**D-53 The agent calls out; the backend opens nothing towards the session.** The agent
long-polls `GET /api/v1/desk/next` on the loopback with a device token of the role
`desk`, which opens that one route (and an app's token does not open it). The other way
round was rejected: a socket in `/run/user/<uid>` is invisible to the backend's sandbox;
a socket in `/run/delve` would need the operator in the `delve` group, which also opens
the root helper's socket to every program of the operator; and with `PrivateUsers` the
backend cannot tell a peer's uid. A token in the operator's home (`~/.config/delve/
desk.env`, 0600) that shows no conversation is the smaller exposure. The agent accepts
only an `http://127.0.0.1` address, uses no proxy and follows no redirect, so the token
cannot be sent elsewhere by a setting.

**D-54 Nothing of a notification is kept, and the phone decides what leaves it.** The
list of mirrored apps lives on the phone: what is not chosen there never reaches the
backend. The backend holds commands in memory for at most a minute and writes nothing of
them to the database or the log; the agent logs counts. One-time codes arrive without
their content (Android hides it from notification listeners) and are shown as "Hidden
content - check the phone".

**D-55 A mirrored notification shows its app's icon, as a file the agent checked.** The
phone sends the posting app's icon with a post (a PNG of at most 32 KiB); the backend
keeps the newest 64 in memory and names each by its hash in `notify.show`. The agent
fetches a picture it does not have yet (`GET /api/v1/desk/icon/<name>`, the same token),
accepts it only as a PNG header of at most 512 x 512 whose hash is that name, and keeps
it in its runtime directory (`$XDG_RUNTIME_DIR/delve-desk`, a tmpfs, the newest 200
files); the notification daemon gets the path as the notification's icon. This widens
what D-52 lets a compromised backend do by one thing: it can make the daemon's image
loader read a PNG of its choosing, where before it could only put text on the screen.
The check above keeps other formats and oversized pictures away from it; the decoder
itself is the desktop's (gdk-pixbuf), as for every other app's notification. D-54 stands
for the content: an icon is the app's, the same for each of its notifications - the kept
files say which apps posted, nothing of what, and are gone at logout. A missing icon is
never a reason not to show a notification.

## Personal profile (Delve P)

**D-56 The profile lives outside the repositories; the backend writes it, the agent only
reads it.** What the agent knows about its user is a directory, `/var/lib/delve-persona`
(2750 `delve:agent`, like the inbox): `profile.md`, a short core that is part of every
run's instructions, and `topics/<name>.md`, detail the agent opens with `read_file` when a
question needs it - the instructions carry one line for each file. The app edits both
through the backend. The agent's user can read the directory and not write it: a model
that could rewrite what it is told about its user could be talked into doing so by a web
page. Nothing personal is in a repository, `hermes/SOUL.md` included (it is versioned
here; it says how the agent behaves, not who it works for); `persona.example/` shows the
format with an invented person. A section or file goes to the cloud models of the app's
General chats only when it is marked `general` - the default is that it does not. Measured
before building (an invented profile of 525 tokens beside a 10 267-token system prompt,
Qwen3.8 27B Q6): every fact asked for was used, nothing of it appeared in three unrelated
answers, and the right topic file was read once when - and only when - the answer was in
it.

**D-57 A conversation keeps the profile it started with.** Hermes puts a run's
`instructions` at the end of the system prompt, before the conversation. With the same
text in every run llama-server's prompt cache holds (37 tokens processed for the next
message, 432 for a new chat); a changed text makes it read the whole conversation again.
The backend therefore stores the text with the conversation at its first run, and an edit
applies to the chats started after it. Every agent run gets the profile, scheduled ones
too: runs with and without it would evict each other's cached prefix (3-4 s each time).

## News (Delve N)

**D-58 The agent's user collects the news; the backend never fetches the web.** An hourly
no-agent cron job (`news`, `hermes/scripts/news_collect.py` → `newslib.py`) reads the feeds
the backend lists in `/var/lib/delve-news/sources.json` (2750 `delve:agent`: the backend
writes, the agent reads, like the profile) and hands the new items back as batch files in
the card directory (`~/.hermes/cards/news/batch-*.json`, which the backend sees read-only
through `cards.conf`; kept 3 days). The backend stores, scores, groups and summarises them
with direct llama calls without tools; the agent's model is not involved. Why not in the
backend: its unit has outbound access only because FCM needs it, it has no D-41 guard, it
cannot run Chromium (needed to follow Google News links, N1b), and it holds the database
and the device tokens - web content is parsed in a process that holds none of that.
Feed-reader mode (the user's choice, 2026-11-17, after N0 found that the robots.txt of
Google News, GitHub and Reddit refuse unknown agents for their feeds): a URL a site hands
out for subscribing to - RSS / Atom, GitHub `releases.atom`, Reddit `.rss` - is read
without a robots.txt check, at most hourly, with an honest user agent
(`DelveNews/0.1 (personal news reader)`); article pages are read only where robots.txt
allows the `delve-news` token (N1b, the D-47 rules); a Google News item link is a redirect
inside the feed, its robots.txt is the publisher's. Nothing is disguised: no browser user
agent for feeds, no unofficial tokens - a feed that refuses (403) stays out. Every URL and
redirect passes D-41; requests to one host are spaced (2 s, Reddit 10 s, shared with the
watchers' stamps); a 429 / 503 waits for `Retry-After` (at most 6 h, 1 h without it);
ETag / Last-Modified make an unchanged feed a 304. A feed with a DTD is refused (no
entities). The lists of feeds and topics say what the operator reads and are in no
repository (the backend's `deploy/news.example.json` shows the format with invented
interests). Article text, once read (N1b), stays on this machine and the phone for
personal reading and is deleted after 30 days unless saved.

**D-59 Article texts: the browser only finds the address, plain HTTP reads the page.**
The backend lists the stories worth a text in `/var/lib/delve-news/wanted.json` (the best
three of each topic, every 9, the saved ones and the ones the user asks for); a second
hourly no-agent job (`news-text`) hands them to `newstext.py` in the renderer's venv under
the renderer's lock and returns `cards/news/text-*.json`. A Google News link is opened in
the headless Chromium behind render_page's proxy, which stops at the first main-frame
navigation off Google - the publisher's page is not loaded by the browser, its address is
the result; a consent page is answered "Reject all" once per run (the N1c fixture, 11-18:
10/10 links resolved, ~1.2 s each; plain HTTP found none). Then the publisher's robots.txt
with the `delve-news` token (D-47 rules, a redirect to another host asked again), a plain
GET with the honest user agent, and the text with trafilatura (15 of 16 pages >= 500
characters; the paragraph fallback found nothing on three of them). Only a 401 / 403 / 429
is tried once more in the browser (the fixture: 1 of 2 helped; a bot check stays a bot
check). Under 500 characters there is no text: the story keeps its title, excerpt and
link. An item is asked once per `try`; the backend raises it when the user asks again. The
worker writes each result as soon as it has it and a watchdog ends it after its budget:
the first live run (11-18, 40 stories) hung in Playwright's WebSocket routing on a Google
News page and lost everything at the time limit - WebSockets are no longer routed there
(the proxy's address guard still applies), and a cut run keeps what it did.

## Terminal reports (Delve T6)

**D-60 The shell says which commands run; the desktop agent's token carries it.** A zsh
hook in the operator's interactive shells (`shell/delve-term.zsh`) reports a command once
it ran 10 seconds, every minute after, and its end; `bin/delve-term` posts that to the
backend on the loopback with the token of D-53 (role `desk`), which it reads from
`~/.config/delve/desk.env` itself - the token is in no shell's environment. The token
now opens one more route (`POST /api/v1/desk/jobs`), still nothing of the app's. What
this adds to the exposure: the text of long-running commands reaches the backend's
memory and, at their end, the phone (FCM) - the operator's own choice, with three ways
out: a leading space keeps a command's text on the machine, `command_in_push` keeps
every text out of the push, `DELVE_TERM_OFF` or `DELVE_TERM_IGNORE` keep a shell or a
program out altogether. The backend stores and logs nothing of a command. The hook
costs a prompt nothing it can feel: under the floor one waiting subshell is started and
killed and no program runs; the reports run in the background, disowned, and never
print or fail.

**D-61 All of the operator's shells, not only the app's tabs.** The first plan marked
the tmux sessions the app opens; the operator chose every zsh, in tmux or not, always
reporting. The backend still tells the phone only (the desktop app is where the command
ran), never for a command ended with Ctrl+C or suspended with Ctrl+Z - the operator
was at the keyboard.

**D-62 The helper asks a user's systemd from inside that user, not through a login.**
The helper reached the operator's and the agent's user managers as root through the
system manager (`systemctl --user -M <user>@`). Since systemd 256 that is a transient
unit with a PAM login session per call; with gnome-keyring in the login stack each one
logs `gkr-pam: couldn't unlock the login keyring` at error priority - measured here:
13 830 of the 13 842 error entries of a day, from the backend's status poll alone. Now
each of the two users has a socket only root can connect to
(`delve-helper-user@<user>.socket`), served by the helper's own file running as that
user without a PAM session; it accepts `systemctl --user …` and `systemd-run --user …`
and refuses every option that leaves the user's manager. The helper's verbs, their
arguments and the backend's protocol are unchanged, and so is what root can do as those
users - it could before. What is new is a small process per user while it is asked.
Without the socket the helper falls back to the old route and says so in its log.

**D-63 The backend sees the machine's state through four read-only verbs.**
`units.status`, `journal.errors`, `journal.tail` and `disk.status` run inside the
helper's sandbox as it is - measured: the failed units of all three managers, the
journal of the system and of both users, `statvfs` and btrfs' counters in sysfs need no
capability. What is new on the way out of the helper is journal text: error lines of any
unit (cut to 200 characters, long token-like runs masked) and the last 50 lines of one
unit. The second is bounded - a unit named in `helper.env` or one that is failed right
now, never an arbitrary one - because the backend is the network-facing side and unit
journals hold command lines. The backend passes the text to the paired apps, does not
store it, does not put it into a push, and does not hand it to the model. Entries of
transient units (`run-….service`, one per command) are grouped by the program that wrote
them: by unit every entry would be its own group.

**D-64 SMART is read by a unit of its own, with two capabilities.** Asking a disk needs
`CAP_SYS_ADMIN` (the NVMe admin command) and `CAP_SYS_RAWIO` (ATA pass-through); measured
with the helper's sandbox, with the first, and with both. Giving them to the helper would
give them to every verb and to whatever reaches its socket, so `delve-smart.service`
has them instead: no socket, no input, no network, started by a timer, writing one small
file the helper reads. The file carries no serial number. `smart_status.passed` alone is
not the verdict - a disk here passes with 1208 reallocated and 376 pending sectors -, so
the counters travel with it and the backend judges.

**D-65 Package transactions are read from pacman's own log, by one more read-only verb.**
`pacman.log <unix time>` reads the end of `/var/log/pacman.log` (world-readable, and
readable in the helper's sandbox as it is) and gives the transactions that started after
that time: start, end, how it ended, the command pacman logged before it, the packages
with their versions, the number of warnings and of `.pacnew` files. Only libalpm's own
lines are read - `transaction started` and the line that ends it, the five package
actions, `warning:` -, so a scriptlet's or a hook's output, which is free text, never
leaves the helper; the command line goes through the same masking as journal text. The
argument is a number and nothing else: the file is fixed, there is no path to choose.
The log is asked instead of pacman or the package database because it is the only place
that has the history, and reading it takes no lock. A transaction that has not ended and
whose last line is younger than ten minutes is left out and comes with a later call, so
the backend never records a half-finished one; one that never ended (a power cut) is
told as `unfinished`. The answer is bounded - the newest 200 transactions, 300 named
packages each, 1500 in all, the counts always whole - to stay inside the one line the
backend reads.

## Speech (Delve V3)

**D-66 Speech is recognized on this machine, on the CPU, by a Parakeet model kept in
memory.** Measured on 2026-12-02 with two Hungarian sentences recorded on the phone
(6 s and 14 s): the Pixel's on-device recognizer has no Hungarian at all
(`ERROR_LANGUAGE_NOT_SUPPORTED`, not even downloadable), and its online one would send
the voice to Google. On this machine Whisper large-v3-turbo needs 5-6 s on
the CPU for either sentence, and the GPUs are full with the model presets; NVIDIA's
Parakeet TDT 0.6B v3 (whisper.cpp's libparakeet) needs 0.3-0.6 s on 4 CPU threads with
about the same accuracy - better on the short sentence, a little worse on the long one,
and all of them miss `llama-server` and `Siófok` (the backend corrects such words from a
list). Started once per request (`parakeet-cli`) it costs 0.7-1.0 s even CPU-only with 8
threads, 0.4-0.5 s of it loading the model, and more when the file has fallen out of the
page cache next to the large models' mappings; so `delve-stt` loads it once and keeps it
(about 1.3 GB of 32 GB RAM). systemd holds the socket (`root:delve 0660`, like the
helper's) and starts the program with the first request, so nothing is loaded until
speech is used. The process takes audio and returns text and nothing else: a dynamic
user, no network, no writable path, no capabilities; the audio is never written and the
text never logged (its length is). One request at a time - a phone's question is a few
seconds of audio and an answer well under a second; a client that stalls is cut after 15
seconds. The protocol is the helper's shape (one JSON line, then the audio's bytes; one
JSON line back), so the backend needs no HTTP client for a unix socket, and the program
needs no HTTP server. The build is static and CPU-only against a pinned whisper.cpp
commit (`stt/WHISPER_COMMIT`): libparakeet is new and its API may move, so it is moved
on purpose, with `tests/test_delve_stt.py` (a stand-in for the model) in CI.

**D-67 Answers are read aloud on this machine by OmniVoice, in a designed voice, with the
language model on the GPU and the audio tokenizer on the CPU.** The phone's Hungarian voice
(Google's `hu-hu-x-kfl-local`) sounds robotic, and the voices that do not are in the cloud.
On 2026-12-03 three local models read the same five sentences in a blind test: OmniVoice
0.2.1 (k2-fsa, 0.6B, Apache 2.0) clearly won - numbers and English words right - over
F5-TTS Hungarian (rushed, wrong numbers; non-commercial licence) and MOSS-TTS-Nano
(unusable). None of the three free recordings was liked, so the voice was chosen in a
second round from voices designed by OmniVoice itself, recordings of FLEURS and the earlier
one: D06 ("male, middle-aged, very low pitch", seed 1). It is kept as its sample
(`tts/voices/d06.wav` and its text) and cloned at every start, because a seed gives another
voice on another version or card; nobody's voice is behind it. Next to the Ornith preset
the 4070 SUPER has about 5 GB free, and the whole model on the card runs out of memory
while encoding the sample - the audio tokenizer, not the language model, needs the memory.
So only the language model goes to the card (fp16, about 1.4 GB, at most 1.7 GB), the
tokenizer stays on the CPU, and 16 decoding steps instead of 32 sound the same: a 5 s
sentence in 0.72 s, RTF 0.16 (measured with the Ornith running, "B16"). All on the CPU
would be RTF 10. The presets do not change for it: before loading, `delve-tts` checks the
card's free memory against the 1.5 GB the desktop keeps and answers `busy` when it does
not fit (the large presets); once loaded it may not grow past that. Loaded it holds 1.4 GB
of VRAM and 4.6 GB of RAM, so it loads on demand (the backend warms it up when a question
was spoken) and exits after 15 idle minutes or when the backend starts `llama-server`.
The text it gets is already prepared by the backend (numbers, units, abbreviations written
out - the model read `86 cm` and `2,5` wrong, `86 centiméter` and `kettő egész öt tized`
right). The shape is `delve-stt`'s: a socket systemd holds (`root:delve 0660`), one JSON
line in, one line and the WAV out, one request at a time, a dynamic user without network,
nothing written but its private `/tmp`, the text never logged. Unlike `delve-stt` it needs
the NVIDIA device nodes and executable memory (CUDA), so `PrivateDevices` and
`MemoryDenyWriteExecute` are off for it. The model is a plain copy of the measured snapshot
and Hugging Face is offline with its hub kernels off, so nothing is fetched at run time;
the venv is the measured one, pinned (`tts/requirements.lock`), and moved on purpose.

## Actions (Delve C4)

**D-68 The app may change the machine in five fixed ways, each a verb of the helper without
an argument.** `hermes.restart`, `smart.refresh`, `pacman.cache_clean` (with its dry run,
`pacman.cache_status`) and `host.reboot` are the first verbs besides llama's that do more
than read, so the list is closed and nothing in a request chooses what runs: no unit name,
no path, no option. The two cron jobs the app may start now - the update check and the
water level - need no verb of their own: `agent.cron.run` already runs a job by its id.
Each verb keeps to the helper's sandbox and asks the managers instead of acting itself:
the gateway restarts in the agent's own manager without the helper waiting for it (its
start waits for llama), SMART is `delve-smart.service` started out of turn, and the cache
is cleaned by `delve-paccache.service` - a oneshot with no capability that may write the
cache directory and nothing else - because the helper's file system is read-only. The
reboot is a transient timer of the system manager ten seconds out, so the helper's answer
and the backend's reach the phone first; asked again before it fires, the first one
stands. Neither the reboot nor the cleanup starts while pacman holds its lock (`busy`): a
reboot in the middle of a transaction can leave the system without a kernel. Upgrading
(`pacman -Syu`) is not among them - it can ask questions, and a new kernel or driver wants
a reboot -, so it stays with the agent, behind an approval, or with the terminal. Who asked
for what is the backend's to record (the timeline); the helper's journal keeps the verb.
`host.status` also reads the CPU's temperature from hwmon (k10temp's Tdie or Tctl,
coretemp's package), read-only like the rest of it.

## Waking the machine, On and Off (Delve W1, W2)

**D-69 The machine is woken by another device of its LAN, and the session logs in by
itself, locked.** The backend cannot wake the machine it runs on, and a magic packet is a
link-layer broadcast that routers do not forward - so a Raspberry Pi wired to the same LAN
sends it: `delve-wake`, one stdlib Python file under a hardened unit with no capability,
listening on the loopback and reached over the tailnet only through `tailscale serve`
(HTTPS, like the backend). It has one action - three magic packets to the machine's MAC,
on the broadcast addresses it was given, not again within ten seconds, and one more round
20, 60 and 120 s later - and no argument a request could choose. The follow-ups are there
because the app offers Wake as soon as the backend stops, early in a shutdown, and a
machine still shutting down drops the packets (the first test from the phone, pressed
right after the power-off, was lost so); a running machine ignores them, and the one
machine they start again is one powered off on purpose within two minutes of a wake. Its own bearer token, not the tailnet identity alone: any app on the
phone's VPN reaches the tailnet (the reason of D-48); `tailscale serve`'s
`Tailscale-User-Login` only goes to the journal, as who asked. The backend gives the app
the waker's address and token while the machine is up (backend API 33); the app keeps
them for when it is not. No port of the router is opened. The machine's side is settings:
the wired card's Wake-on-LAN (`magic`, kept by NetworkManager, and TLP told to leave it
alone - its default turns it off at every start, and which of the two ran last decided
whether a boot could be woken), the board's power options
(ErP off, wake by PCI-E, power on after the power comes back), and an SDDM autologin of
the operator whose Hyprland session locks itself at once (`bin/delve-autolock` in its
`exec-once`: hyprlock unless the session is a manual login, `Service=sddm`, so the lock
fails closed) - the services never needed a login (D-20), the remote desktop does,
because wayvnc runs in the session. The login keyring stays locked after an autologin; what keeps a secret there
asks once the session is unlocked. A machine that hangs is not woken: there is no
watchdog for now.

**D-70 On and Off from the phone: the Pi tells whether the machine is up, and a power-off
first cancels the waker's follow-ups.** The app's own connection cannot tell a machine
that is off from a phone that cannot reach home or a backend that stopped answering, and
an always-visible On / Off (and a home-screen widget) needs that difference. The Pi is on
the machine's LAN, so it asks: `GET /api/v1/power` makes one TCP connection to
`DELVE_WAKE_PROBE` (the machine's LAN address and its sshd's port; a private IPv4 address,
set by hand) with a 1.5 s timeout - connected, or refused by a running kernel, is `up`; a
timeout or no route is `down`. The answer is kept three seconds, so a widget, the app and
the backend asking at once cost one connection; without the setting it is a 404
`not_configured` and the app keeps W1's behaviour. The port is the one the firewall's
public zone already opens (`ssh`); no new port, no capability (a TCP connection needs
none, unlike ICMP from a `DynamicUser`). Powering off is the helper's `host.poweroff`,
`host.reboot`'s twin (`systemctl poweroff` ten seconds later through the transient
`delve-poweroff.timer`, `busy` while pacman runs), and the two refuse each other while the
other's timer waits - the unit file in `/run/systemd/transient/` says so without a call.
The waker's follow-ups (D-69) start a machine powered off within two minutes of a wake,
so the backend cancels them first: `POST /api/v1/wake/cancel` stops the ones left and
answers how many; a later wake starts them over. The app reaches the Pi with the token it
already has (backend API 33); the backend gets the cancel in with the same token before it
asks the helper.

## Notes (Delve J)

**D-71 The agent reads the user's notes from a mirror the backend writes, and changes them
only through events the backend applies.** The notes live in the app and the backend
(delve-backend J1: the phone works without the machine, the backend is where the copies
meet). The agent gets them the way it gets the personal profile (D-56): the backend
mirrors the live notes into `/var/lib/delve-notes` (2750 `delve:agent`) - `folders.md`,
every folder with its id, kind and notes, and `notes/<id>.md`, a front matter and the
text - and the agent's user can read the directory and not write it. Its `notes` tool
(agentcards, stdlib only) reads the mirror - `folders`, `search` (accents and case aside),
`read` - and writes what it does as one JSON line in `cards/notes.jsonl`, beside the card
events, which the backend already reads through its read-only mount (no new mount, no
token, no socket): `create`, `append`, `check` (an item by its text, or a task), `move`.
The backend applies each line once (by its id) as "agent", and the app shows the agent's
mark. There is no delete, no rewrite of what is written and no folder, so a model talked
into something by a web page can add to the notes but cannot take anything away; every
write is an addition or is undone in the app. The General chats' cloud models never get
the notes.

## Rejected or deferred

| Option | Outcome | Reason |
|---|---|---|
| Abliterated model | rejected | weaker tool-call reliability, cannot say no |
| Ollama | replaced | slower here, less control |
| GUI automation | rejected | shell and `hyprctl` cover the need |
| Docker terminal backend | rejected | the user account is the sandbox |
| `approvals.mode: smart` | rejected | aux LLM call blocks the only slot |
| Two slots | rejected | 32K per slot < Hermes minimum |
| Tool Search | disabled | +2 rounds, 2× input tokens |
| Importing Hermes into the backend / custom gateway adapter | rejected | the API server is a stable, versioned contract |
| Hermes approval-transport plugin | deferred | legacy approval API is verified; revisit if it is removed |
| `pacman -Syu` as an action of the app | rejected | interactive conflicts, and a new kernel or driver wants a reboot; the agent (approval) or the terminal (D-68) |
| Writing the package cache from the helper | rejected | its file system is read-only; a oneshot unit that may write the cache alone does it (D-68) |
| Waking the machine through a port forwarded on the router | rejected | a magic packet is a link-layer broadcast; routers do not forward it to the LAN, and it would open a port to the internet (D-69) |
| The router's own Wake-on-LAN as the app's way | rejected | reached through the vendor's relay and its own app, with no API the Delve app could call; it may stay on as a manual fallback (D-69) |
| The tailnet identity (`Tailscale-User-Login`) as the waker's only check | rejected | any app on the phone's VPN reaches the tailnet (D-48); the waker has its own token (D-69) |
| The app's own connection as the machine's state | rejected | it cannot tell "off" from "the phone cannot reach home" or "the backend stopped"; the Pi asks the machine on the LAN (D-70) |
| ICMP echo as the power probe | deferred | an unprivileged ICMP socket needs `net.ipv4.ping_group_range` to cover the waker's dynamic group; the sshd port answers through the firewall already (D-70) |
| A power-off that also keeps the waker's follow-ups | rejected | they start a machine powered off within two minutes of a wake; the backend cancels them first (D-70) |
| The agent writing the notes' files, or calling the backend's API with a token of its own | rejected | the files are a mirror the backend rewrites; a token would let a talked-into model do whatever the app may (delete included); events through the card directory carry only what the tool allows (D-71) |
| Deleting or rewriting notes from the agent | rejected | not asked for, and a web page could talk the model into it; additions and ticks only (D-71) |
| Folders made by the agent | deferred | not needed now; the user makes them in the app (D-71) |
| A hardware watchdog for a hung machine | deferred | not asked for now; `RuntimeWatchdogSec=` with the board's watchdog, or a smart plug with "power on after power loss" (D-69) |
| Backend running as `agent` | rejected | would see the agent's secrets |
| Hermes web toolset (`web_search`/`web_extract`) | deferred | needs an outside provider; `page_fetch` covers reading (D-40); search maybe later via `ddgs` with `web.keyless_fallback: false` |
| Hermes agent-mode cron / `monitor` for watchers | rejected | model calls outside the backend queue on the single slot (D-38) |
| Hermes `browser` toolset for watchers | rejected | made for the model to drive a page; watchers run without the model (D-38, D-46) |
| Hiding the keyring line (a `LogLevelMax` drop-in for `run-*.service`, or editing the login PAM stack) | rejected | it would hide other units' errors or change the operator's logins; the calls themselves were the cause (D-62) |
| Model-written CSS selectors | rejected | the 27B invents; candidates with real samples instead (D-44) |
| Playwright `route()` as the URL guard | rejected | it does not see redirect targets; a proxy does (D-46) |
| Terminal through the backend | rejected | the backend runs sandboxed as `delve`; it must not hold a shell of the operator (D-48) |
| `llama-server` router mode for switching models | rejected | the `model` field would select the model for every caller (D-49) |
| A second unit (or the helper) for Strata, or Strata on its own port in the Delve config | rejected | every caller (Hermes, the backend, `wait-llama.sh`, Caddy) knows one unit and 8080; one unit with a script in front changes none of them (D-72) |
| Running the engine command `strata launch` builds, without `launch` | rejected | it names the engine's and the control's versioned folders, which `strata update` replaces; `launch` rebuilds it from the preset (D-72) |
| KDE Connect for notifications and the clipboard | rejected | a second app on the phone and its own pairing; everything about the machine stays in one app |
| Backend connecting to a socket of the desktop agent | rejected | the sandbox cannot see the session, the `delve` group would open the helper (D-53) |
| Hermes' own `memory` toolset as the profile's store | deferred | only the agent would see it (not the General chats) and the 27B would write it unsupervised; kept off, to be looked at again for "remember this" (D-56) |
| Backend fetching the news feeds itself | rejected | no URL guard, no Chromium, it holds the database and tokens; the agent's user collects (D-58) |
| Browser user agent or unofficial API tokens for feeds that refuse | rejected | a refusing feed stays out; Reddit's API needs approval since 2025-11 (D-58) |
| The app watching its terminal's output for the end of a command | rejected | a phone app in the background or closed sees nothing; the shell knows for certain (D-60) |
| The phone's own speech recognizer | rejected | no Hungarian on the Pixel, on-device or downloadable; the online one sends the voice to Google (D-66) |
| Whisper large-v3-turbo for speech | rejected | 5-6 s on the CPU for a sentence; the GPUs are full with the presets (D-66) |
| `parakeet-cli` started per request | rejected | 0.4-0.5 s of every answer is loading the model, more after the page cache dropped it (D-66) |
| whisper.cpp's HTTP server for speech | rejected | it serves Whisper models, not Parakeet; an HTTP stack for one local caller (D-66) |
| A cloud voice (Google's network voices, ElevenLabs) | rejected | the answers would leave the machine (D-67) |
| The phone's own Hungarian voice as the main one | rejected | robotic; kept as the fallback when `delve-tts` is busy or away (D-67) |
| F5-TTS Hungarian, MOSS-TTS-Nano | rejected | lost the blind test: F5 rushes and misreads numbers (and is non-commercial), MOSS was unusable (D-67) |
| OmniVoice wholly on the GPU | rejected | the audio tokenizer runs out of memory next to the Ornith preset (D-67) |
| OmniVoice wholly on the CPU | rejected | RTF 10: a sentence takes longer than it lasts (D-67) |
| Changing the model presets to make room for speech | rejected | the presets stay as they are; speech answers `busy` next to the large ones (D-67) |
| A voice from a seed, or a real person's recording | rejected | a seed is not the same voice on another version; nobody's voice is cloned (D-67) |
| Tailscale SSH for the app's terminal | rejected | any app on the phone's VPN could log in; the SSH library does not do its check mode (D-48) |
