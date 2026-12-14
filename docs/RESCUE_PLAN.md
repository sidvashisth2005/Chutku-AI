# Rescue plan (2026-12-14)

> Approved by the owner on 2026-12-14. Work the first open tick at the end; the master plan's rules
> (docs/BEST_ASSISTANT_PLAN.md §3) still apply.


## Context

The owner stopped using Chutku day to day. The real logs back this up.

- **Real use has stopped.** The last turn the owner made himself was on **2026-11-20**. Every turn since then is one of two automations: the daily 16:00 "open whatsapp" and the 08:00 morning brief "aaj ka weather, news aur meri reminders batao". No commits since 2026-11-13.
- **The checks say everything is fine.** The scoreboard reports "Daily 30: 25/25 (100%)" for the last 14 days because it counts those automations as owner use. The morning brief is logged as "done" even when it says "weather: not done".
- **35-day results** (`scripts/scoreboard.py --days 35`):
  - `message.send` **0/14**
  - Spotify playlist 20/30
  - `desktop.do` 22/32
  - `apps.launch` 101/114
  - p90 latency 27 s
- **Voice lies and answers noise.** Gemini Live says things it never did ("Udayashri ka chat khol diya", "Phone control on kar diya", "Done! 6:30 ka alarm"). It also replies to misheard noise ("Tá de aberto.", "Bitch, you so gay.", "100").
- **Hangs and an unresponsive hotkey.** There were 10 hang dumps in 7 days. The guard kills the core after **5 s** without a heartbeat, and the core comes back paused.
  - Startup does everything at once: Whisper re-hashes its 483 MB model, Kokoro loads, know_me walks media folders, OCR warms up.
  - The presence windows poll `/api/presence` every 100–400 ms. Each poll builds `ActionControl` and touches the disk.
  - 724 aborted-connection tracebacks are formatted under the logging lock.
  - If Ctrl+Alt+Space fails to register, nobody is told and it is never retried.
  - Every press while offline first speaks "internet nahi mil raha…" and only then listens.
- **Offline voice is poor.**
  - `models/wake/oye_chutku.npz` is missing, so the room listener runs Whisper small (CPU, 6 threads, `language="en"`) 250–2,100 times a day.
  - The preference is `stt_language: "en"` and `beam_size=1`, while the owner speaks Hindi/Hinglish.
  - Kokoro speaks Roman Hinglish with English phonemes.
- **Wrong or lying results:**
  - "open 'KitKat' chat inside 'Locked' whatsapp chats" ran `apps.launch` only, with status **done**.
  - "in 4 hours type continue… without asking" got "Unknown mode or origin". `scheduled.MODES` lacks `trusted`, the mode "without asking" sets.
  - `message.send` 0/14: all 14 failures were on 2026-11-09, before the current-chat fix. It has not been tried since.
  - "set an alarm" got "I don't have a clock tool", although `reminder.set` exists.
  - Weather picks a random city from IP geolocation each day. An `ipwho.is` error is reported as "No internet connection" (`tools/internet.py:328-334`). Late morning briefs run before Wi-Fi is up.
  - "save on desktop" writes `C:\Users\siddh\Desktop`, which is not the visible (redirected) Desktop.
  - `apps.launch` passes on any new window (no executable check).
  - The WhatsApp emoji check passes on any pixel change.
- **Phone remote control is off.** `data/remote.json` has `enabled: true, control_allowed: false`. Ctrl+Alt+Shift+P, "remote band karo", the tray and the Funnel watchdog all persist "off".

**Intended outcome:**
- The hotkey answers in under 1 s.
- Voice understands Hinglish.
- Nothing is reported done unless it is done.
- The everyday tasks (apps, WhatsApp, reminders/alarms, weather, files, scheduling) work.
- Phone control is always on.
- The checks measure the truth and run fast.

**Owner decisions (2026-12-14):**
- The wake word is off by default. Ctrl+Alt+Space and the presence button are the way in.
- Offline STT is auto en/hi.
- The home city is **Guna**.
- Deliver everything, in ordered slices.
- **Phone remote control is always on**: on every start, after a reinstall, and by default for every install.

## Rules while executing (from AGENTS.md / BEST_ASSISTANT_PLAN §3 / memory)

- **Verification gate for every slice:**
  - Write a failing test from the real turn first.
  - Run the touched module tests, then the full suite (new fast runner).
  - Run `scripts/check_phrases.py`, which must stay at 193/193 or higher.
  - Do one timed real path on this PC, with an independent state check.
  - Add a negative case for safety.
  - Add an `IMPLEMENTATION_STATUS.md` entry (next is **45**) in the same commit.
- **Commits:** no Co-Authored-By line (owner rule overrides the harness). Push `main` to `sidvashisth2005/Chutku-AI` after each slice.
- **Files and code:**
  - Files are CRLF. Use the Edit tool only. Check `git diff --stat` for churn.
  - Don't move functions out of `apps_extra.py`, `everyday.py` or `agent_loop.py`, because tests patch them there.
  - Fix the class, not the phrase. Minimum code. Use `# shortcut:` for known limits.
- **Don't touch the owner's files:** the untracked `Exam_*`, `revision_*`, `output/`, `tmp/` and `.ua/`.
- **Live checks:** only when the owner is idle and no media is playing. Never send a real WhatsApp message without his OK for that message.
- **Restarts:** restart Chutku (`Stop-Chutku.cmd` / `Start-Chutku.cmd`) only when he is idle, so code changes go live.
- **Agent prompts:** log every helper-agent prompt verbatim in `docs/AGENT_PROMPTS.md`. That includes this session's 3 Explore prompts and the Plan prompt, if one is used.

---

## Slice 0: Fast, truthful checks (first, because every later slice depends on it)

**0.1 Parallel test runner** `scripts/test_fast.py` (new, about 80 lines, standard library only):
- Find `tests/test_*.py` and run each module as `python -m unittest tests.<mod>` in a subprocess.
- Run them in a `ThreadPoolExecutor(max_workers=os.cpu_count()//2)`, with the same elevation patch as `scripts/ci_tests.py` when `--ci` is given.
- Keep a `SERIAL` set of desktop/clipboard/window tests in one lane.
- Write `data/test-durations.json` and start the longest modules first next time. Print the 15 slowest and the failures with their output. Exit with the real code.
- `--changed`: map `git diff --name-only HEAD` plus untracked `chutku/**` to test modules by grepping `tests/` for the module name. Always add `test_runtime`, `test_quick_intents` and `check_phrases`. Target under 60 s.
- Fail any module over 20 s, so slow tests get fixed.
- Use it in `.github/workflows/tests.yml` (`-j 4`).
- Then fix the top offenders the timings show:
  - Patch `everyday.LAUNCH_WAIT_SECONDS` and `_poll` in tests.
  - Replace fixed sleeps (`test_screen_copilot_w5:43`, `test_review_fixes_s22:50`, `test_mic_mute:134`) with events.
- Target: full suite under 3 min, down from about 9.5 min.

**0.2 Origin truth.**
- `scheduled.watch` starts jobs with `origin="scheduled"`. Keep the asker's origin in the job for laptop-only rules.
- `scheduled.MODES = tuple(m.value for m in AutonomyMode)`, which includes `trusted`. "without asking" schedules now work. Owner-only rules are unchanged: deletes, R4 and unknown recipients still ask.
- Origin check: accept every origin in `recall.OWNER_ORIGINS`.
- `scheduled` is not in `recall.OWNER_ORIGINS`.
- Scoreboard and Night Shift `recent_goals` exclude `scheduled`/`suggestion`.
- Old rows are re-tagged on read: a scheduled goal plus its run time within ±2 min is treated as scheduled. Don't rewrite the log.

**0.3 Partial is not done.**
- In `QuickPlanner.propose` (`quick_intents.py:1686-1733`) and `agent_loop` (`:1129-1132`, `:1187-1189`): if any step `lookup_failed` or FAILED and was not retried successfully, set status `partial`.
- A session where every step FAILED is `failed`, never `done`.
- Pure chat answers (no steps) stay `done`.
- Log the provider/model that answered (`recall.py:107` drops `backend`).
- `partial` is in the scoreboard `FAILED`, in `recall` statuses, in Night Shift LoRA readiness, and in the replay exclusions.

**0.4 Voice is measured.**
- `voice/live.py` stamps `at` on each transcript entry as it is added.
- `recall.log_voice` writes the per-line `at`, plus `seconds` from the owner's line to the first Chutku reply.

**0.5 Night Shift honesty.**
- The replay compares tools as sets (`nightshift.py:147` vs `recall.py:105` sorting).
- `ok = enough_real_use and not fails_now`.
- Practice wraps each item in try/except and scores it -1 (`practice/__init__.py:100,149`).

**0.6 Ledger:** three UNKNOWN results in a row from a data-changing tool count as unreliable (`ledger.py:106-110`).

**Gate:**
- The 14-day scoreboard shows **0 owner requests** (the truth), not 25/25.
- The full suite runs under the new runner with its time recorded.

## Slice 1: Hotkey always answers, no hangs

1. **Hotkey registration** (`handsfree.HotkeyListener.run`): on failure, log it with `GetLastError`, call `health.notify("Ctrl+Alt+Space kaam nahi kar raha…")` once, and retry every 30 s. `voice_status` reports it.
2. **Press path** (`dashboard_voice.handsfree_request` / `start_live`):
   - Use the cached `online.reachable()` result. If offline, skip `start_live` immediately.
   - Speak the `live_error` sentence once per process, not on every press.
   - Play the listen chime before any slow work.
   - `reachable()` resolves DNS with a bounded timeout (`socket.getaddrinfo` in a worker, at most 1.5 s).
3. **Presence polling** (`dashboard_presence.py:93`, `:32`):
   - One `ActionControl` per server.
   - Cache `hud_video` by mtime.
   - `presence.py` StateWatcher interval from 0.3 s to 1 s.
   - `web/presence.js` idle poll from 400 ms to 1 s (edit bytewise).
4. **Aborted connections:** add `ConnectionAbortedError` to the tuple at `dashboard.py:797`, so no traceback is formatted.
5. **Hang detector and guard:**
   - Reset `loop_tick` just before `serve_forever`, so startup is not a "hang".
   - Pre-start every `ThreadPoolExecutor` worker at startup.
   - Guard `heartbeat_timeout` from 5 s to 20 s (the hang dumps show real stalls of 8–22 s). The pause still applies when the guard kills the core.
6. **Startup load** (stagger the warm-ups):
   - Whisper uses `core/hashcache` instead of hashing the full file every start (`whisper_stt.py:75-80`).
   - Kokoro warm-up at +20 s.
   - `know_me.watch` first scan at +10 min, without the duplicate `Downloads\Telegram Desktop` walk.
   - `Segmenter.feed` RMS with numpy instead of a per-sample Python loop.
7. **Telegram:** log only when reachability changes.

**Gate:**
- Unit tests: a fake failed registration notifies and retries; offline press → listen chime in under 300 ms (fake clock); `/api/presence` makes no `Path.resolve` call (patch counter).
- Live: restart Chutku, press Ctrl+Alt+Space 10 times over 10 minutes with timestamps. Every press beeps in under 1 s, and there are 0 new `hang-*.txt` files over 24 h of normal use.

## Slice 2: Offline voice understands Hinglish

1. **Wake word off by default** (owner):
   - `preferences` default `wake_word: false`, and set the owner's `data/preferences.json` to false (a reversible preference change he chose).
   - The tray and "Oye Chutku chalu karo" turn it back on.
   - When on: use the energy gate plus Silero VAD before Whisper, `language` = the stt preference, and 2 threads.
2. **STT:**
   - `stt_language` default `"en|hi"`, and set it in the owner's prefs. The existing `whisper_stt.py:96-106` path plus `translit.roman` handle it.
   - `beam_size=5` for commands, `1` for the wake path.
   - Measure `small` vs `large-v3-turbo` (int8, CPU and GPU) on 20 recorded owner-style Hinglish clips (`scripts/benchmark_noise.py` pattern). Switch only if WER is better and latency stays at or under 1.5 s. Hash-pin it in `models/manifest.json`.
3. **TTS:** in `tts.py:64`, when a sentence is mostly Hinglish (word lists in `voice/plausible.py` / `intents/lexicon.py`), synthesize with `lang="hi"` after `translit` Roman→Devanagari, if a reverse function exists. Otherwise add a minimal one in `translit.py` and test it. A blind A/B with the owner is optional.

**Gate:**
- Tests: wake off means no `WakeListener` starts; the en|hi path returns Roman text for a Devanagari fixture.
- Live: 10 spoken Hinglish commands via Ctrl+Alt+Space with Live disabled (offline mode), comparing transcripts before and after.

## Slice 3: Voice never lies, never acts on noise (Gemini Live)

The regex claim-chasing (`live.py:464-513`) and word-list noise filter (`heard.py:88-111`) are whack-a-mole. Fix the class:

0. **Claim checks per sentence:**
   - `live.py:481`, `:500`: split the reply into sentences. Only the sentence that is itself a question is exempt. "Udayashri ka chat khol diya. Kya message send karna hai?" is a claim.
   - Tie a done-claim to a task started in this turn (`:484`), not the latest snapshot.
   - Add a bare `^done\b`.
   - The persona must not say a chat is open before the tool reports it (`:87`).
1. **Owner-side intent:**
   - On each final owner transcript that passes `meaningful()`, run `quick_intents.quick_proposal` plus the action-verb test (`agent_loop` action words).
   - If it is an action and the model did not call `do_task` within the turn, Chutku starts it from the owner's words (the existing `_claimed_without_task` dispatch, triggered by the owner's words, not the model's).
   - Then tell the model "task started; say only that you are doing it". Keep `_DONE_CLAIM` correction as a backstop.
   - Dedupe per turn with `task_this_turn`.
2. **Noise:**
   - Send mic audio to Live only while the local Segmenter/VAD says speech (energy plus Silero), so room noise never reaches the model.
   - Extend `foreign()` with a script/language-ID check (Latin text with fewer than 30% known English/Hinglish words from `intents/lexicon.py`) instead of more word lists.
   - The claim-catcher never dispatches from a transcript that fails `meaningful()`. That is already the rule, but "Tá de aberto" passed, so the new `foreign()` covers it.
   - With voice lock off, a claim-started task needs at least 2 content words that are in the lexicon or are app/person names.
3. **Scheduled automations by voice:**
   - Add "automation(s)", "scheduled", "roz wala" wording to `_TASKS_LIST` and the cancel rule (`quick_intents.py:124`, `:1609-1614`).
   - Give the cancel a real reply (`:1288` returns "").
   - Add list/cancel examples to the Live persona (`live.py:68-75`). Point 1 also dispatches these from the owner's words.

**Gate:**
- Tests use the real lines verbatim ("Udayashri Udayashri", "Phone Control on karo feature", "Tá de aberto.", "100", "Bitch, you so gay.").
- Live replay via `LiveConversation.handle` with a fake server: the action lines start tasks, the noise lines start nothing and log nothing.

## Slice 4: Phone remote control always on (owner, mid-session)

- `remote/auth.settings()`: `enabled` defaults to **True** when unset (`control_allowed` already does).
- At every core start, `dashboard_presence` re-asserts `enabled=True, control_allowed=True` and starts the phone server and relay. This covers restart, reinstall and update, since data lives in `%LOCALAPPDATA%\Chutku`. A fresh install gets the same defaults.
- `disarm()` from Ctrl+Alt+Shift+P / "remote band karo" / tray: **end the current control session only** (`end_all(keep_allowed=True)` semantics). Don't persist `control_allowed=False`. The next start, or the next phone session, is armed again.
- **Kept, never weakened** (stated to the owner):
  - Pairing still needs a code shown at this laptop.
  - The PIN is checked per control session.
  - The red border shows while controlled.
  - The audit log records every session.
  - E2E relay.
  - The Funnel watchdog still cuts **public-internet** exposure, then re-enables tailnet-only serve.
  - The emergency hotkey still ends a live session instantly, for the person at the laptop.
- The owner's own `data/remote.json` → `control_allowed: true` now.
- **Gate:**
  - Tests: missing file → enabled+allowed; disarm → session ended, allowed still true after a reload; a Funnel exposure still stops the public exposure (negative case); a control request without the PIN is refused (negative case).
  - Live: restart Chutku, then `/api/remote` shows armed; the owner's phone connects with its PIN.

## Slice 5: Decisions and automations do the right thing

1. **Whole request consumed** (`quick_intents._quick_proposal`, one check for all app rules):
   - After resolving an app, remove the verb, the app's words and the `lexicon` filler.
   - If content words remain ("kitkat", "locked", "chat"), return None so the planner handles it.
   - `resolve_app` stays loose for the planner. Run the router snapshot over `chutku/apps/tasks.jsonl` and review every change.
2. **Planner sees the right tools:**
   - Move the "clarify → retry once with the full catalog" step from `LocalAgentPlanner` (`agent_loop.py:781-785`) into `AgentSession._propose`, so the cloud planner gets it too.
   - Core list always includes `reminder.*`, `task.*`, `web.weather`, `web.news`.
   - Add `alarm`, `timer`, `dilana`, `yaad` aliases (`agent_loop.py:221` word set and the `reminders.py:161` description).
   - Check Groq model `qwen/qwen3.8-27b` (`providers.py:27`) against Groq's live `/models` list. Replace it if it 404s (it is silently parked 24 h now).
3. **No invented URLs:** `validate_proposal` rejects a `web.open` URL whose host is not in the goal or an observed result. The planner then searches instead (`agent_loop.py:308`).
4. **Weather:**
   - Store `city = Guna` in the owner's memory (owner decision).
   - With no city saved: ask once and remember. IP geolocation is used only to suggest, never silently.
   - A geolocation or HTTP failure is reported as that failure ("location service did not answer", "news.google.com DNS failed"), not "No internet". "No internet" only when `online.reachable()` is False.
   - `online.reachable`: DNS with a bounded timeout. Separate `internet_up()` (two hosts) from `gemini_reachable()`.
5. **Catch-up automations wait for the network:** `scheduled.watch` holds a late, internet-needing job until `reachable()` (up to 2 min), then runs it, and retries once on a network error. A scheduled job that reaches `waiting_confirmation` shows a notification card and keeps its session (`scheduled.py:220`).
6. **Desktop and user folders:**
   - Add `paths.user_folder(name)` on the existing `paths._known_folder(GUID)` (`core/paths.py:105-123`; GUIDs as in `remote/files_browse.py:24`).
   - Use it in `agent_loop.py:1707-1711`, `quick_intents.py:1419-1422`, `tools/files_plus.py:159,190,240-241`, `know_me.py:51`.
   - Test: the patched known folder `OneDrive\Desktop` wins over `~/Desktop`.
7. **`apps.launch` really launched the app:** pass `expect_executable`/AUMID to `_await_new_window` (`everyday.py:516,620`, `apps_extra.py:1195`), like `windows_apps.py:321`. Negative test: a foreign toast window is not a pass.
8. **WhatsApp:**
   - `_CURRENT_CHAT` matches "X from the screen" / "screen pe jo chat hai".
   - The emoji send check looks for the sent text, not any pixel change (`apps_extra.py:591,608`).
   - Add `message.open_view {archived|locked}` using the existing view recognisers (`apps_extra.py:783-805`). Locked still waits for the owner's code, never typed by Chutku.
   - Dry run with `scripts/verify_whatsapp.py`. One real send only with the owner's OK.
9. **Planning rounds:** don't count nudge-only rounds (`agent_loop.py:1113,1173,1186`). Screen-exploring goals get `LONG_LIMITS`. The final message says what was tried.
10. **Learning that helps:**
    - `experience.record` skips plans whose tools and purposes share no action word with the goal. That stops another "bluetooth → spotify.next".
    - A failure followed by a verified success of the same request within 10 min auto-keeps the lesson (still visible in the inbox, removable).

## Honest limits (will be stated in the status entries)

- **Gemini Live hears audio itself.** The local VAD gate keeps room noise from being sent, but a short spoken reply to a near-speech sound can still happen.
- **No trained wake word.** The wake word is off by default. Training `oye_chutku.npz` needs the owner's recordings and is not part of this plan.
- **A Whisper model upgrade depends on the measured WER and latency.** If neither beats `small`, it stays.
- **Phone "always on" keeps pairing, PIN, border, audit and the public-exposure cut-off.** These protect the owner and anyone else who installs Chutku. Without them, anyone who reaches the address could control the PC.
- **A WhatsApp real send is checked only with the owner's OK.**

## Docs touched per slice

- `IMPLEMENTATION_STATUS.md` (entries 45 and up).
- `docs/BEST_ASSISTANT_PLAN.md` §15 ticks (adds an "R" rescue block).
- `docs/OWNER_GUIDE.md`: new phrases and controls (wake word on/off, automation list/cancel, phone always on).
- `docs/SECURITY.md`, if a risk or count changes (`test_docs_truth`).
- `docs/AGENT_PROMPTS.md`.
- `docs/CODEMAP.md` via `scripts/codemap.py`, if a module is added.

## Order

| # | Slice | Why first |
|---|---|---|
| 0 | Fast, truthful checks | Every later fix is measured with it |
| 1 | Hotkey + hangs | The way in; the owner's first complaint |
| 4 | Phone remote always on | Small, explicit owner order |
| 2 | Offline voice | Understanding |
| 3 | Live honesty/noise | Trust |
| 5 | Decisions/automations | Getting tasks done right |

After each slice: status entry, commit, push, and one short report to the owner (scoreboard before/after, what was proven live, what was not).

## Verification (end to end)

- `scripts/test_fast.py` full: green, with time recorded. `scripts/check_phrases.py` at 193 or higher.
- `scripts/scoreboard.py --days 14` shows the owner-only truth. Automations are counted separately.
- `scripts/one_command_check.py` (online and offline): weather says **Guna**, files land on the real Desktop.
- With the owner idle:
  - Restart Chutku.
  - 10 hotkey presses, each under 1 s.
  - 10 Hinglish commands offline.
  - "open UB's chat on whatsapp" dry run (`scripts/verify_whatsapp.py`).
  - Phone connects and is armed after the restart.
  - 24 h with no new `hang-*.txt`.


---

## Progress ticks (the executing agent updates these; status entry numbers in brackets)

- [x] 0.1 parallel runner `scripts/test_fast.py` (suite 9.5 min -> 75 s), CI uses it, slow tests fixed (45)
- [x] 0.2 origin truth: automations log as `scheduled`; scheduler accepts `trusted` and phone origins (45)
- [x] 0.3 partial is not done (`AgentSession.unmet`, log status `partial`, model logged) (45)
- [x] 0.4 voice turns timed (45)
- [x] 0.5 Night Shift: set compare, `proven`, practice survives one bad item, LoRA readiness owner-only (45)
- [ ] 0.6 ledger UNKNOWN: NOT DONE on purpose (owner 2026-10-08: unverifiable results must not add asks) (45)
- [x] Slice 1 hotkey + hangs (46); open: 10 live presses with the owner, 24 h without a hang dump
- [x] Slice 4 phone remote always on (47); open: the owner's phone connects after a restart
- [x] Slice 2 offline voice (48); open: pagefile (owner), Kokoro Hinglish phonemes, Whisper model size
- [ ] Slice 3 Live honesty/noise
- [ ] Slice 5 decisions/automations: weather done (49); the rest is below

## Remaining work (written 2026-12-14 when the owner asked to ship what is done; do these in this order)

1. **Slice 5: decisions and automations** (the owner asked for this before voice):
   - Whole request consumed: in `quick_intents._quick_proposal`, after resolving an app, leftover content words send
     the request to the planner. "open 'KitKat' chat inside 'Locked' whatsapp chats" ran `apps.launch` with status
     done. Router snapshot over `chutku/apps/tasks.jsonl`; review every change.
   - Planner sees the right tools:
     - Move clarify -> retry once with the full catalog from `LocalAgentPlanner` (agent_loop ~781) into
       `AgentSession._propose`.
     - The core menu always lists `reminder.*`, `task.*`, `web.weather/news`. Add `alarm/timer/dilana/yaad` aliases.
     - Check Groq model `qwen/qwen3.8-27b` (providers.py:27) against Groq's `/models`.
   - Desktop: `paths.user_folder(name)` on `paths._known_folder` (OneDrive Desktop). Use it in agent_loop ~1707,
     quick_intents ~1419, files_plus 159/190/240, know_me 51.
   - Catch-up automations wait for `online.internet_up()` (max 2 min) and retry once; a scheduled job waiting for
     an approval shows a card.
   - `apps.launch` verifier checks the app's executable (everyday 516/620, apps_extra 1195, like windows_apps 321).
   - No invented URLs in `web.open` (validate_proposal ~308).
   - WhatsApp: "X from the screen" -> current chat; emoji check reads the text; `message.open_view archived|locked`.
   - Nudge-only planning rounds don't count; screen goals get LONG_LIMITS.
   - `experience.record` skips plans that share no action word with the goal.
2. **Slice 3: Live voice honesty** (code was drafted on 2026-12-14 but not applied):
   - `live.py`: `_claims()` per sentence (a claim followed by a question still counts); `^done` in `_DONE_CLAIM`.
   - `_asked_without_task()`: when the owner's words are an instant-router command and the model did not call
     do_task that turn, start it (skip control words and haan/nahi).
   - `heard.foreign`: Latin diacritics (tá, ñ, ã, ç) count as foreign.
   - Voice list/cancel of automations ("automation", "roz wala"), and a real reply for cancel.
   - Tests use the real lines: "Udayashri Udayashri", "Phone Control on karo feature", "Tá de aberto.".
3. **Owner steps:**
   - Pagefile set to System managed (offline voice cannot load until then).
   - 10 Ctrl+Alt+Space presses.
   - Phone connects after a restart.
   - 24 h without a hang dump.
4. Later: Kokoro Hinglish phonemes (Roman -> Devanagari), Whisper model size (after the pagefile fix), a new
   installer release (`scripts/release_local.ps1`, owner's OK to publish).
