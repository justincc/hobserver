# Changelog

All notable changes to hobserver are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
aims to follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

While the major version is `0`, the public surfaces (the plugin, scope-spec,
and provider-spec vocabularies) may still change between releases — see
`docs/design/design-principles.md`.

## [Unreleased]

### Added

- **`process_manage` spans show what came back.** A background-process call
  shows its status, exit code and whether the process is still running. In
  detail it shows the command, timings, hermes' note (including when a wait
  was clamped) and the output it returned. See
  `docs/design/span-rendering.md`.
- **`manage_connections` spans show what was asked and what came back.** A call
  shows its action, targets or filters, and outcome. In detail it shows what an
  MCP install runs and the state of each connection. See
  `docs/design/span-rendering.md`.
- **Hobserver serves pages while the ATOF index is rebuilt.** The Turns tab
  shows why the index is being rebuilt, how far it has got and about how long
  is left, then opens the page you asked for. Other tabs work throughout. See
  `docs/running/startup-and-console.md`.
- **An ATOF index rebuild explains itself.** A rebuild for a code change
  names the changed files, and an unusual reason gets a line saying what it
  means, including when no code changed and a crash is the likely cause. See
  `docs/running/startup-and-console.md`.

## [0.3.7] - 2026-12-04

### Added

- **Mem0 `mem0_search` events have formatted and raw tabs.** The formatted
  tab lists the hit count, then each hit's memory with its score and id.

### Fixed

- **Follow mode opens turns that started or finished while the browser was
  closed,** preferring the newest turn still running. See
  `docs/design/live-pages.md`.

- **A page restored from the browser's cache refreshes at once** rather than
  waiting for the log to grow.

## [0.3.6] - 2026-11-08

### Added

- **`hobserver --help` lists the command line options.**

### Changed

- **The turn list is paged, 100 turns a page, newest first,** with a pager
  below the table.

- **"Switch to new turns" is on the turn page only.**

### Fixed

- **A following turn page catches turns that started while the tab was
  asleep,** opening them as soon as the tab is shown again. See
  `docs/design/live-pages.md`.

- **Anthropic llm spans show the right token counts** for the prompt, its
  cached share and the fresh `in` figure, and show the hidden reasoning too.
  See `docs/design/atof-reader.md`.

## [0.3.5] - 2026-10-22

### Added

- **Batched `skill_manage` calls are now shown op by op.** hermes'
  `skill_manage` now takes an `operations` list. The summary line now reads `batch`, the skill written to and how many writes were made. The detail
  view gives each op its own row and − / + diff. See `docs/design/span-rendering.md`.

- **An llm span's `(89% cached)` figure is tinted by how much of the prompt
  was served from cache**, so you can see at a glance if no or minimal cache hit. The tint is drawn from a configurable list of colour bands — each
  applying from a percent upward, a figure taking the last band it reaches — so
  an operator can set two bands for a plain pass/fail split or many for a finer
  gradient, in any palette, via `cache_share.bands` in the Turns tab's
  `settings` (`hobserver.toml`). See
  `docs/design/span-rendering.md`.

- **`tool_describe` spans show what they returned**. `tool_describe` is hermes' lazy-tool lookup: the model asks for
  the full schema of one or more tools before it calls them.  It now has a scope spec:
  the summary names the requested tools, detail mode gives each returned tool's
  description, and the whole returned schema opens on its own page — one section
  per tool, its parameters broken out one row each beside the raw wire schema,
  the same formatted-vs-raw reading the request's own tool menu uses. See `docs/design/span-rendering.md`.
- **Tool results have a formatted tab on the prompt page**, beside the raw body
  the model received: `web_search`, `web_extract`, `search_files`,
  `terminal`, `execute_code`, `session_search` and `mem0_search`. JSON and
  Python values in a command's output are drawn as collapsible trees.
- **Plugins can contribute a tool result's formatted tab** as
  `RESULT_READERS`. See `docs/extending/writing-a-scope-spec.md`.
- **Tool call arguments are formatted** beside the wire JSON on the
  prompt page.
- **Tool spans link to their result in the next prompt** — `↗ view results` on
  `web_search`, `web_extract` and `search_files`, `↗ view output` on
  `terminal` and `execute_code`.
- **`session_search` spans list the sessions they return**, each linking to
  the turn with the matched message, and its snippet with the hit highlighted.
- **`search_files` spans show what they found** — the total count, and the
  first ten hits in detail.
- **`skills_list` spans show their filters, counts, categories and skills.**
- **The full prompt page's contents list highlights the section you're
  reading.**

### Changed

- Links from a span to another page now all read `↗ view …`.

### Fixed

- A turn's prompt is now shown when its request message is made of typed
  parts rather than a plain string.
- A deferred tool called through hermes' `tool_call` bridge is now read as
  that tool on the prompt page.

## [0.3.4] - 2026-09-10

### Added

- **A failed llm call is now flagged instead of rendering as a bare call.** A
  call whose provider backend errors before returning (`APIError: Our servers
  are currently overloaded`, say) carries no end payload — no finish reason, no
  tokens, no text — so a run of retried calls read as a mysterious sequence of
  identical calls with no spans between them. The failure lives in the end
  event's OpenTelemetry envelope metadata (`otel.status_code == "ERROR"`, with
  the message in `otel.status_description`), which `Span.transport_error` reads
  and `Span.failed`/`Span.error` fold in — so such a call takes the same
  `failed` badge on the summary line and `error` message row in the detail that
  a failing tool already does. See `docs/design/span-rendering.md`.
- **A skill page shows where the skill came from.** A Metadata box, boxed like
  the full prompt/response page's, labels the skill's origin — bundled with
  hermes, hub/URL-installed, agent-created, an external (user-configured) dir,
  or user-added/manually authored — with its creation and last-modified dates,
  how many times hermes has edited it, and any usage the record carries. Origin
  is read from hermes' own provenance sidecars (`.bundled_manifest`,
  `.hub/lock.json`, `.usage.json`), best-effort: an unreadable or unexpected
  file yields an "Unknown" origin rather than an error. hermes marks agent
  authorship only for its autonomous curator, so a skill you asked hermes to
  write shows as user-added — the box says so. See ADR 23 and SECURITY.md.
- **A skill page shows the effective description hermes routes on.** hermes
  truncates a long skill description in the system-prompt index, and the model
  routes on that snippet unless it opens the full skill — so a trigger past the
  cut is invisible to routing. The Metadata box leads with an **Effective
  description** field showing the actual truncated entry, read from a recent
  system prompt in the log and recognised by prefix-matching the full
  description (no truncation length is hardcoded, so it cannot drift out of
  step with hermes). Shown only when the description is genuinely cut. See
  ADR 24.
- **The tools available to the model are shown on the full prompt page.** The
  request's `tools` array captured in ATOF — the function schemas the model
  could call that turn, with the count and `tool_choice`/`parallel` settings —
  appears as a group trailing the messages, one card per tool with a Formatted
  tab (its description, `type`/`strict` flags, and parameters broken out one row
  each) and a Raw tab (the verbatim wire schema). An unrecognised tool keeps its
  place with its whole schema shown. See `docs/design/span-rendering.md`.
- **A tool call's parameters read out in more detail.** Each parameter now
  shows its enum values, its default, and one level of nested fields (following
  nested objects to a depth cap of four), with tooltips explaining the `type`
  and `strict` flags.
- **The turn header shows the session and the raw `start_us`.**
- **An open span shows its live runtime in the duration column** while it is
  still running.
- **Timestamps are shown in local time**, through one shared helper.
- **Console log lines are labelled with their emitting logger.**

### Changed

- The full prompt/response page and the skill page now title their facts box
  **Metadata** rather than **Summary** — it holds facts about the value or the
  skill (identity, dates, tokens, provenance), not a précis of it; for a skill
  the descriptive summary is the SKILL.md frontmatter shown below.
- An in-flight turn in the "in flight" strip now opens in a new tab, like a
  turn clicked in the main list.
- **Live polling is much cheaper.** The index now caches its deserialized
  events and extends them in place, turn-boundary marks are grouped by session
  in one pass, page swaps are gated behind a cheap change-probe, and the
  live-poll probe is sent with `Cache-Control: no-store`.

### Fixed

- Following a newly started turn no longer 404s when the turn's session is
  still uncorrelated. A turn whose spans have not yet named a session is filed
  under `(unknown session)`; a follow link built then named a session the turn
  had left by the time it was opened. The turn route now finds the turn by its
  (unchanged) start across every session and redirects to its real URL.

## [0.3.3] - 2026-08-27

### Added

- **An llm span shows the reasoning effort it was asked for.** A `reasoning`
  row under `response` names the request's `reasoning.effort` — `low`, `medium`
  or `high` on the codex route — the one llm row read from the call's start
  payload rather than its response. A request that named no reasoning level has
  no row: the value is shown as sent, never as an inferred level. See
  docs/design/span-rendering.md.
- **The full prompt/response page now has a two-panel header.** A whole-value
  page (ADR 12) leads with a warm-shaded **Full prompt** / **Full response**
  heading for the value itself (its size and provenance), then a blue
  **Summary** box for the call — its identity and the same detail strip the
  turn row shows (finish_reason, reasoning effort, token tree, tool calls),
  from the same `llm_rows` macro so the two can never drift. See
  docs/design/span-rendering.md.
- **The turns index source line reports the log's size and entry count.** A
  column on the source line shows how large the ATOF log is and how many
  entries it holds.

### Changed

- **The turns source line is laid out as a keys-over-values table** and now
  sits above the assembly-anomalies boxout; the "updates automatically" note
  has been dropped from the turns index.
- **The prompt-timing setup docs now cover hermes' NeMo Relay native-plugin
  cutover** (shipped in Hermes Agent v0.20.5 / v2026.8.19): the ATOF exporter
  is configured by a Relay `plugins.toml` selected with
  `HERMES_NEMO_RELAY_PLUGINS_TOML`, and the old `HERMES_NEMO_RELAY_ATOF_*` env
  vars are ignored. The pre-v0.20.5 bundled-plugin method is kept for older
  hermes. See docs/running/setup-prompt-timing.md.

### Fixed

- **Category-qualified and absolute skill names now resolve** for the "view
  skill" link. A category-qualified name (a skill's path relative to its root,
  e.g. `finance/crypto-analysis`) and an absolute path handed in as a name
  both used to 404 or land on a same-named skill elsewhere; the resolver now
  matches the root-relative path (preferred over the basename) and treats an
  absolute name as a path resolved by containment. See ADR 22.

## [0.3.2] - 2026-08-20

### Added

- **View a skill from its turn.** A `skill_view` / `skill_manage` row now
  carries a "view skill" link that opens the skill on disk — its SKILL.md
  rendered as markdown, with the skill's files listed down the left. Reading is
  confined to the configured skill roots (hermes' `config.yaml`
  `skills.external_dirs` and the standard hermes skill dirs, or a `skill_roots`
  override in `hobserver.toml`), so a path from the log can never reach a file
  outside them. See ADR 22 and SECURITY.md.

## [0.3.1] - 2026-08-20

### Fixed

- Follow mode no longer 404s when it opens a turn mid-race. A turn's `start_us`
  can be revised earlier once its scope and prompt mark are both read, so a URL
  captured before that named a start no turn still carried. The turn route now
  falls back to the turn whose interval holds that instant and redirects to its
  live key.

### Changed

- The "switch to new turns" follow toggle now defaults off — a page stays put
  unless the reader asks it to chase new turns.
- The follow toggle is now remembered per browser tab (sessionStorage) rather
  than across the whole browser (localStorage), so one tab can sit pinned to a
  turn while another follows new ones.
- Console lines printed after the startup banner (the ATOF index report and
  the like) now carry a `[HH:MM:SS]` clock, the same one the error lines
  already have.

## [0.3.0] - 2026-08-19

First public release. Earlier `0.x` development happened before publication,
so the history here begins at 0.3.0.

### Added

- **Turns tab** — per-turn latency waterfalls read from the NeMo Relay ATOF
  JSONL stream: where each turn's time went (llm vs tool vs overhead), a span
  timeline per turn, and per-span detail drawn from each tool's payload. The
  whole request or response of any model call — including hermes' own
  background ones — opens on its own page.
- **Mem0 tab** — browses `jmem0_logged.db`, the SQLite database of mem0 events,
  newest first, with per-event detail and recovery of what an updated or deleted
  memory said before the change.
- **Plugin architecture** — every view is a plugin loaded by module path from
  `hobserver.toml`, so a new tab (another memory system, another log) can live
  in a separate tree with no fork of this repo.
- **Read-only by construction** — every view reads a log another process
  produces; the browser never owns or mutates data, so it is safe to point at
  live files while hermes is writing them.
- **Live pages** — timing views self-update by polling, mark in-flight work,
  and offer a follow mode that opens new turns as they start.
- **Provider-neutral token reading** — LLM provider token shapes live in one
  module, so a new router is added without patching the reader.
- **Runs from a fresh checkout** — `./hobserver` builds its environment through
  `uv` on first use and resolves its own sources under `$HERMES_HOME`, so no
  setup step is required.

### Security

- No authentication by design: binds loopback by default and is meant to run
  only where trusted parties can reach it. Log content is HTML-escaped and
  rendered without raw HTML. See `SECURITY.md` for the full trust model.

[Unreleased]: https://github.com/justincc/hobserver/compare/v0.3.7...HEAD
[0.3.7]: https://github.com/justincc/hobserver/releases/tag/v0.3.7
[0.3.6]: https://github.com/justincc/hobserver/releases/tag/v0.3.6
[0.3.5]: https://github.com/justincc/hobserver/releases/tag/v0.3.5
[0.3.4]: https://github.com/justincc/hobserver/releases/tag/v0.3.4
[0.3.3]: https://github.com/justincc/hobserver/releases/tag/v0.3.3
[0.3.2]: https://github.com/justincc/hobserver/releases/tag/v0.3.2
[0.3.1]: https://github.com/justincc/hobserver/releases/tag/v0.3.1
[0.3.0]: https://github.com/justincc/hobserver/releases/tag/v0.3.0
