# Delve — infrastructure

[![ci](https://github.com/csakos1/delve-infra/actions/workflows/ci.yml/badge.svg)](https://github.com/csakos1/delve-infra/actions/workflows/ci.yml)

Infrastructure-as-code for an always-on, **fully local** personal AI agent on a single
Arch Linux workstation: a 27B model served by `llama.cpp` across two consumer GPUs,
[Hermes Agent](https://github.com/NousResearch/hermes-agent) as the agent runtime,
running as an unprivileged Linux user, with deterministic background jobs that publish
structured "cards" for **Delve**, the (planned) Flutter phone client.

This repository holds the sanitized, versioned copy of everything that lives on the
host: systemd units, the agent's curated configuration, a small Hermes plugin, a
no-agent cron script, privilege rules, operational scripts, and the tests and protocol
fixtures that pin the behaviour down.

> **Status (2026-10):** inference, agent runtime, API server, plugin and cron job are
> running. The full stack (units, drop-in, boot ordering, plugin, cron job) is
> reboot-tested (2026-10-19). The backend
> ([`csakos1/delve-backend`](https://github.com/csakos1/delve-backend), FastAPI +
> PostgreSQL) runs as a hardened system service behind `tailscale serve` and is
> reboot-tested too (2026-10-19). The Flutter client is the next step and will live in its
> own repository.

## Contents

- [Architecture](#architecture)
- [Security model](#security-model)
- [Repository layout](#repository-layout)
- [Installation order](#installation-order)
- [Tests](#tests)
- [Regression checklist](#regression-checklist)
- [Measurements](#measurements)
- [Known limitations](#known-limitations)
- Further reading: [`docs/architecture.md`](docs/architecture.md),
  [`docs/decisions.md`](docs/decisions.md), [`docs/protocol.md`](docs/protocol.md)

## Architecture

```
 phone client (planned)  ⇄  HTTPS + WSS, tailscale serve, tailnet only  ⇄  delve-backend (user: delve, 127.0.0.1:8700)
                                                                          ⇅ HTTP + SSE, 127.0.0.1, Bearer
                              Hermes gateway / API server  (user: agent, 127.0.0.1:8642)
                                │  systemd user unit + drop-in, linger, ExecStartPre: wait-llama.sh
                                ├─ Runs API (SSE events, approvals, stop)  ·  Sessions API
                                ├─ SOUL.md "Operating rules" (loaded on every run)
                                ├─ plugin agentcards → publish_water_card → cards/events.jsonl
                                │                    page_fetch (one public page, bounded)
                                │                    watch_manage → watches/<slug>.json + cron job
                                │                    notes → reads /var/lib/delve-notes, writes cards/notes.jsonl
                                └─ cron scheduler
                                     ├─ balaton-water (no-agent, 3×/day) → scripts/water_level.py
                                     │    └─ public lake gauge table → validate → cards/events.jsonl
                                     ├─ arch-updates (no-agent, daily 07:15) → scripts/updates_check.py
                                     │    └─ checkupdates → validate → cards/events.jsonl
                                     └─ watch:<slug> (no-agent, ≥30 min) → scripts/watch_<slug>.py
                                          └─ watchlib: page → items → filters → new? → cards/events.jsonl
                                                          ⇅ HTTP, 127.0.0.1
                              llama-server  (user: <operator>, 127.0.0.1:8080)
                                   Qwen3.8-27B UD-IQ4_XS · 64K context · 1 slot · RTX 4070 SUPER + RTX 3050
```

| Component | Runs as | Listens on | Started by |
|---|---|---|---|
| `llama-server` (or Strata or Maya, for such a preset - D-72, D-73) | operator user | `127.0.0.1:8080` | systemd **user** unit, linger |
| Hermes gateway + API server | dedicated `agent` user | `127.0.0.1:8642` | systemd user unit + drop-in, linger |
| `balaton-water`, `arch-updates`, `watch:*` jobs | `agent` (inside the gateway's scheduler) | – | Hermes cron, `--no-agent` |
| `delve-backend` | system user `delve` | `127.0.0.1:8700`; tailnet via `tailscale serve` | system unit (`systemd/delve-backend.service`) |
| `delve-stt` (speech to text, Parakeet on the CPU) | dynamic user, no network | `/run/delve-stt.sock` (root:delve 0660) | system socket unit, the first request starts it (D-66) |
| `delve-tts` (speech, OmniVoice on the RTX 4070 SUPER) | dynamic user, no network | `/run/delve-tts.sock` (root:delve 0660) | system socket unit, the first request starts it, 15 idle minutes stop it (D-67) |
| `delve-wake` (wakes the machine; on a Raspberry Pi of the same LAN) | dynamic user, no capability | `127.0.0.1:8790` on the Pi; tailnet via the Pi's `tailscale serve` | system unit on the Pi (D-69) |
| phone client | – | – | planned |

Everything starts from systemd at boot without a graphical login; only the remote desktop
(wayvnc, in the operator's session) needs one - an SDDM autologin, locked (D-69). The gateway waits
for the model server's health endpoint before it starts (`bin/wait-llama.sh`).

Details: [`docs/architecture.md`](docs/architecture.md).

## Security model

The agent has a real shell. The design assumes the model **will** occasionally do the
wrong thing and puts the boundary where it cannot be talked around:

1. **The Linux user is the sandbox.** Hermes runs as `agent` with no password and no
   general sudo. It cannot read the operator's home. The only sudo rule is a
   byte-exact whitelist of read-only `smartctl` invocations on four disks addressed by
   `/dev/disk/by-id/…` (`etc/sudoers.d/agent.template`).
2. **Hermes approval layers**, in order: built-in hardline rules (never bypassable) →
   runtime self-protection → sudo-stdin guard → the user deny list → "dangerous"
   patterns that require explicit human approval (`approvals.mode: manual`, 300 s).
   The deny list is a guard rail, not a boundary: it is tested deterministically
   (`tests/deny-matrix.py`, 19 cases) against Hermes' own matcher.
3. **Localhost only.** Both the model server and the Hermes API server bind to
   `127.0.0.1`. Only the backend is exposed, and only on the tailnet (`tailscale serve`).
   The app's terminal reaches OpenSSH on port 2222, from the tailnet only, with its own
   key restricted to the tailnet range and without forwarding (D-48); the backend is not
   on that path.
4. **Behavioural rules** in `hermes/SOUL.md`: state facts about the system only from
   tool output; never modify an approved command (in testing the model escalated
   `rm -r` to `rm -rf` on its own); no retry in another form after a block; say so
   explicitly if a requested value or command was changed.
5. **Plugin tools have no path parameters.** `publish_water_card` writes to a fixed
   JSONL file (`O_APPEND|O_NOFOLLOW`, `flock`, `0644`) after strict schema validation.
   `page_fetch` and the watchers take a URL but reach only public http(s) addresses
   (no loopback, private, link-local or tailnet answers, checked on every redirect;
   `docs/decisions.md` D-41); a page loaded in the headless Chromium reaches the network
   only through a proxy that applies the same rule to every connection (D-46); watchers
   obey robots.txt (D-47). `watch_manage` writes only its own files under
   `~/.hermes/watches/` and `scripts/watch_<slug>.py`, from a fixed template; a watcher on
   any other site is a recipe (data) for a fixed engine, picked from candidates with real
   samples and created only after a preview (D-44, D-45).
6. **Secrets never enter command lines** (the agent can read the journal, including
   sudo's full command lines), and never enter this repository: see
   [Repository hygiene](#repository-hygiene).

## Repository layout

```
bin/
  delve-autolock            the operator's Hyprland session after an SDDM autologin: locks
                            it at once with hyprlock; a manual login is not locked (D-69)
  delve-env                 writes /etc/delve/env from a development env file
  delve-helper              root helper for the backend: fixed verbs over a unix socket
  delve-model-server        llama-server.service's ExecStart: llama-server for a llama.cpp
                            preset, `strata launch` on 8080 for a Strata one (D-72),
                            `maya.sh` on 8080 for a Project Maya one (D-73)
  delve-smart               SMART summary of every disk, for the helper to read (D-64)
  delve-desk                desktop agent in the operator's session: shows the phone's
                            notifications with their apps' icons (two verbs, asks the
                            backend on the loopback)
  delve-term                tells the backend which commands run in the operator's
                            terminals and that they ended (called by the zsh hook; as
                            `delve-progress` by a script that says how far it is)
  render-sudoers            fills etc/sudoers.d/agent.template from site.env, checks disks exist
  wait-llama.sh             ExecStartPre: wait up to 120 s for llama-server /health
stt/
  delve-stt.cpp             speech to text for the backend (D-66): a Parakeet model from
                            whisper.cpp's libparakeet on the CPU, kept loaded; one JSON
                            line and the audio in, one line out, over a unix socket
  CMakeLists.txt            static, CPU-only build against a whisper.cpp checkout
  WHISPER_COMMIT            the whisper.cpp commit it is built and tested with
  fake_parakeet.cpp         a stand-in for the model, for tests/test_delve_stt.py
tts/
  delve_tts.py              speech for the backend (D-67): OmniVoice reads a text aloud in
                            the voice of voices/d06.wav, the language model on the GPU, the
                            audio tokenizer on the CPU; one JSON line in, one line and the
                            WAV out, over a unix socket; DELVE_TTS_FAKE=1 for the tests
  voices/d06.wav, d06.txt   the voice: a designed one (OmniVoice's voice design, "male,
                            middle-aged, very low pitch"), nobody's recording; its text
  requirements.lock         the venv exactly as measured (uv pip freeze)
  model-files.txt           the model's files and sizes (k2-fsa/OmniVoice at the measured revision)
  install.sh                Python, the venv, the model, the voices, the units (step 25)
wake/
  delve-wake                wakes the machine from another device of its LAN (D-69): one
                            stdlib Python file on a Raspberry Pi, behind `tailscale serve`,
                            three magic packets per request and a round more after 20,
                            60 and 120 s (cancelled before a power-off), whether the
                            machine is up (D-70), its own bearer token
  delve-wake.service        its hardened system unit (no capability, loopback only)
  wake.env.example          its settings (/etc/delve-wake/wake.env, 0600)
  install.sh                installs it on the Pi, with a new token the first time (step 27)
shell/
  delve-term.zsh            zsh hook (preexec / precmd): reports the commands that run
                            longer than 10 s; sourced from the operator's ~/.zshrc
etc/
  gai.conf.fragment         prefer IPv4 in getaddrinfo()
  ssh/sshd_config.d/        key-only SSH; 30-delve.conf: OpenSSH on 22 and 2222 (the app's terminal)
  sysusers.d/delve.conf     the backend's system user
  tmpfiles.d/delve-inbox.conf  the attachment inbox: 2750 delve:agent
  tmpfiles.d/delve-persona.conf  the personal profile's directory: 2750 delve:agent
  tmpfiles.d/delve-news.conf  the News feed list the backend writes: 2750 delve:agent
  tmpfiles.d/delve-notes.conf  the notes' mirror the backend writes: 2750 delve:agent (D-71)
  delve/helper.env.example  users and units the helper controls
  delve/desk.env.example    the desktop agent's token (the operator's ~/.config/delve/desk.env)
  sudoers.d/agent.template  smartctl whitelist with @DISK_n@ placeholders
  sddm.conf.d/20-delve-autologin.conf.example  the operator's session after a boot,
                            locked by hyprlock (D-69, step 27)
  tlp.d/50-delve-wol.conf   TLP leaves Wake-on-LAN alone (D-69, step 27)
llama/
  presets/                  one environment file per model for llama-server.service
                            (a Strata preset names a preset of `strata launch`, D-72;
                            a Maya one a config of Project Maya, D-73)
hermes/
  SOUL.md                   identity + "Operating rules"
  config.fragments.yaml     curated, secret-free excerpt of the agent's config.yaml
  cron/balaton-water.sh     idempotent creation of the water-level cron job
  cron/arch-updates.sh      idempotent creation of the package-update cron job
  cron/news.sh              idempotent creation of the News collector's cron job
  cron/news-text.sh         idempotent creation of the News article-text job (N1c)
  plugins/agentcards/       Hermes plugin: card schema, validator, JSONL store, tools
                            (publish_water_card, page_fetch, watch_manage, notes -
                            notes_tool.py, the user's notes, D-71), watchlib.py,
                            recipes.py (recipes on any page), render_page.py (headless
                            Chromium behind a filtering proxy; runs in its own venv),
                            newslib.py (the News collector: feeds -> batch files;
                            the article-text run), newstext.py (the article texts: Google
                            News links in the browser, robots.txt, the text; renderer's venv)
  scripts/water_level.py    no-agent cron script: lake gauge → `water` card (stdlib only)
  scripts/updates_check.py  no-agent cron script: checkupdates → `updates` card (stdlib only)
  scripts/news_collect.py   no-agent cron script: the News feeds → `cards/news/batch-*.json`
  scripts/news_texts.py     no-agent cron script: the wanted article texts → `cards/news/text-*.json`
ops/
  config-check.py           dump / verify the live config against the fragment
  deny-check.sh             run the deny matrix as the agent user
  post-boot-check.sh        full health check after a reboot
persona.example/           the format of the personal profile, with an invented person
systemd/
  llama-server.service      user unit for the model server (loads the active preset,
                            through delve-model-server)
  delve-backend.service     system unit for the backend, hardened (loopback only)
  delve-backend.service.d/  drop-ins: fcm.conf (outbound HTTPS), cards.conf (card store),
                            inbox.conf (attachment inbox), persona.conf (personal profile),
                            news.conf (the News feed list), notes.conf (the notes' mirror)
  delve-helper.socket, delve-helper@.service   socket-activated helper, one request each
  delve-helper-user@.socket, delve-helper-user@.service   the helper's side in a user's
                            own systemd (the operator, the agent), without a login session
  delve-smart.service, delve-smart.timer   reads the disks' SMART values every six hours
  delve-desk.service        user unit for the desktop agent (graphical session)
  delve-stt.socket, delve-stt.service   speech to text, started by the backend's first
                            request and kept running (D-66)
  delve-tts.socket, delve-tts.service   speech, started by the backend's first request,
                            the GPU's NVIDIA nodes allowed, exits after 15 idle minutes (D-67)
  hermes-gateway.override.conf  drop-in for the Hermes-generated gateway unit
  reference/                the generated unit, for reference only (not edited)
tests/
  test_*.py                 offline, stdlib-only tests (run in CI)
  fixtures/watch/           synthetic hardverapro / cinemacity pages + their generator
  deny-matrix.py, lib.sh, toolcall_test.py, longctx_test.py   on-host tests
  fixtures/                 recorded API protocol, runs, cards, toolsets, system samples (sanitized);
                            synthetic gauge table + its generator
site.env.example            host-specific values (disk ids) – copy to site.env
```

## Installation order

This is a record of a working setup, not a turnkey installer. Paths use
`/home/<operator>` for the inference user; host-specific values come from `site.env`.

1. **NVIDIA driver + CUDA**, then `llama.cpp` built from source at a pinned commit
   (CUDA, `sm_86;sm_89`). Model: Qwen3.8-27B, Unsloth UD-IQ4_XS GGUF.
2. **`systemd/llama-server.service`** as a user unit of the operator, `loginctl
   enable-linger`. The model and its settings are a **preset**: copy
   `llama/presets/qwen38-27b-iq4xs.env.example` to `~/.config/delve/llama/qwen38-27b-iq4xs.env`
   (fill in the paths) and
   `ln -sfn qwen38-27b-iq4xs.env ~/.config/delve/llama/active.env`; the unit loads whatever
   `active.env` points to. One file per model; the Delve app switches between them (D-49).
   The unit starts `bin/delve-model-server` (`install -m 0755 bin/delve-model-server
   ~/.local/bin/`), which runs llama-server - or, for a preset with `DELVE_ENGINE=strata`
   (`llama/presets/flashnext-strata-128k.env.example`), `strata launch` on the same port
   (D-72), or with `DELVE_ENGINE=maya` (`llama/presets/deepseek-maya-128k.env.example`)
   Project Maya's `maya.sh` (D-73). `DELVE_ORDER=<number>` in a preset places it in the
   app's list. Check: `curl -s 127.0.0.1:8080/health`.
3. **`agent` user** (no password, member of `systemd-journal`, linger), Hermes Agent
   installed into it (pinned version, "Blank Slate", custom OpenAI-compatible endpoint).
4. **Configuration:** apply the keys in `hermes/config.fragments.yaml`, then verify:
   `$PY -I ops/config-check.py --fragment hermes/config.fragments.yaml` (as `agent`,
   with the Hermes Python) → `N/N match`. Secrets go to `~agent/.hermes/.env` (0600).
5. **Gateway:** let Hermes generate its unit, then install
   `systemd/hermes-gateway.override.conf` as a drop-in and `bin/wait-llama.sh`.
6. **Plugin:** copy `hermes/plugins/agentcards/` to `~agent/.hermes/plugins/`,
   `hermes plugins enable agentcards`, restart the gateway.
7. **Behavioural rules:** `hermes/SOUL.md` → `~agent/.hermes/SOUL.md`.
8. **Cron:** `hermes/scripts/water_level.py` and `hermes/scripts/updates_check.py` →
   `~agent/.hermes/scripts/`, then `sh hermes/cron/balaton-water.sh` and
   `sh hermes/cron/arch-updates.sh` as `agent` (the latter needs `pacman-contrib`).
9. **Privileges:** copy `site.env.example` to `site.env`, fill in the disk ids, then
   ```sh
   bin/render-sudoers > /tmp/agent.sudoers && sudo visudo -cf /tmp/agent.sudoers \
     && sudo install -m 0440 -o root -g root /tmp/agent.sudoers /etc/sudoers.d/agent
   ```
10. **Host:** `etc/gai.conf.fragment`, `etc/ssh/sshd_config.d/10-no-password.conf`.
11. **Backend user and settings:**
    `sudo install -D -m 0644 etc/sysusers.d/delve.conf /etc/sysusers.d/delve.conf`
    (Arch has no `/etc/sysusers.d` by default), `sudo systemd-sysusers`; PostgreSQL role and database `delve` (peer auth over the
    unix socket, `listen_addresses = ''`); then `sudo bin/delve-env <dev.env>` writes
    `/etc/delve/env` (root:delve 0640) from a working development env file.
12. **Backend:** from a `delve-backend` checkout, `sudo deploy/install.sh` builds
    `/opt/delve/releases/<sha>`, migrates as `delve`, switches `/opt/delve/current` and
    installs the `delve` CLI wrapper (`sudo delve pair`). Then
    `systemd/delve-backend.service` → `/etc/systemd/system/`,
    `sudo systemctl enable --now delve-backend`; check
    `curl -s 127.0.0.1:8700/api/v1/health` and `systemd-analyze security delve-backend`.
13. **Phone access:** `sudo tailscale serve --bg --https=443 http://127.0.0.1:8700`
    (MagicDNS + HTTPS certificates enabled in the tailnet); the app pairs with a code from
    `sudo delve pair`.
14. **Push notifications (optional):** a Firebase project with an Android app
    (the app's application id); its service account key →
    `sudo install -D -o root -g delve -m 0640 <key>.json /etc/delve/fcm.json`; add
    `FCM_SERVICE_ACCOUNT_FILE=/etc/delve/fcm.json` and `FCM_PROJECT_ID=<id>` to
    `/etc/delve/env` (`bin/delve-env` keeps them on a later `FORCE=1` run); install
    `systemd/delve-backend.service.d/fcm.conf` → `/etc/systemd/system/delve-backend.service.d/`,
    `sudo systemctl daemon-reload && sudo systemctl restart delve-backend`; the startup log
    line says `"push": true`, and `systemd-analyze security delve-backend` stays about 1.2.
15. **Cards for the backend:** copy `hermes/plugins/agentcards/` to
    `~agent/.hermes/plugins/agentcards/` again (the store writes `cards/` as 0755 and
    `events.jsonl` as 0644 - the agent's home stays 0700) and restart the gateway; fix an
    existing install at once with
    `sudo chmod 0755 ~agent/.hermes/cards && sudo chmod 0644 ~agent/.hermes/cards/events.jsonl`;
    install `systemd/delve-backend.service.d/cards.conf` →
    `/etc/systemd/system/delve-backend.service.d/`, `daemon-reload`, restart the backend; its
    log says `"cards ingested"`.
16. **Privileged helper:** the backend's unit has no capabilities, no devices and its own
    user namespace, so `sudo` and `nvidia-smi` do not work from it. A root helper with fixed
    verbs (`llama.status|start|stop`, `llama.models`, `llama.select <preset>`,
    `hermes.status`, `gpu.status`, `host.status`, `agent.incidents`) answers one JSON line
    per connection on `/run/delve-helper.sock`
    (group `delve`, 0660). `agent.incidents` runs `hermes cron incidents` in the agent's user
    manager (`systemd-run --user`), so `HERMES_BIN` in
    `/etc/delve/helper.env` has to name the agent's `hermes` (`command -v hermes` as `agent`):
    ```sh
    sudo install -D -m 0755 bin/delve-helper /usr/local/lib/delve/delve-helper
    sudo install -m 0644 etc/delve/helper.env.example /etc/delve/helper.env   # set LLAMA_USER
    sudo install -m 0644 systemd/delve-helper.socket systemd/delve-helper@.service /etc/systemd/system/
    sudo systemctl daemon-reload && sudo systemctl enable --now delve-helper.socket
    sudo delve helper gpu.status      # from delve-backend: connects as the delve user
    ```
    The two user managers are asked through the helper's side in each of them (D-62): the
    same file, started by a socket as that user, so that no login session is opened per
    request (through the system manager, `--user -M <user>@`, every request is a PAM
    session - with gnome-keyring one error line in the journal each, some 14 000 a day
    here). Enable it for the llama user and the agent; without it the helper still works,
    the old way:
    ```sh
    sudo install -m 0644 systemd/delve-helper-user@.socket systemd/delve-helper-user@.service /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now delve-helper-user@"$USER".socket delve-helper-user@agent.socket
    sudo delve helper llama.status && sudo delve helper hermes.status
    journalctl -u 'delve-helper@*' -S -1min --no-pager | grep -c 'using -M'   # 0
    ```
    A failure on that side is one line of `journalctl -u 'delve-helper-user@*'`.

    **The machine's state (Delve C1, D-63):** four more verbs, all read-only.
    `units.status` lists the failed units of the system and of both user managers, and
    the units named in `/etc/delve/helper.env` whatever their state (`WATCH_UNITS`,
    `WATCH_UNITS_OPERATOR`, `WATCH_UNITS_AGENT`: full unit names separated by spaces);
    `journal.errors` groups the last 24 hours of the journal at priority `err` and worse
    by unit (messages cut to 200 characters, anything token-like masked);
    `journal.tail <scope:unit>` gives the last 50 lines of a watched or a failed unit and
    of no other; `disk.status` reads the mounted file systems, btrfs' allocation and
    error counters and every block device from `/proc` and `/sys`. After adding the three
    lines to `helper.env`:
    ```sh
    sudo install -D -m 0755 bin/delve-helper /usr/local/lib/delve/delve-helper
    sudo delve helper units.status | head -40
    ```

    **Package transactions (Delve C2, D-65):** `pacman.log <unix time>` gives the
    transactions of `/var/log/pacman.log` that started after that time (`0`: all the
    helper reads, the newest 200) - when, how each ended, the command, the packages with
    their versions; a scriptlet's output is not passed on, and a transaction that is still
    running comes with a later call. Nothing to configure; after installing the helper:
    ```sh
    sudo delve helper pacman.log "$(date -d '7 days ago' +%s)" | head -40
    ```

    **SMART (D-64):** the helper has no capability to ask a disk, so `disk.status` shows
    what `bin/delve-smart` leaves in `/run/delve-smart/smart.json`: a oneshot unit with
    `CAP_SYS_ADMIN` and `CAP_SYS_RAWIO` only, a few minutes after boot and every six
    hours. It needs `smartmontools`; a sleeping disk is not woken, serial numbers are not
    written:
    ```sh
    sudo install -D -m 0755 bin/delve-smart /usr/local/lib/delve/delve-smart
    sudo install -m 0644 systemd/delve-smart.service systemd/delve-smart.timer /etc/systemd/system/
    sudo systemctl daemon-reload && sudo systemctl enable --now delve-smart.timer
    sudo systemctl start delve-smart.service && python3 -m json.tool /run/delve-smart/smart.json | head -40
    ```

    **Actions (Delve C4, D-68):** five verbs without an argument change the machine -
    `hermes.restart` (the gateway, not waited for), `smart.refresh` (`delve-smart.service`
    out of turn), `pacman.cache_status` (a dry run of `paccache -rk2`: how many packages,
    how many bytes) and `pacman.cache_clean` (the same for real, in
    `delve-paccache.service`: the helper cannot write the cache), and `host.reboot` (ten
    seconds later, through the transient `delve-reboot.timer`); the last two say `busy`
    while pacman runs. `host.poweroff` (Delve W2, D-70) is `host.reboot`'s twin
    (`delve-poweroff.timer`); the two refuse each other while the other's timer waits.
    `host.status` also has the CPU's temperature. Needs pacman-contrib:
    ```sh
    sudo install -D -m 0755 bin/delve-helper /usr/local/lib/delve/delve-helper
    sudo install -m 0644 systemd/delve-paccache.service /etc/systemd/system/ && sudo systemctl daemon-reload
    sudo delve helper pacman.cache_status && sudo delve helper host.status
    ```
    Each request is one `delve-helper@….service` instance; its journal line is
    `verb=… result=… ms=…` (`journalctl -u 'delve-helper@*' -n 20`). If a verb fails with
    `permission denied` / `Operation not permitted`, run the same request without the
    unit's hardening to tell the two apart:
    `echo '{"verb":"llama.status"}' | sudo systemd-run --pipe --wait -q -p EnvironmentFile=/etc/delve/helper.env /usr/bin/python3 -I /usr/local/lib/delve/delve-helper`.
17. **Attachments:** images reach the model natively only with `model.supports_vision: true`
    in the agent's config (in `hermes/config.fragments.yaml`; restart the gateway after
    adding it). Files go to an inbox the backend writes and the agent reads: a setgid
    directory owned by `delve` with the agent's own group, so neither a new group nor a new
    login of `agent` is needed:
    ```sh
    sudo install -m 0644 etc/tmpfiles.d/delve-inbox.conf /etc/tmpfiles.d/
    sudo systemd-tmpfiles --create delve-inbox.conf
    sudo install -m 0644 systemd/delve-backend.service.d/inbox.conf /etc/systemd/system/delve-backend.service.d/
    sudo systemctl daemon-reload && sudo systemctl restart delve-backend
    sudo stat -c '%n %U:%G %A' /var/lib/delve-inbox      # delve:agent drwxr-s---
    ```
    The backend writes `<id>/<name>` (0750/0640 through its `UMask=0027`; inside its user
    namespace the group shows as 65534, on the host it is `agent`) and names the path in the
    run's instructions; the agent reads it with `read_file`, without approval.
18. **Watchers and page reading (Delve W):** copy `hermes/plugins/agentcards/` to
    `~agent/.hermes/plugins/agentcards/` again, apply the `compression` and
    `file_read_max_chars` keys of `hermes/config.fragments.yaml`, `hermes/SOUL.md` →
    `~agent/.hermes/SOUL.md`, restart the gateway; `/v1/toolsets` lists `agentcards` with
    `page_fetch` and `watch_manage`. A watcher is created from chat (`watch_manage`), which
    writes `~/.hermes/watches/<slug>.json`, `~/.hermes/scripts/watch_<slug>.py` and the cron
    job `watch:<slug>` (no-agent, `deliver: local`); its log is `~/.hermes/logs/watch.log`.
    The helper's `agent.cron.list|pause|resume|run` verbs (step 16) let the backend show and
    control them: reinstall `bin/delve-helper` and check `sudo delve helper agent.cron.list`.
    **Any page (W5):** `sudo pacman -S chromium`, then as the agent user
    `python3 -m venv ~/.hermes/delve-render/venv && ~/.hermes/delve-render/venv/bin/pip
    install playwright` (no `playwright install`: the system Chromium is used). Check:
    `page_fetch` with `mode=structure` on a public page returns numbered candidates; on a
    JavaScript page it says `"rendered": true`. Without the venv everything else works and
    rendering fails with `render_unavailable`.
19. **Terminal (Delve T, SSH on 2222):** on the tailnet address port 22 is answered by
    Tailscale SSH, so the app's terminal uses the real OpenSSH on 2222 (D-48):
    ```sh
    sudo install -m 0644 etc/ssh/sshd_config.d/30-delve.conf /etc/ssh/sshd_config.d/
    sudo sshd -t && sudo systemctl reload sshd
    sudo sshd -T | grep -i '^port '            # 22 and 2222
    sudo firewall-cmd --get-zone-of-interface=tailscale0   # trusted; no 2222 in public
    ```
    The app creates its key and shows one line to copy (More → Settings → Terminal); paste
    it into `~/.ssh/authorized_keys` of the operator from another session (Termux over
    Tailscale SSH on 22). The line keeps
    `from="100.64.0.0/10",no-agent-forwarding,no-X11-forwarding,no-port-forwarding`. The app
    pins the host key on first use (compare with
    `ssh-keyscan -p 2222 -t ed25519 127.0.0.1 | ssh-keygen -lf -`) and starts
    `env LANG=en_US.UTF-8 tmux -u new-session -A -s <name>` (an exec channel has no locale);
    the same session is reachable on the desktop with `tmux attach -t <name>`.
20. **Desktop agent (Delve DA2, the phone's notifications on the desktop):** needs a
    notification daemon in the session (`busctl --user status
    org.freedesktop.Notifications`). `sudo install -m 0755 bin/delve-desk
    /usr/local/lib/delve/delve-desk`; `sudo delve token create --name desk --role desk`
    prints the agent's token once; `install -D -m 0600 etc/delve/desk.env.example
    ~/.config/delve/desk.env` and put the token in it; check with
    `(set -a; . ~/.config/delve/desk.env; python3 -I bin/delve-desk --check)` - it names
    the daemon, asks the backend once, says where it keeps the apps' icons
    (`$XDG_RUNTIME_DIR/delve-desk`, D-55) and shows a test notification for 3 seconds. Then
    `install -D -m 0644 systemd/delve-desk.service
    ~/.config/systemd/user/delve-desk.service`, `systemctl --user daemon-reload`,
    `systemctl --user enable --now delve-desk.service`; `journalctl --user -u delve-desk
    -n 5` says `started: asking http://127.0.0.1:8700`. The unit belongs to the graphical
    session: it runs while the operator is logged in and has nothing to show otherwise
    (D-52..D-55).
21. **Personal profile (Delve P1):** what the agent is told about the person it works for
    lives in `/var/lib/delve-persona` - in no repository. The backend writes it (the app
    edits it there), the agent reads it through its group, like the inbox:
    ```sh
    sudo install -m 0644 etc/tmpfiles.d/delve-persona.conf /etc/tmpfiles.d/
    sudo systemd-tmpfiles --create delve-persona.conf
    sudo install -m 0644 systemd/delve-backend.service.d/persona.conf /etc/systemd/system/delve-backend.service.d/
    sudo systemctl daemon-reload && sudo systemctl restart delve-backend
    sudo stat -c '%n %U:%G %A' /var/lib/delve-persona /var/lib/delve-persona/topics   # delve:agent drwxr-s---
    ```
    Start from your own files in the format of `persona.example/` (an invented person):
    `sudo install -o delve -g agent -m 0640 profile.md /var/lib/delve-persona/` and
    `sudo install -o delve -g agent -m 0640 topics/*.md /var/lib/delve-persona/topics/`.
    A chat started after that gets the core in its instructions and the list of topic
    files; a chat that is already running keeps what it started with (D-56, D-57).
22. **News (Delve N1):** an hourly no-agent job reads the feeds the backend lists and
    hands the new items back as batch files; the backend scores and stores them (D-58).
    The list of feeds and topics says what the operator reads - it lives in the backend's
    database and in `/var/lib/delve-news`, in no repository:
    ```sh
    sudo install -m 0644 etc/tmpfiles.d/delve-news.conf /etc/tmpfiles.d/
    sudo systemd-tmpfiles --create delve-news.conf
    sudo install -m 0644 systemd/delve-backend.service.d/news.conf /etc/systemd/system/delve-backend.service.d/
    sudo systemctl daemon-reload && sudo systemctl restart delve-backend
    ```
    Copy `hermes/plugins/agentcards/` to `~agent/.hermes/plugins/` and
    `hermes/scripts/news_collect.py` to `~agent/.hermes/scripts/`, restart the gateway, then
    `sh hermes/cron/news.sh` as `agent`. The backend writes `sources.json` once it has
    sources (`sudo delve news import < news.json`, the format in the backend's
    `deploy/news.example.json`); until then a run does nothing. Check with
    `python3 -I ~/.hermes/scripts/news_collect.py --dry-run` as `agent` and
    `ls ~agent/.hermes/cards/news/`.

    **Article texts (N1c):** the backend lists the stories it wants a text of in
    `/var/lib/delve-news/wanted.json`; a second no-agent job (`news-text`, at :47) opens
    their Google News links in the renderer's browser up to the publisher's address,
    reads robots.txt with the `delve-news` token, fetches the page and extracts the text,
    and writes `cards/news/text-*.json` for the backend (D-59). It needs trafilatura in
    the renderer's venv (step 18) and its files: as `agent`
    ```sh
    ~/.hermes/delve-render/venv/bin/pip install trafilatura
    ```
    copy `hermes/plugins/agentcards/` (with `newstext.py`) and
    `hermes/scripts/news_texts.py` again, then `sh hermes/cron/news-text.sh`. Check with
    `python3 -I ~/.hermes/scripts/news_texts.py --dry-run` (what would be fetched) and,
    after a run, `tail ~/.hermes/logs/news.log` (`texts: N of M asked (ok …)`). Without
    the venv the job logs `render_unavailable` and the stories wait.
23. **Terminal reports (Delve T6, D-60):** needs the desktop agent's token (step 20) and a
    backend of API 25. `sudo install -m 0755 bin/delve-term /usr/local/lib/delve/delve-term`,
    `sudo ln -sf /usr/local/lib/delve/delve-term /usr/local/bin/delve-progress`,
    `sudo install -D -m 0644 shell/delve-term.zsh /usr/local/share/delve/delve-term.zsh`;
    check with `/usr/local/lib/delve/delve-term --check` (`settings: ok`, `backend: ok`).
    Then the last line of `~/.zshrc`:
    `[[ -r /usr/local/share/delve/delve-term.zsh ]] && source /usr/local/share/delve/delve-term.zsh`.
    Every new interactive zsh takes part from then on (tmux panes that are already open:
    `source ~/.zshrc` in them, or `tmux kill-server` and open them again). Try it:
    `sleep 25` - the Delve apps list it after 15 seconds, the phone is told when it ends;
    `sh -c 'for i in 1 2 3; do delve-progress $i/3; sleep 8; done'` shows its progress.
    Programs one sits in front of (editors, pagers, `ssh`, `git log`, a followed log) are
    never reported; add your own before or after the `source` line:
    `DELVE_TERM_IGNORE+=("flutter run" "npm run dev")`. `DELVE_TERM_OFF=1` turns it off
    in one shell. A command typed with a leading space is reported without its text.
24. **Speech recognition (Delve V3a, D-66):** the phone's own recognizer has no Hungarian,
    so the app sends a spoken question to the backend, and the backend to `delve-stt` on
    this machine: NVIDIA's Parakeet TDT 0.6B v3 through whisper.cpp's libparakeet, on the
    CPU (no VRAM), loaded by the first request and kept in memory (about 1.3 GB). It is
    built statically, CPU only, against whisper.cpp at the commit in `stt/WHISPER_COMMIT`
    (about a minute); the model is the one `stt-bench` measured
    (`https://huggingface.co/ggml-org/parakeet-GGUF`, `ggml-parakeet-tdt-0.6b-v3-f16.bin`):
    ```sh
    git -C ~/src/whisper.cpp fetch -q origin && git -C ~/src/whisper.cpp checkout -q "$(cat stt/WHISPER_COMMIT)"
    cmake -S stt -B ~/src/delve-stt-build -DWHISPER_DIR="$HOME/src/whisper.cpp" && cmake --build ~/src/delve-stt-build -j --target delve-stt
    sudo install -D -m 0755 ~/src/delve-stt-build/delve-stt /usr/local/lib/delve/delve-stt
    sudo install -D -m 0644 ~/models/whisper/ggml-parakeet-tdt-0.6b-v3-f16.bin /usr/local/share/delve-stt/ggml-parakeet-tdt-0.6b-v3-f16.bin
    sudo install -m 0644 systemd/delve-stt.socket systemd/delve-stt.service /etc/systemd/system/
    sudo systemctl daemon-reload && sudo systemctl enable --now delve-stt.socket
    ```
    Check it alone with a recording (`--file` answers once, without the socket):
    `~/src/delve-stt-build/delve-stt --model ~/models/whisper/ggml-parakeet-tdt-0.6b-v3-f16.bin --threads 8 --file sample.wav`,
    and through the socket as the backend would (backend API 30): `sudo delve stt < sample.wav`.
    `journalctl -u delve-stt` says `ready: model … loaded in … ms` once and
    `transcribe seconds=… ms=… chars=…` per request - never the text; nothing is written
    to disk. The service has no network, a dynamic user and no writable path; a crash or a
    failed start costs one request, the socket starts it again. To see it in the app's
    Machine view, add `delve-stt.socket` to `WATCH_UNITS` in `/etc/delve/helper.env`.
    Words the model hears wrong (a name, `llama-server`) are corrected by the backend
    (`/etc/delve/stt-fixes.conf`, see the backend's README, "Speech recognition").
25. **Speech (Delve V3c, D-67):** the backend reads the assistant's answers aloud through
    `delve-tts` on this machine: OmniVoice (k2-fsa, Apache 2.0) in the voice of
    `tts/voices/d06.wav` - a voice designed with OmniVoice itself, nobody's recording. The
    language model runs on the RTX 4070 SUPER (about 1.4 GB, next to the presets; never
    past the card's free memory minus 1.5 GB for the desktop), the audio tokenizer on the
    CPU (8 threads, about 4.6 GB of RAM while loaded). The first `load` or `speak` loads it
    (3-9 s), 15 idle minutes or the backend before it starts `llama-server` unload it. When
    the model does not fit next to the loaded preset (the large ones), it answers `busy`
    and the app speaks with the phone's own voice. Its Python lives outside `/home`
    (the service may not see `/home`); the model is a plain copy of the measured Hugging
    Face snapshot, so nothing can be fetched while it runs (`USE_HUB_KERNELS=NO`, offline,
    no network). The first install downloads about 4 GB (torch with CUDA) into root's uv
    cache:
    ```sh
    sudo tts/install.sh --uv "$(command -v uv)" --model ~/.cache/huggingface/hub/models--k2-fsa--OmniVoice/snapshots/3fc979d1cd72492cd679c5ac2611e0d7ac047ba1
    ```
    Check it alone first, as the operator (`--say` speaks once into a file, without the
    socket; the llama-server may run):
    `/usr/local/lib/delve/tts-venv/bin/python -I -B /usr/local/lib/delve/delve_tts.py --model /usr/local/share/delve-tts/omnivoice --voice /usr/local/share/delve-tts/voices/d06.wav --say "Jó estét, ez a Delve hangja." --out /tmp/d06.wav`,
    then through the socket as the backend does (backend API 31): `sudo delve tts --health`,
    `sudo delve tts "Jó estét!" > /tmp/hello.wav`. `journalctl -u delve-tts` says
    `ready: omnivoice loaded in … ms, …, vram … MiB` once per load and
    `speak chars=… seconds=… ms=…` per request - never the text. Another voice: a WAV of
    5-15 s at 24 kHz with its exact text in a `.txt` next to it, under
    `/usr/local/share/delve-tts/voices/`, and `TTS_VOICE` in a drop-in
    (`systemctl edit delve-tts.service`). Updating: run `tts/install.sh` again (the venv
    only with `--rebuild-venv`, after changing `tts/requirements.lock`). If CUDA does not
    start inside the sandbox (the journal says `no CUDA device is visible`), loosen one
    setting at a time in a drop-in - `PrivateUsers=no` first, then `SystemCallFilter=` -
    and note what it took. To see it in the app's Machine view, add `delve-tts.socket` to
    `WATCH_UNITS` in `/etc/delve/helper.env`.
26. **Reboot without logging in**, connect over SSH, run `ops/post-boot-check.sh`.
27. **Waking the machine (Delve W1, D-69):** when the machine is off, so is the backend;
    a Raspberry Pi wired to the same LAN wakes it, the app asks the Pi over the tailnet.
    - **The machine.** The wired card keeps Wake-on-LAN through NetworkManager, and has it
      at once:
      `nmcli connection modify "<the wired connection>" 802-3-ethernet.wake-on-lan magic`,
      `sudo ethtool -s <iface> wol g`; `ethtool <iface>` says `Wake-on: g`. With TLP
      installed, copy `etc/tlp.d/50-delve-wol.conf` to `/etc/tlp.d/` (TLP turns
      Wake-on-LAN off at every start unless told not to; `sudo ethtool <iface>` after a
      reboot still says `g`). In the board's
      setup (ASUS: Advanced → APM Configuration): ErP Ready **Disabled**, Power On By
      PCI-E **Enabled**, Restore AC Power Loss **Power On** (it only acts after the power
      was really gone). After `systemctl poweroff` the card's link light stays on.
    - **The Pi.** Raspberry Pi OS Lite (64-bit), an SSH key, wired to the router, Tailscale
      in the same tailnet (`curl -fsSL https://tailscale.com/install.sh | sh`,
      `sudo tailscale up`). Copy `wake/` to it and run, with the machine's MAC:
      `sudo sh wake/install.sh <MAC>` - it installs `delve-wake`, writes
      `/etc/delve-wake/wake.env` with a new token (the broadcast address is the Pi's LAN
      `brd`), starts the unit and puts `tailscale serve --bg --https=443
      http://127.0.0.1:8790` in front of it. Check from the Pi with the machine off:
      `(set -a; . /etc/delve-wake/wake.env; set +a; python3 -I
      /usr/local/lib/delve-wake/delve-wake --send)` - the machine starts. A wake asked
      over HTTP is sent again 20, 60 and 120 s later (`DELVE_WAKE_FOLLOW_UPS`), so one
      pressed while the machine is still shutting down is not lost. After changing
      `wake/`: copy it again and run `sudo sh wake/install.sh` (the settings are kept).
    - **On and Off (Delve W2, D-70).** The app shows the machine's state from the Pi:
      `sudo sh wake/install.sh --probe <the machine's LAN address>:22` adds
      `DELVE_WAKE_PROBE` to the Pi's wake.env (the address should be fixed: a DHCP
      reservation on the router), and `GET /api/v1/power` answers `up` / `down` from a TCP
      connection to the machine's sshd. Check from the Pi: `(set -a; . /etc/delve-wake/wake.env;
      set +a; python3 -I /usr/local/lib/delve-wake/delve-wake --probe)` says `up` with the
      machine on and `down` after `systemctl poweroff`. The backend powers the machine off
      with the helper's `host.poweroff` and first cancels the waker's follow-ups
      (`POST /api/v1/wake/cancel`), so a power-off right after a wake stays off.
    - **The backend** gives the app the waker's address and token (backend API 33):
      `DELVE_WAKE_URL=https://<the Pi's tailnet name>` and `DELVE_WAKE_TOKEN=<the token in
      the Pi's wake.env>` in `/etc/delve/env`, then `sudo systemctl restart
      delve-backend`. The app keeps them while the machine is up, and shows **Wake** when
      it no longer answers.
    - **The session.** For the remote desktop the operator's session has to run: copy
      `etc/sddm.conf.d/20-delve-autologin.conf.example` to
      `/etc/sddm.conf.d/20-delve-autologin.conf` (`User=`, `Session=` from
      `ls /usr/share/wayland-sessions/` - with uwsm, `hyprland-uwsm.desktop`), copy
      `bin/delve-autolock` to `~/.local/bin/` and add `exec-once =
      ~/.local/bin/delve-autolock` to the Hyprland user config (the part an update of the
      dotfiles keeps). After a boot the screen shows the lock; a manual login is not
      locked. It is unlocked over VNC, or with `pkill -USR1 hyprlock` over SSH when the
      VNC keyboard does not reach the lock.
    - **The test:** `systemctl poweroff`, Wake in the app (or the `--send` above), the boot
      push, the app connects, VNC shows the lock, unlock. `journalctl -u delve-wake` on the
      Pi has one line per wake, with who asked.
28. **Notes (Delve J, D-71):** the user's notes live in the app and the backend
    (delve-backend J1); the backend mirrors the live ones for the agent, and the agent's
    `notes` tool reads them and adds, ticks and moves - never deletes:
    ```sh
    sudo install -m 0644 etc/tmpfiles.d/delve-notes.conf /etc/tmpfiles.d/
    sudo systemd-tmpfiles --create delve-notes.conf
    sudo install -m 0644 systemd/delve-backend.service.d/notes.conf /etc/systemd/system/delve-backend.service.d/
    sudo systemctl daemon-reload && sudo systemctl restart delve-backend
    sudo stat -c '%n %U:%G %A' /var/lib/delve-notes /var/lib/delve-notes/notes   # delve:agent drwxr-s---
    ```
    Then copy `hermes/plugins/agentcards/` to `~agent/.hermes/plugins/agentcards/` again
    and `hermes/SOUL.md` to `~agent/.hermes/SOUL.md` (rule 6), and restart the gateway;
    `/v1/toolsets` lists `notes` under `agentcards`. The tool's events go to
    `~agent/.hermes/cards/notes.jsonl`, which the backend reads through the card
    directory's mount (`cards.conf`). **The test:** a note in the app, then in a chat
    "mit írtam fel …?" - the agent finds it; "írd fel a tejet a bevásárlólistára" - the
    phone shows it within seconds, with the agent's mark.

## Tests

| Test | Where | What it proves |
|---|---|---|
| `tests/test_agentcards.py` | CI + host | plugin tool: validation, event building, JSONL store (temp dir) |
| `tests/test_delve_helper.py` | CI + host | privileged helper: request parsing, verb whitelist, job-id argument rules, exact commands, `systemctl show` / `nvidia-smi` / `hermes cron incidents` / `jobs.json` / `/proc` parsing on the samples in `tests/fixtures/system/`; the user side (D-62): its request rules, a verb through a real unix socket, the `-M` route without it; the machine's state (D-63): failed and watched units per scope, the journal's errors grouped, which unit's journal may be read, `disk.status` on a made-up `/proc` and `/sys`; package transactions (D-65): `pacman.log` on a hand-written log, what is left out, the bounds of the answer; the actions (D-68): exact commands, the dry run's numbers, the refusals while pacman runs, the CPU's sensor on a made-up `/sys`; `host.poweroff` (D-70): its exact command, asked twice, a failure, a reboot and a power-off refusing each other |
| `tests/test_delve_smart.py` | CI + host | SMART summary (D-64): the scan, an NVMe and an ATA document, a disk that cannot be opened, a sleeping disk keeping its last values, no serial number in the file |
| `tests/test_delve_desk.py` | CI + host | desktop agent: the exact `busctl` argv of the two verbs, text shown and not interpreted (leading dash, markup, control characters, lengths), replace and close by id, bad commands, the loopback-only setting, the backend's answers, the loop's pauses, nothing of a notification in the log |
| `tests/test_delve_term.py` | CI + host | terminal reports: the loopback-only setting and the environment file, the bodies of `running` / `done` / `progress` (`37/120`, `45%`, a note), a backend that is away or refuses is silent and exit 0, `delve-progress` without `DELVE_JOB` does nothing; with a zsh: which command lines are not reported, and a real interactive shell on a pty against a recording backend (nothing under the floor, the heartbeat, the end with exit code and duration, no text for a leading space, the command's own progress under the hook's id, the prompt's other hooks still see `$?`, no job-control noise) |
| `tests/test_delve_stt.py` | CI (stt job) + host | speech to text (D-66), with `delve-stt-fake` (the program with a stand-in for the model): the health answer, WAV at 8 / 16 / 44.1 / 48 kHz mono and stereo reaching the model as 16 kHz samples, the text tidied and in UTF-8, silence as an empty text, the length and size limits (the client still gets its answer), bad request lines, short and long bodies, audio that does not decode, a stalled client, nothing of the text in the log, the idle exit, the socket from systemd (fd 3), refusing to start without a socket or a model |
| `tests/test_delve_tts.py` | CI + host | speech (D-67), the real program with a tone instead of the model (`DELVE_TTS_FAKE=1`, no torch): the health answer that loads nothing, a WAV whose length follows the text, `load` once, `busy` when the card's free memory is short (the reserve and the need), bad and too long requests, a failed generation costing one answer, a stalled client, requests waiting for a load, nothing of the text in the log, the idle exit, `unload` answering then exiting, the socket from systemd (fd 3), refusing to start without a socket, a model or the voice's text, `--say` into a file |
| `tests/test_delve_wake.py` | CI + host | the waker (D-69): the MAC and the 102-byte magic packet, the settings and their refusals (a short token, a non-loopback listener, a broadcast that cannot reach the LAN, follow-ups that do not grow), three rounds per wake and none again within ten seconds, the follow-ups (sent after the answer, stopped by the next wake, none for a repeat, a failed one logged and the next still sent, none from the command line), a failed send keeping no state, who asked as the journal gets it, the HTTP side on the loopback (the token, 401 / 404 / 405 / 411 / 413, keep-alive), the real UDP sender on the loopback; the power probe and the cancel (D-70): the probe's settings and refusals (not a LAN address), up for connected / refused and down for a timeout / no route, the answer kept three seconds, 404 `not_configured` without it, the real probe on the loopback, a cancel stopping the follow-ups that are left (all, the rest, none) and a wake after it starting them again, both over HTTP with their 401 / 405, `--probe` |
| `tests/test_notes_tool.py` | CI + host | the notes tool (D-71): the backend's mirror read (the fixture is written by delve-backend's own writer, invented notes) - folders, search without accents, a note with its items; the events it appends (create, append, check, move) and their fields; what it refuses (no delete, no rewrite, no folder; unknown notes, folders and items, two items matching); a note it just made known before the mirror has it; the events file readable by the backend, the cards' line limit unchanged |
| `tests/test_updates_check.py` | CI + host | `checkupdates` parser on a real 44-package output, `updates` payload validator |
| `tests/test_water_schema.py` | CI + host | `water` payload validator: ranges, types, time window, unknown fields |
| `tests/test_water_level.py` | CI + host | gauge table parser against the synthetic fixture + 13 malformed variants |
| `tests/test_watch.py` | CI + host | watchers: public-address guard (incl. redirects), hardverapro / cinemacity / generic parsers on synthetic pages, filters, config rules, the run cycle (baseline, new items, cap, errors, `watch_*` cards), `page_fetch`, `watch_manage` against a fake Hermes cron |
| `tests/test_news.py` | CI + host | News collector: the sources file, RSS 2.0 / RSS 1.0 / Atom parsing (a DTD refused), Google News titles and publishers, URL normalisation, the time window, the run cycle (due sources, 304, a 429 with `Retry-After`, seen items, the time budget, removed sources), the batch file and the state, real HTTP on the loopback with the public-address guard on the feed and on a redirect |
| `tests/test_newstext.py` | CI + host | News article texts: `wanted.json`, the id:try marks, the run with a stand-in worker (texts file, state, missing venv, bad answer, busy renderer, a hung run cut with what it had done, the watchdog), the worker on loopback servers (robots.txt with `delve-news`: rules, refusal, unreachable, cache; the text of `<article>`, too little text, HTTP errors, a 403 tried in the browser); with Playwright and a Chromium the Google News step for real (script redirect, consent page, a dead end, a page that keeps reopening WebSockets, the publisher's page never loaded by the browser) |
| `tests/test_recipes.py` | CI + host | recipes: selectors, JSON paths, recipe validation, list / JSON / condition extraction, the candidate finder on synthetic list / `__NEXT_DATA__` / product / API / JavaScript-shell pages, robots.txt (rules, 4xx, unreachable, cache), the run cycle (baseline, `recipe_empty`, recipe change, condition edges), `watch_manage` with candidates and the preview gate, the renderer wrapper; with Playwright and a Chromium also `render_page.py` itself (a JavaScript-built list, its API captured, a redirect and a fetch to loopback refused) |
| fixture reproducibility | CI | `make_tohid_synthetic.py` and `make_watch_synthetic.py` regenerate byte-identical fixtures |
| script dry-run | CI | `water_level.py --dry-run` and `updates_check.py --dry-run` produce valid v1 `water` / `updates` events |
| gitleaks (push range; full history weekly and on demand) | CI | no secrets in any commit |
| `ops/deny-check.sh` → `tests/deny-matrix.py` | host | 19 commands × expected outcome through Hermes' own matcher (`pass` / `appr` / `deny` / `hard`) |
| `tests/lib.sh` | host | replay of the API protocol cases (run, approve, deny, timeout, stop, sessions) |
| `tests/toolcall_test.py`, `tests/longctx_test.py` | host | tool-calling reliability and long-context speed against `llama-server` directly |
| `ops/post-boot-check.sh` | host | after a real reboot: units, GPUs, health, plugin, cron, routing, open incidents, one live run |

The offline tests use only the standard library and run from any directory:

```sh
for t in test_water_level test_water_schema test_agentcards test_delve_helper test_delve_smart test_delve_desk test_delve_term test_delve_tts test_delve_wake test_updates_check test_watch test_recipes test_news test_newstext; do python3 -I tests/$t.py; done
```

`tests/test_delve_stt.py` needs a build with the stand-in model (it skips without one):

```sh
cmake -S stt -B /tmp/stt -DWHISPER_DIR="$HOME/src/whisper.cpp" -DDELVE_STT_TEST=ON && cmake --build /tmp/stt -j --target delve-stt-fake
DELVE_STT_FAKE=/tmp/stt/delve-stt-fake python3 -I tests/test_delve_stt.py
```

The on-host tests need the live Hermes install (its Python and modules) or the running
model server, so they are not part of CI.

### Repository hygiene

- A versioned pre-commit hook (`.githooks/pre-commit`, enabled with
  `git config core.hooksPath .githooks`) blocks a commit on any of: a local denylist
  kept **outside** the repo (addresses, account names, disk serials, home paths),
  any 64-hex-character string (the API key format), or a gitleaks finding.
- Host-specific values are placeholders (`@DISK_1@`, `%h`, `$HOME`, `/home/<operator>`)
  filled from a git-ignored `site.env`. Rendered output must be **byte-identical** to
  the live file.
- Recorded fixtures were collected in a staging directory outside the repo, scanned as
  a whole, and sanitized before import. Third-party page content is not stored; the
  parser is tested against a generated look-alike.

## Regression checklist

Run after any Hermes, `llama.cpp`, kernel or NVIDIA/CUDA update:

1. `ops/deny-check.sh` → 19/19.
2. `/health` reports the expected Hermes version; capabilities unchanged.
3. `hermes plugins doctor agentcards`; `/v1/toolsets` lists `agentcards` enabled with
   `publish_water_card`, `page_fetch`, `watch_manage`; `watch_manage action=list` answers
   (it calls Hermes' `tools.cronjob_tools.cronjob` in-process - an internal entry point).
4. `tools.tool_search.enabled` is still `"off"`; a card run takes one tool round.
5. Protocol cases via `tests/lib.sh`, compared with `tests/fixtures/protocol/`.
6. `toolcall_test.py`, `longctx_test.py` against the model server.
7. Real reboot + `ops/post-boot-check.sh` → no failed units, `open incidents: 0`.
8. `hermes doctor`.
9. Offline tests + `water_level.py --dry-run --force`.
10. Cron job active, a manual run `succeeded`, no open incidents.
11. `ops/config-check.py --fragment …` → all keys match; rendered sudoers byte-identical.
12. After a Chromium or Playwright update: `tests/test_recipes.py` and
    `tests/test_newstext.py` as the agent user with `~/.hermes/delve-render/venv/bin/python`
    (the live renderer and Google News tests run, not skip).
13. After an NVIDIA driver or CUDA update: `sudo delve tts --health` and
    `sudo delve tts "Jó estét!" > /tmp/hello.wav` - the voice still starts CUDA inside its
    sandbox (`journalctl -u delve-tts`: `ready: omnivoice loaded …`).

## Measurements

Two GPUs, layer split 11:6 (RTX 4070 SUPER 12 GB on PCIe Gen4 x16, also driving the
desktop; RTX 3050 8 GB on a chipset x4 slot), 64K context, q8_0 KV cache, one slot.

| Metric | Value |
|---|---|
| Generation, short context | ~20 tok/s |
| Generation at ~50K context | 15.7 tok/s |
| Prompt processing | ~1100–1270 tok/s |
| Cold start of the model at boot | ~9 s |
| Card run, all tools eager | 17.1K input tokens, 1 tool round |
| Same run with Hermes Tool Search | 34.5K input tokens, 3 tool rounds → Tool Search disabled |

## Known limitations

- **One slot.** `-np 1` is required to give a single session the 64K context Hermes
  needs; agent-mode cron jobs and interactive runs compete for it. The water-level job
  is deliberately no-agent and uses no LLM.
- **The 27B model is good at short, well-scoped tasks** and weaker in long tool chains,
  and it may alter a requested command or value despite instructions. Hence few steps,
  eager tools, strict validation and the behavioural rules.
- **The deny list matches strings**, not semantics. It is tested, but it is not a
  security boundary.
- **Pinned versions.** Hermes and `llama.cpp` are updated deliberately, followed by the
  regression checklist.
- **Watchers scrape pages.** A layout change of a watched site makes its watcher fail
  with exit code 2 (an error `watch_run` card and a cron incident), never with made-up
  items; `hardverapro` only reads the first result page (robots.txt forbids paging).
- **The data source is a scraped HTML table.** A format change makes the script fail
  with exit code 2, which opens a Hermes cron incident instead of publishing bad data.
- **Watchers on any page read the first screen of one URL.** No login, no captcha, no
  infinite scrolling or paging; a site that redesigns its page breaks the recipe
  (`recipe_empty`, fixed from chat with a new candidate).

- **Waking needs the Pi and the power.** A hung machine is not woken (no watchdog), a
  machine without power is not either - with "power on after power loss" it starts by
  itself when the power comes back. The waker answers only on the tailnet.
- **"Up" means the machine's sshd answers on the LAN** (D-70). A machine that hangs with
  its network still up reads as up; one whose firewall drops the port reads as down.

## License

[MIT](LICENSE). Hermes Agent is MIT-licensed as well; Qwen model weights and
`llama.cpp` are under their own licenses.
