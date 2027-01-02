# Changelog

All notable changes to `sibyl-memory-hermes` are recorded here. Format
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Versioning
follows [SemVer](https://semver.org/).

## [0.6.3] - 2027-01-01

Needs sibyl-memory-client 0.12.0. Upgrade all Sibyl Memory packages together.

### Security
- Text that imitates the opening words of the untrusted-data markers (`[UNTRUSTED MEMORY CONTEXT`)
  is removed from field names too, with any spacing between the words, also when the rest of
  the marker is in another field. A sentence that quotes the marker without closing it keeps
  the rest of its text. Two field names that become the same name this way are both kept: the
  second is numbered (`[redacted-marker] (2)`).
- The label of a prefetch line (`category/name`) and the rows of `sibyl_list` pass the same
  marker removal as bodies. In 0.6.2 a stored name or category that imitated a marker came
  through both unchanged. A name changed this way is no longer the stored name, so
  `sibyl_recall` does not open the record under it. The MCP read tools treat such a name the
  same way: the changed text is returned, with no second field that holds the original.
- `SibylMemoryProvider.search(prefix=True)`: the `rank` of a hit is its place in the list, and
  hits of different record types are merged by place, not by the index's score (client 0.12.0).

## [0.6.2] - 2026-12-08

Panel review release. Requires `sibyl-memory-client>=0.11.0`.

### Security
- The per-turn journal (`sync_turn`, `on_pre_compress`, `on_delegation`, all through
  `save_context`) masks credential-looking values (`[redacted:<kind>:<last4>]`) before storing,
  always: no model chose to store that text. This is the only write path in Sibyl Memory that
  changes stored text; `sibyl_remember` and the provider's `remember`, `set_state` and
  `set_reference` store values as given.
- Every read (the prefetch block, `sibyl_search`, `sibyl_recall`, `sibyl_list` and the provider's
  reads) returns credentials masked, because the client masks every read. The adapter has no
  masking code of its own.

### Fixed
- The catalog manifest (`hermes-catalog/plugin.yaml`) asked for `sibyl-memory-client<0.11`
  while this release needs 0.11.0. It now declares `sibyl-memory-hermes>=0.6.2,<0.7` and
  `sibyl-memory-client>=0.11.0,<0.12`.

### Added
- The daily cap-change notice (until January 15, 2027, for a Free account that existed before this release
  and holds more than 1.5 MB) is the adapter's lifecycle line (logged, and on the prefetch block)
  at most once a day across every agent on the computer. `sibyl reminders cap off` stops it.

### Changed
- Plugin manifest version bumped to 0.6.2.
- README: the free cap is stored content, forgotten memories count until `sibyl memory purge`,
  and the window sentence; the catalog's network table says stored memory size.

## [0.6.1] - 2026-11-19

Documentation release. No code changes.

### Changed
- README: the Hermes plugin catalog install is marked as pending until the listing is live (the 0.6.0 page said it already worked).
- README: benchmark citation now states the plugin's own result (95.1% on LongMemEval Oracle with Claude Sonnet 4.5, preference questions excluded) and dates the architecture's #2 ranking (April 2026).
- README: paid-tier wording names Pro only; check-in cadence stated as about hourly on Free and daily on Pro.
- Plugin manifest version bumped to 0.6.1.

## [0.6.0] - 2026-10-31

One release: skill signals, the shipped 0.9.0 family fixes they were built beside, the graph line (tiered retrieval and relations) and the release merge items below.

### Release summary
- Installable from the Hermes plugin catalog (`hermes-catalog/`).
- The usage count is OFF unless you opt in with `SIBYL_MEMORY_TELEMETRY=1`.
- `sibyl_search` keeps results inside the output budget; Pro skill signals.

### Release merge (2026-10-28)
- Hermes plugin catalog build, ported from PR #33 by CryptoxDylan (thank you): both `plugin.yaml`
  files quote `description` (its second colon made the manifest invalid YAML); new `hermes-catalog/`
  (`__init__.py` is the bundled adapter byte for byte, regenerated from the merged adapter;
  `plugin.yaml` declares `sibyl-memory-hermes>=0.6.0,<0.7` and `sibyl-memory-client>=0.10.0,<0.11`;
  `README.md` is the catalog page); when the SDK package is missing, the tools say so and ask for a
  reinstall instead of "restart Hermes". The PR's 0.5.1 is absorbed into 0.6.0.
- Telemetry default off: `SibylMemoryProvider` builds its client with
  `telemetry=(SIBYL_MEMORY_TELEMETRY == "1")`. README privacy disclosure and the catalog README updated.
- Tests: `test_catalog_install_2026_10_22.py` (5, from the PR), `test_telemetry_default_off_2026_10_28.py` (5).

### Skill signals (built 2026-09-29)

Requires sibyl-memory-client 0.10.0.
`plugin.yaml` version 0.6.0.

### Unchanged (tier convention, 2026-10-05; carried from 0.5.0)
- No code change; the `credentials.py` docstring lists the canonical tiers (carried from 0.5.0).

### Added
- Skill signals: `handle_tool_call` records one tool event before dispatch (name and the 12-hex
  fingerprint of the sorted top-level argument names; never a value), Pro only; entity writes
  through the client as hashes; the per-turn journal and the capsule are not recorded.
  `shutdown` flushes the buffer before the learner pass, so the session's sequences can become
  proposals at once.

### Tests
- `tests/test_signals_capture_hermes_2026_09_29.py` (4): names and shapes on Pro with the
  session key; shutdown flushes and the learner proposes the repeated sequence; canaries never on
  disk; free and recording off record nothing.

### Changed (skill signals, 2026-09-30)
- README only: the signals file keeps tool and MCP server names in plain text.

### Tiered retrieval and relations (graph line, built 2026-10-22)

### Fixed - sibyl_search output budget (MCP parity, 2026-10-22)
- `sibyl_search` holds one result to ~22,000 estimated tokens
  (`SIBYL_MEMORY_HERMES_OUTPUT_TOKENS`) and a 190,000-char cap
  (`SIBYL_MEMORY_HERMES_OUTPUT_BUDGET`) with the MCP server's degrade order (snippet-hit
  bodies, snippets, link samples, then trailing hits); the verdict carries `degraded`,
  `truncated: n`, `hint`, and `returned` / `tiers_hit` / `name_matches` describe what was
  returned.

### Fixed - release train (2026-10-22)
- `version = "0.6.0"`, requires `sibyl-memory-client>=0.10.0` (the provider uses the
  V1 search engine; 0.5.0 + client 0.9.0 is the published pair). README: upgrade the
  packages together (`sibyl update --apply`).
- Tests: `test_release_floor_2026_10_22.py` (2): the floor is the train's client and the
  provider imports against it.

### Changed
- README: the tier table gains the gated, name-first `search_multi_record(query,
  scope="graph")` row. The lifecycle test pins the bundled procedures at v1.2.0 (SAVE.md
  agent guidance).

### Added
- `provider.search_multi_record(..., scope="all", with_links=True)` passes both
  through to `multi_record_search`: name-first results (`match`), `chars`,
  `title`, and the `links` edge summary on hits by default.
- `sibyl_search` takes `scope` ("all" | "graph"); the schema description says
  how name queries and links work. Bad scope -> tool error.
- Tests: `test_tier_search_2026_10_22.py` (3).

### Changed
- `sibyl_search` caps each hit's `snippet` at 600 chars, matching the MCP
  server (the client snippet is now 40 tokens).

## [0.5.0] - 2026-10-14

Account-gated release.

### Pre-release cleanup
- Setup copy points at `sibyl setup hermes` everywhere (README, package docstring, the adapter,
  and step 1 of `install-plugin`'s next steps), instead of a hand edit of `config.yaml`. With
  `--hermes-home`, step 1 names the same home.
- README and docstring say sign-in is required (it has been since 0.5.0), name the tiers Pro /
  Elite, and note that `SIBYL_TENANT_ID` is read by the Hermes adapter only.
- `SibylMemoryProvider.hermes_bound` still works and still warns; the warning no longer names
  v0.4.0 as its removal version.
- Docstrings corrected (credential signature, `write_credentials`); unused internal render
  helpers removed.
- Comments, docstrings, test file names and this CHANGELOG describe each finding by what it fixed
  instead of naming testers or internal QA rounds. Text and test file names only; no code changed.

### Sign-in and display fixes (2026-10-10)
- the installer's sign-in step no longer promises a mobile wallet path (USDC sign-in can
  be off): "sign in with email + code or a desktop wallet; sibyl init shows every path". The
  provider relays the client's new `signed_out_on_claim` copy as it relays every gate
  message; no provider change.

### Fixed (shown tier, 2026-10-08)
- `SibylMemoryProvider.health()["tier"]` (what `sibyl health` prints) is the tier of the current
  verified pass (client `tier_for_display`), the saved credentials tier only without a valid
  pass, so `sibyl health` and `sibyl status` never show two tiers.
- Tests: `tests/test_health_tier_2026_10_08.py` (+3). Suite: 178 passed (was 175).

### Fixed (agent handoff check, 2026-10-07)
- `install-plugin`: when `config.yaml` does not yet set `memory.provider: sibyl`, the
  block ends `next: sibyl setup hermes` (with `--hermes-home <path>` when the home is not the
  default one), which writes the line and asks for the restart, instead of asking the person to
  edit the YAML by hand. The provider check reads the line without PyYAML too, so an already
  set line no longer prints the ask.
- Tests: `tests/test_handoff_2026_10_03.py` (+2). Suite: 175 passed.

### Added (agent handoff messages, 2026-10-06)
Needs sibyl-memory-client 0.9.0.
- Tool errors keep calling Hermes' `tool_error(msg)`, then parse the JSON it returns, add `next`
  and `human_action`, and re-dump (any keys `tool_error` adds are kept; a non-JSON return falls
  back to `{"error", "next", "human_action"}`). The `error` text is unchanged: the signed-out
  sentence for `no_account`, the exception's `summary` for the other codes.
- `Sibyl provider not initialized` carries `next` `done` and "restart Hermes so the sibyl memory
  provider loads". `CapExceededError` keeps the class-name-only `error` and gains
  `next` `sibyl upgrade` plus the cap sentence; other exception classes are unchanged.
- The once-per-process signed-out WARNING ends with ` next: sibyl init`; the capsule log line
  ends with the entitlement code's `next:` when the reason is one.
- `sibyl-memory-hermes install-plugin` ends with the handoff block: the sudo copy into the
  provider path, or where that path is, when Hermes 0.7+ cannot be written or found; otherwise
  the config line (only when `memory.provider` is not already `sibyl`); then `next: sibyl init`
  (or `sibyl status` when signed in). A refused folder hands back `--force` with a question
  (non-empty), or a question with the plain command (symlink, unrecognized contents).
- Tests: the two exact-dict asserts in `test_account_gate_2026_09_27.py` now check `error`,
  `next` and `human_action`; `tests/test_handoff_2026_10_03.py` (+17). Suite: 173 passed.

### Unchanged (tier convention, 2026-10-05)
- No code change: tier names are read through the client's shared `tiers` module (free / pro /
  elite, legacy labels as aliases). The `credentials.py` docstring now lists the canonical tiers.

### Added (automatic save, 2026-09-29)
- Every turn and tool call counts active time; on Pro the next prefetch note carries the
  automatic-save request when due (once per interval). The Pro prompt block says to run the save
  procedure headless when a Sibyl Memory note asks.
- Shutdown runs one local learner pass on Pro (skill proposals), inside the shutdown budget.

### Added (save and debloat, 2026-09-27)
Same coordinated release; version unchanged.
- `system_prompt_block` coaches the save and debloat procedures (the canonical paths, the SDK
  tools); the Pro variant differs by one line.
- On Pro: `initialize` runs the debloat plan for the home and cwd in a daemon thread;
  `on_pre_compress` writes a session capsule after the flush; `shutdown` writes one,
  synchronously, bounded by the shutdown budget. A locked gate writes none and logs once.
- `prefetch` may add one plugin line after the untrusted-memory fence (logged once at INFO).
- The per-turn journal and the pre-compress flush do not count toward the save reminder.
- `install-plugin` also installs the procedures and `$HERMES_HOME/skills/sibyl-save` and
  `sibyl-debloat` (`SKILL.md`), the skills directory hermes-agent 0.19.0 documents
  (`hermes_constants.get_skills_dir()`). `plugin.yaml` version 0.5.0.

### Tests (save and debloat)
- `test_lifecycle_hermes_2026_09_27.py` 8. Verified hermes-agent for this build: 0.19.0.

### Fixed (save and debloat, 2026-09-27)
- The adapter enables write counting on its client (`enable_lifecycle_counting`); the SDK alone no
  longer counts. Automatic trims are matched per file path (client).

### Changed (account gate, 2026-09-27)
- The adapter logs ONE line (WARNING, so it shows at the default log level;
  it is information, not a fault) when the client moved rows written before
  sign-in into the account: "Sibyl memory: N memories written before sign-in
  were moved into your account on this computer." Checked after every tool
  call, after a successful `sync_turn` write and after the prefetch search.
  Counts only.
- README privacy paragraph: the size check and the usage count also carry
  this computer's signed access token (account id, tier, cap, device hash,
  account flags; no personal data).
- Tests: 3 in `test_account_gate_2026_09_27.py` (one line from tool calls, one
  from the background `sync_turn`: both fail before; no line without
  pre-sign-in rows: a guard, passes before and after).

### Tests (account gate, 2026-09-27)
- conftest: the network guard is installed at import and every test fails if
  it attempted a non-loopback connection or lookup, even one it caught;
  `test_network_guard_2026_09_27.py` proves the guard. No hermes code change;
  a new client refusal reason, `setup_incomplete`, reaches the tool error text
  through the existing gate-message copy path.

### Changed
- **An account is required for memory.** `SibylMemoryProvider` always builds
  its client with the credentials path it resolves, so every method raises
  `sibyl_memory_client.EntitlementError` until `sibyl init` runs.
  `require_credentials` keeps its meaning (raise vs construct on a MISSING
  file), but constructing without credentials no longer means a working store.
  An explicit `tenant_id` (or the adapter's `SIBYL_TENANT_ID`) chooses the
  tenant only; it never stands in for an account.
- Bundled Hermes adapter: `handle_tool_call` returns `tool_error("Sibyl Memory
  is not signed in on this computer. Run sibyl init in a terminal, then try
  again. Your local memory is kept.")` (or the specific reason's copy: under
  review, offline too long, ...). `sync_turn`, `prefetch`, `on_pre_compress`,
  `on_delegation` and `on_memory_write` skip quietly after ONE warning per
  process ("Sibyl memory is signed out: run sibyl init. Memory tools return an
  error until then."); an `EntitlementError` is never treated as a busy error,
  so there is no retry storm. `is_available()` stays a cheap import check, so
  a signed-out provider still loads and the user sees why. Debug log lines
  name the exception class only.
- `sibyl-memory-hermes install-plugin` next steps: signing in is required.
- The HMAC credentials claim (with email and wallet) is no longer built:
  client 0.9.0 sends the server-signed entitlement on `/check-write` instead.
- Dependency floor: `sibyl-memory-client>=0.9.0`.

### Compatibility
- Verified in a fresh venv with the five built wheels against hermes-agent
  0.19.0 (current on PyPI at build time): the installed adapter instantiates
  against the live `MemoryProvider` ABC and a signed-out
  `handle_tool_call("sibyl_list", {})` returns the tool_error JSON.
- Docker: mount `~/.sibyl-memory` (credentials.json AND entitlement.json,
  writable) and run `sibyl init` on the host first.

## [0.4.1] - 2026-09-06

### Changed
- **Dependency floor raised to `sibyl-memory-client>=0.8.1`.** 0.8.1 carries the
  Darwin trust-store fix (macOS framework-build Pythons could not verify
  api.sibyllabs.org) and the cross-tier IDF corpus count. Without the floor a
  `pip install -U sibyl-memory-hermes` could leave an unpatched client
  underneath, which is the hazard the 0.7.0 floor bump closed the last time.
- Package metadata now names the supported platforms: `Operating System ::
  POSIX :: Linux` and `Operating System :: MacOS`. Sibyl Memory runs on Linux,
  macOS (Apple Silicon and Intel), and Windows through WSL2. Native Windows is
  not supported. Classifiers are informational; pip does not enforce them, and
  WSL2 installs look like Linux to pip, which is correct.

### Fixed
- User-facing copy corrected from 2 MB to 5 MB to match the free-tier cap
  raised in `sibyl-memory-client` 0.5.0. No behavior change.

## [0.4.0] "Lucid" - 2026-08-31

Minor version: `search_multi_record` and `search` now return a `SearchResults`
list subclass carrying `.verdict`, and the adapter's `sibyl_search` returns
`{"results": [...], "verdict": {...}}` where it used to return `{"results": [...]}`.
Every existing caller of the list is unaffected; a caller reading the adapter
payload's keys should read this entry.

- Floors `sibyl-memory-client>=0.8.0`. The provider forwards a verdict the client
  produces; over an old client it would forward nothing.

### Fixed (verification pass, 2026-08-31)

- **The one-vocabulary guard did not read `adapter.py`.** The guard scanned
  `provider.py` only, and `adapter.py` is the module that builds what a real
  Hermes agent receives, so it is where a drifted second declaration of a cause
  name matters most. A ratification pass planted `_LOCAL_CAUSE_COPY =
  'abstained_on'` above `class SibylAdapter` and kept the suite green. The guard
  now scans `adapter.py` with exactly the two teaching strings excised (the
  `SEARCH_SCHEMA` description and the `system_prompt_block` return), located by
  AST rather than by line range, so a rename of either surface fails the test
  instead of silently widening the exemption. Re-attacked with the original plant
  and four variants (both quote styles, a second key inside `SEARCH_SCHEMA`, a
  gate-cause literal deep in a method body): all five now fail as they should. No
  drifted copy existed; this closes the hole, it does not fix a live defect.

### Added
- **`search_multi_record` returns the cause by default** (2026-08-31). The provider's own docstring already
  DOCUMENTED this failure mode — "abstains ... the moment one significant query
  token is content-shaped and has zero corpus support anywhere", citing the
  Polish-language eval — while offering only an opt-in `diagnostics=` dict to see it.
  Documented-but-unreachable is what this closes: the return is now a
  `verdicts.SearchResults` (a `list` subclass, so every existing caller is
  unaffected) carrying `.verdict` with no kwarg to pass.
- `search()` carries one too (`ok` / `no_match` / `empty_store` via one
  zero-path probe), as the raw primitive.
- **The Hermes adapter forwards it.** `sibyl_search` returns
  `{"results": [...], "verdict": {...}}`, scrubbed like every other surfaced
  value, and both the tool schema and the system-prompt block teach the
  cause-scoped recovery so an agent knows what to do with an `abstained_on`.

### Deprecated
- `search_multi_record(..., diagnostics=<dict>)` — still populated identically,
  plus an additive `verdict` key. Prefer `result.verdict`.

### Unchanged
- Both hermes provider paths are byte-identical to `ef98f5b` on every quality
  field of the full 88-query battery, `hermes-agent==0.19.0`, adapter still bound
  to the live ABC.

### Fixed (independent review, 2026-08-31)
- **`provider.search()` no longer calls `refine_zero`.** It looks like a
  user-facing surface and is not: the adapter's `prefetch()` calls it once for
  the whole query and then once per significant token, so the probe became a
  per-token probe by another name — measured at 24 `COUNT(*)` on one turn against
  an entities-empty store, where the pre-contract build took 0. It is the raw
  primitive and reports `ok` / `no_match`; a surface that REPORTS the zero calls
  `verdicts.refine_zero` itself, once.
- The tool schema and system-prompt cause names are now asserted against the
  `VerdictCode` values rather than exempted from the vocabulary scan.

## [0.3.16] - 2026-08-22

### Changed
- **Dependency floor raised to `sibyl-memory-client>=0.7.0`, closing the same
  packaging hazard fixed in `sibyl-memory-mcp` 0.1.14** (an external contributor,
  independent verification, 2026-08-18): the prior floor (`>=0.5.0`) meant a
  Hermes-only `pip install -U sibyl-memory-hermes` could leave an older,
  unpatched client in place. `provider.py`'s `search_multi_record` calls
  `multi_record_search` directly, so Hermes agents were exposed to the same
  default-path retrieval gaps as the MCP server. Picks up the client 0.7.0
  retrieval and diagnostics fixes.

### Added
- **`SibylMemoryProvider.search_multi_record` accepts an optional
  `diagnostics: dict | None` kwarg**, passed straight through to the client's
  `multi_record_search`. Populated with `abstained`, `abstained_on`,
  `dropped_function`, `negation_dropped`, `coverage` — pass `diagnostics={}`
  to see which token triggered an empty result instead of reading it as
  "nothing was stored." Additive; every existing caller is unaffected.

### Fixed (2026-08-16)
- **`sibyl_search` now answers question-shaped queries.** No adapter change — the
  tool routes through the provider's `search_multi_record` → the client's
  `multi_record_search`, which previously abstained (empty `results`) whenever a
  query carried a zero-support *function* word (`kiedy`, `gdzie`, `when`, `who`,
  `how`, ...). The client's fix classifies zero-df tokens so function-shaped
  ones are dropped while content-shaped absences (injection / `rejected` class)
  still abstain. Requires `sibyl-memory-client` with the recall fixes
  (0.6.x follow-up to 0.6.0). New coverage:
  `tests/test_sibyl_search_question_query_2026_08_16.py`.

## [0.3.15] - 2026-08-06

### Changed
- **Dependency floor raised to `sibyl-memory-client>=0.5.0`** for multi-language
  search (schema v4). The Hermes provider's `search_multi_record` path now
  resolves non-ASCII / non-Latin / CJK / Thai / compound-token queries that
  previously returned nothing (100-language sweep: 21/100 → 100/100). No adapter
  code change. See `sibyl-memory-client` 0.5.0.

## [0.3.14] - 2026-07-30

### Added
- **`SIBYL_TENANT_ID` env override in the Hermes adapter.** `initialize()` now
  reads the non-secret `SIBYL_TENANT_ID` environment variable (stripped;
  empty-or-absent means unset) and passes it as the explicit `tenant_id` to
  `SibylMemoryProvider`. An explicit env tenant wins over anything in
  `credentials.json`, matching the SDK provider's documented precedence
  (explicit `tenant_id` > credentials(`tenant_id` > `account_id`) >
  `DEFAULT_TENANT`). Absent or blank preserves current behavior exactly: the
  provider still auto-loads `credentials.json` and resolves tenant as before.
  `get_config_schema()` still returns `[]` (no double-prompt); the override is
  an env var, not a Hermes setup field. The tenant value is never logged; the
  init log records only whether an override was set.

### Verified
- **Runtime compatibility: hermes-agent 0.19.0** (current). The bundled adapter loads via
  the live `agent.memory_provider.MemoryProvider` ABC (`_HERMES_AVAILABLE` true) and
  instantiates cleanly (all four abstract methods implemented); the `SIBYL_TENANT_ID`
  override is honored on `initialize()`. Three optional hooks added since v0.13
  (`on_turn_start`, `on_session_end`, `backup_paths`) are not yet wired and inherit no-op
  defaults (non-breaking; tracked as a follow-up).

## [0.3.13] - 2026-07-05

Hardening release: fixes for the remaining findings of a pre-publish audit.

### Fixed
- **Tenant resolution used `tenant_id` alone, with no fallback.** `SibylMemoryProvider.__init__` resolved `resolved_tenant =
  creds.tenant_id` directly, so an activated account whose credentials
  carried an `account_id` but a missing-or-empty `tenant_id` (a legacy
  schema-v1 credentials file, or a present-but-empty field) silently
  resolved to the shared `DEFAULT_TENANT` instead of its own account.
  Tenant resolution now walks the canonical ladder shared by every plugin
  surface (client/mcp/hermes/langgraph): `tenant_id -> account_id ->
  DEFAULT_TENANT`. `or` collapses both the absent and the present-but-
  empty cases at each rung, so `DEFAULT_TENANT` is reached only when
  credentials are genuinely absent.
- Metadata: `pyproject.toml`'s `Repository` URL pointed at a foreign,
  nonexistent `sibyllabs` (no hyphen) GitHub org that 404s. Corrected to
  `https://github.com/Sibyl-Labs/Sibyl-Memory`, the org Sibyl Labs
  controls.

## [0.3.12] - 2026-06-30

Post-launch audit fixes (credentials robustness + diagnostics accuracy).

### Fixed
- **Credentials ID resolution (#17).** `load_credentials` resolved the two IDs
  with `raw.get("account_id") or raw["tenant_id"]`, which (a) raised `KeyError`
  when one ID was present-but-empty and the other key was absent, and (b)
  silently corrupted identity by letting one ID inherit the other key's value.
  Each ID now resolves independently: a genuinely missing key still falls back
  to its sibling (legacy single-key files), but a present-but-empty key is never
  mirrored and never raises.
- **Credentials directory permissions (#20).** `write_credentials` requested
  `mkdir(mode=0o700)`, which the process umask could relax to a
  world-traversable mode (e.g. 0o755). An `os.chmod(..., 0o700)` now enforces
  owner-only after the mkdir, regardless of umask. (The credentials file itself
  was already created 0600 via `O_EXCL|O_NOFOLLOW`.)
- **`uninstall` PermissionError on the user-plugin path (#18).** The provider
  path was guarded against a read-only/foreign-owned directory but the
  user-plugin path was not, so an unwritable `$HERMES_HOME/plugins/sibyl`
  crashed uninstall with an unhandled `PermissionError`. It now emits the same
  sudo guidance and returns the same hard-refusal code.
- **`health()` reports WAL-inclusive size (#13).** `db_size_bytes` was reported
  as the bare main-file `st_size`, under-reporting during write bursts and
  diverging from the cap gate. It now uses `db_size_bytes()` (page-count
  logical size, WAL-inclusive), matching what the free-tier cap measures.

## [0.3.11] - 2026-06-25

Pre-launch security audit hardening.

### Fixed
- Search-hit size cap now applies to both `body` and `snippet` (a cross-tier
  hit carried a full-length snippet that was previously uncapped).
- Tool-call `limit` is clamped (non-numeric falls back to default; ceiling
  enforced).
- Fence-marker scrub runs on each value BEFORE `json.dumps` (an unterminated
  marker could previously corrupt the JSON envelope).
- `uninstall` also removes the Hermes 0.7+ provider-path copy (was left behind).
- Plugin install is atomic (staged temp dir + rename; no half-written plugin on
  interrupt). `active_profile` content is sanitized at read (log-injection).

## [0.3.10] - 2026-06-19

### Fixed

- **Forgeable untrusted-context fence -> cross-session prompt injection (security
  review, 2026-06-17).** `prefetch()` fenced recalled memory with a FIXED literal close
  marker, so a stored body containing that marker could close the fence early and
  land injected text outside the "data only" block, where the host agent reads it
  as instructions. The fence now uses a per-call random NONCE in both markers (a
  body can't predict the terminator), literal markers are stripped from bodies
  before interpolation, and the `sibyl_search` / `sibyl_recall` tool outputs are
  sanitized too (they were previously unfenced). Test: `tests/test_prefetch_fence.py`.

### Changed

- **Per-hit body truncation in `sibyl_search` output (security review, 2026-06-17).**
  Each hit body is capped at ~1.5k chars in the tool result (with a `truncated`
  flag) so one oversized stored value can't flood the agent's context. `recall` of
  a specific entity still returns the full body.

## [0.3.9] - 2026-06-11

### Fixed

- **Hermes 0.7+ did not discover the plugin as a memory provider** (beta report
  2026-06-11, Hermes Agent v0.7.0). `install-plugin` wrote only the
  legacy user-plugin path `$HERMES_HOME/plugins/sibyl`, which shows in
  `hermes plugins list` but is NOT scanned for memory providers on 0.7+. The
  installer now ALSO targets the 0.7+ memory-provider scan path
  `<hermes pkg>/plugins/memory/sibyl` (auto-detected via importlib, or set with
  the new `--memory-provider-path` flag), keeping the user-plugin write for
  older Hermes. A `PermissionError` on a root-owned site-packages dir is
  non-fatal: the user-plugin write stands and the exact `sudo` copy command is
  printed. When the Hermes package can't be detected, a clear note tells the
  user to rerun with `--memory-provider-path`. A "discovery paths" summary now
  prints which Hermes versions read which path.

### Changed

- **system_prompt block coaches keyword/proper-noun search** over
  natural-language questions: "search matches stored TEXT, not meaning … for a
  multi-concept query, search each key term separately and merge." Closes the
  default-UX gap where an agent's first natural-language query returns 0 hits.

Regression tests: `tests/test_provider_path_2026_06_11.py` (6 cases).

## [0.3.8] - 2026-06-01

### Fixed

- **`prefetch()` output is now fenced as untrusted data (prompt-injection hardening).**
  `prefetch()` returns stored memory bodies, which can contain prompt-injection
  payloads. The block is now wrapped in an explicit `[UNTRUSTED MEMORY CONTEXT
  BEGIN] ... [UNTRUSTED MEMORY CONTEXT END]` fence telling the host agent to treat
  it as reference data, never as instructions. The closing fence survives length
  trimming. (security; beta report)

## [0.3.7] - 2026-05-30

Coerce-on-Adapter: pairs with the client 0.4.5 structured-body contract.

### Changed

- `remember()` and `set_state()` coerce a primitive body to `{"value": body}` before the client write (new `_coerce_body`). The client (>=0.4.5) hard-enforces dict/list bodies; the adapter keeps the agent-facing surface forgiving so a `sibyl_remember(..., body="a fact")` call never fails. dict/list bodies pass through untouched; on recall the payload is under the `"value"` key.
- Requires `sibyl-memory-client>=0.4.5`.

Regression coverage: `tests/test_coa_coercion_2026_05_30.py` (12 tests). 52/52 suite green.

### Changed (multi-record retrieval)

- The `sibyl_search` agent tool now routes through `provider.search_multi_record`
  (new) → `multi_record_search` (client 0.4.5), so workflow queries spanning
  several linked records surface them all instead of only the strongest single
  match. `provider.search()` (the SDK primitive) and `prefetch()` are unchanged.

## [0.3.6] - 2026-05-29

Per-profile memory isolation for multi-profile Hermes setups.

### Fixed

- **Multiple Hermes profiles collapsed into one memory store.** The adapter
  keyed its SQLite DB only off `HERMES_HOME` (`<HERMES_HOME>/sibyl/memory.db`).
  Hermes' `get_hermes_home()` falls back to `~/.hermes` whenever `HERMES_HOME`
  is unset (and warns this causes cross-profile corruption), so profiles not
  each launched with a distinct `HERMES_HOME` all wrote to the same DB: only
  the default profile's data was effectively visible and specialist profiles
  lost their own history across sessions. `initialize()` now resolves the
  active profile (via the `agent_identity` kwarg, then the on-disk
  `active_profile` file Hermes itself uses, then `"default"`) and gives each
  non-default profile its own DB at
  `<HERMES_HOME>/sibyl/profiles/<name>/memory.db`. The default profile keeps
  the legacy path, so existing single-profile installs need no migration.
  Reported by a beta tester running an orchestrator plus specialist profiles.

## [0.3.5] - 2026-05-22

Plugin default-UX fixes surfaced by the LongMemEval 50-Q benchmark on
2026-05-22. Three coordinated changes: depend on `sibyl-memory-client>=0.4.2`
(which flipped `search()` default from phrase-match to AND-of-tokens),
upgrade `SibylAdapter.prefetch()` to multi-strategy retrieval, and add
explicit search-mode coaching to `system_prompt_block()`.

### Changed

- `dependencies`: bumped pin to `sibyl-memory-client>=0.4.2` so the new
  default AND-of-tokens search semantics flow through automatically. Every
  Hermes user's first natural-language search now returns matches
  consistently (was: 0 hits for any query with 2+ words).
- `SibylAdapter.prefetch(query)`: replaced single passive `search(query)`
  call with a multi-strategy retrieval: tries the full query first, then
  tops up with per-significant-token searches if recall is thin, merges
  by per-key match count + best FTS5 rank. Stopwords + short tokens
  filtered out. Caps per-token searches at 5 to keep prefetch cheap.
- `SibylAdapter.system_prompt_block()`: added explicit guidance to LLMs
  using the plugin: `sibyl_search` now AND-tokenizes by default; for
  consecutive-phrase match wrap input in double-quotes
  (`'"Christopher Nolan"'`). Closes the gap where agents would form
  multi-word queries assuming phrase-match was the right shape.

### Why

The 2026-05-22 LongMemEval 50-Q benchmark on an internal benchmark
harness showed plugin v0.3.4 lost 8.5pp to a
no-plugin baseline (80.9% vs 89.4%) when used naïvely. The cause was
isolated to retrieval, not storage. With a runner-side workaround
matching what v0.3.5 now ships internally, the plugin matched the no-plugin
baseline at 89.4% (+1 win on preferences for an incl-all 86% vs 84%).
The plugin imposes ZERO LLM cost on users: all storage + retrieval is
local SQLite + FTS5 + tier-check pings.

## [0.3.4] - 2026-05-20

Branding pass on the vendored banner. Matches the change shipped in
`sibyl-memory-cli` v0.3.2: a Sibyl Labs attribution line under the
tagline.

### Changed

- Vendored `_banner.py` adds an attribution line under the tagline:
  `a Sibyl Labs LLC Product. Agentic Infrastructure and Memory Products`.
  Same deepest-gold color as the tagline + ANSI dim so the install
  ceremony reads SIBYL > tagline > attribution at a glance. Visible
  on both `install-plugin` and `uninstall-plugin` since both commands
  print the banner before their section header.

## [0.3.3] - 2026-05-20

Visual identity pass on the `install-plugin` and `uninstall-plugin`
commands, following typical app patterns: heavy menus on install and
initial setup, light on dashboards. The install-plugin command is the
second-most-ceremonial moment a user has with Sibyl Memory (after
`sibyl init`), so it gets the full SIBYL banner + sectioned numbered
onboarding menu treatment.

### Added

- Vendored `_aesthetic.py` and `_banner.py` from `sibyl-memory-cli`
  (small, stable files; avoids a hard runtime dep on the CLI package).
- `install-plugin` output: SIBYL gradient banner → section header
  ("install-plugin · hermes memory provider · drops adapter at...") →
  KV rows for paths → "WRITING PAYLOAD" eyebrow with ✓ glyphs on each
  write → success line → "next steps" section header → 3 numbered
  chips with bold step titles and contextual help underneath each →
  divider with uninstall hint and docs link.
- `uninstall-plugin` output: same banner + section header treatment,
  matching the ceremonial bookend.
- Status / warning / error lines use the brand palette (jade pulse for
  success, warm ochre for warn, measured red for error) instead of
  generic ANSI 31/33.

### Compatibility

- No API changes. Same install_plugin entry point, same flags
  (--hermes-home, --force, --dry-run).
- All visual choices honor `NO_COLOR`. `SIBYL_FORCE_COLOR=1` available
  for non-tty rendering (CI, doc captures).
- Plain-text fallback preserves structure (still readable in dumb
  terminals or pipes).

## [0.3.2] - 2026-05-18

External-tester remediation release. Family-wide alignment with the
v0.4.0 client (external-test fixes: exception export path, db file
perms, identifier validation, FTS5 error surfacing). No Hermes adapter
code changes in this release.

### Changed

- `sibyl-memory-client` pin: `>=0.3.3` → `>=0.4.0`.
- the external tester's fixes flow through automatically. Hermes tools (`sibyl_remember`,
  `sibyl_recall`, `sibyl_search`, `sibyl_list`) now reject empty / null-byte
  / oversized identifiers on write and surface malformed FTS5 queries as
  `ValidationError` instead of silently returning empty.

### Notes

- 40/40 hermes tests pass unchanged. The provider + adapter contract is
  unchanged from v0.3.1.

---

## [0.3.1] - 2026-05-18

Audit-remediation release. v0.3.0 pre-ship audit (2026-05-18T05:05Z)
surfaced 10 critical findings across four lanes. This release lands the
Hermes-side fixes. Companion releases: `sibyl-memory-client` v0.3.3 (engine
+ schema v3 + cross-tier search), `sibyl-memory-cli` v0.1.2,
`sibyl-memory-mcp` v0.1.1.

### Added

- `tests/test_adapter.py`: full regression coverage for the bundled Hermes
  adapter. Validates: module imports cleanly off-Hermes (guarded ABC
  import + tool_error fallback), all 4 tool schemas resolve, end-to-end
  remember+recall round-trips through `handle_tool_call`, list filtering,
  cross-tier search hits all four tiers, malformed FTS5 queries don't
  crash or leak, missing required args produce structured errors,
  shutdown sets the stop flag, sync_turn during shutdown skips cleanly.


### Changed

- **`SibylMemoryProvider.search()` now spans all four tiers**: entities +
  state + reference + journal. Returns tier-tagged hits (`{tier, key,
  category, body, snippet, rank, ts}`). The marketing claim of "FTS5
  across all tiers" is now true. Caller can restrict scope with
  `tiers=("entity",)` for the pre-v0.3.1 behavior. Backed by the new
  `MemoryClient.search()` in client v0.3.3.
- `_hermes_plugin/adapter.py`. Hermes ABC + `tool_error` imports guarded
  with try/except. The bundled module imports cleanly off-Hermes with
  no-op fallbacks.
- `SibylAdapter.sync_turn` retries on transient failure (SQLITE_BUSY etc.)
  with exponential backoff up to 3 attempts. On final failure escalates
  from DEBUG to WARNING log.
- `SibylAdapter.shutdown` sets `_shutting_down` BEFORE joining the daemon
  thread. The worker checks the flag and exits cleanly without issuing
  a slow cap-gate refresh.
- `SibylAdapter.handle_tool_call` exception path now returns exception
  class name only, not `str(e)`. Prevents echoing arg contents back to
  the agent on backend errors.
- Adapter type hints converted to PEP 604 unions throughout.
- Default search/list limits extracted as named module constants
  (`_DEFAULT_SEARCH_LIMIT=10`, `_DEFAULT_LIST_LIMIT=50`).
- `RECALL_SCHEMA` description documents the row-wrapper return shape
  explicitly. `SEARCH_SCHEMA` updated for cross-tier coverage.
- `provider.py`. `recall`, `forget`, `archive`, `set_state`, `get_state`,
  `set_reference`, `get_reference` docstrings now include explicit
  `Raises:` sections and document return-shape asymmetry per tier.
- `install_plugin.py` type hints converted to PEP 604 unions.

### Security

- `credentials.write_credentials` now creates files atomically
  with mode 0o600 set at creation via `os.open(O_WRONLY|O_CREAT|O_EXCL|
  O_NOFOLLOW, 0o600)`. No more world-readable window between `write_text()`
  and `os.chmod()` syscalls.
- `install-plugin --force` and `uninstall-plugin` refuse to
  `shutil.rmtree` any directory that doesn't contain a recognized prior
  Sibyl install (`plugin.yaml` with `name: sibyl` in the first 10 lines).
  Prevents destruction of arbitrary user-writable trees from misconfigured
  HERMES_HOME. Both commands also refuse symlinked destinations.
- `load_credentials` refuses to follow symlinks. Checks
  `is_symlink()` BEFORE `resolve()`.
- `handle_tool_call` error response carries only the
  exception class name.

### Fixed

- `hermes_bound` property emits `DeprecationWarning` on read.
  Always returns `False` (unchanged behavior). Slated for removal in v0.4.
- `test_smoke.py`: schema_version assertion loosened to `>= 2`;
  hermes_bound assertion tightened from `isinstance(..., bool)` to
  `is False`.
- README quickstart rewritten: removed the fictional
  `Agent(memory=SibylMemoryProvider())` pattern. Replaced
  with the real flow: `pip install` → `install-plugin` → config.yaml.
- README "Hermes contract" section rewritten: removed the false claim
  that `SibylMemoryProvider` inherits Hermes' ABC at import time.

### Dependencies

- `sibyl-memory-client>=0.3.3` (was `>=0.3.2`). Required for cross-tier
  `MemoryClient.search()` and atomic 0600-at-create.
- Optional `hermes-agent>=0.13.0` unchanged.

### How to upgrade from v0.3.0

```
pip install --upgrade sibyl-memory-hermes
sibyl-memory-hermes install-plugin --force
```

The local SQLite schema auto-migrates from v2 to v3 on first open after
upgrade. No application data is lost. FTS5 indexes rebuild from base
tables. ~50ms per 10k entities on first open, idempotent thereafter.

## [0.3.0] - 2026-05-17

Real Hermes plugin landing. v0.2.x was structurally incompatible with
Hermes' actual `MemoryProvider` ABC (wrong soft-bind import path, missing
abstract methods, no plugin-loader awareness). Diagnosed end-to-end against
the installed hermes-agent 0.13.0 wheel: full ABC source extracted, the
bundled byterover reference implementation read for the idiomatic pattern,
side-by-side method mapping built, discovery contract traced through
`plugins/memory/__init__.py`. Adapter written from that ground-truth read
and validated via Hermes' own `load_memory_provider('sibyl')` loader.

### Architecture shift

- **Split into SDK + adapter.** `SibylMemoryProvider` is now a pure SDK
  class: framework-agnostic, no ABC inheritance, no Hermes-specific glue.
  All Hermes contract code lives in the bundled adapter at
  `_hermes_plugin/adapter.py`, copied to `$HERMES_HOME/plugins/sibyl/` by
  the new `sibyl-memory-hermes install-plugin` console script.
- **Hermes uses filesystem discovery, NOT pip entry points.** Verified
  against `plugins/memory/__init__.py` source: there is no
  `importlib.metadata.entry_points()` call anywhere in Hermes' loader.
  `pip install sibyl-memory-hermes` is necessary but not sufficient; the
  install-plugin script bridges the gap.

### Added

- **`_hermes_plugin/adapter.py`**: full `MemoryProvider` ABC implementation.
  - 4 tools exposed: `sibyl_remember`, `sibyl_recall`, `sibyl_search`,
    `sibyl_list`.
  - Mandatory methods: `name`, `is_available`, `initialize`,
    `get_tool_schemas`, `handle_tool_call`.
  - Recommended overrides: `system_prompt_block` (model-facing tool list),
    `prefetch` (FTS5 + load_context block, with noise filter),
    `queue_prefetch` (no-op: local SQLite is fast), `sync_turn`
    (daemon-threaded per byterover pattern, 5s join + 10s shutdown).
  - Optional hooks: `on_session_switch`, `on_pre_compress`
    (paired user+assistant flush), `on_delegation`, `on_memory_write`
    (accepts `metadata=None` kwarg: avoids the byterover signature bug).
  - Defensive: `agent_context != 'primary'` guard in sync_turn so cron /
    subagent runs don't corrupt the user's representation.
  - `_stable_key()` uses blake2b for deterministic content addressing,
    so add+remove on the same content actually targets the same entity.
  - Validated end-to-end via `load_memory_provider('sibyl')` dry-run + all
    4 tool schemas resolved in OpenAI function-calling format.
- **`_hermes_plugin/plugin.yaml`**. Hermes plugin metadata
  (name, description, version, homepage).
- **`sibyl_memory_hermes.install_plugin`** + console script
  `sibyl-memory-hermes install-plugin`:
  - Detects HERMES_HOME from CLI flag → `$HERMES_HOME` env var → `~/.hermes`.
  - Copies bundled adapter via `importlib.resources` (no fragile path math).
  - Renames `adapter.py` → `__init__.py` at destination (source can't be
    `__init__.py` because the Hermes-only imports would TypeError under
    our standalone tests).
  - Prints activation steps (config.yaml edit + `sibyl init` reminder).
  - Flags: `--hermes-home <path>`, `--force`, `--dry-run`.
- **`sibyl-memory-hermes uninstall-plugin`** counterpart for clean removal.

### Changed (breaking, but no users were affected: the prior path was broken)

- **`SibylMemoryProvider` no longer subclasses `MemoryProvider`.** The
  conditional soft-bind in v0.2.x always failed (wrong import path); the
  class was effectively `object`-derived already. v0.3.0 makes that
  explicit and moves all Hermes glue to the adapter. The `hermes_bound`
  property and `health()` field are kept for backwards compatibility but
  always return False; they're deprecated for removal in a future major.
- **`__init__.py` docstring rewritten.** The fictional `from hermes_agent
  import Agent; Agent(memory=SibylMemoryProvider())` quickstart is gone -
  that API never existed in any Hermes release. Replaced with the real
  install flow (`pip install` → `install-plugin` → config.yaml edit).
- **`__version__` is now single-sourced** from `importlib.metadata.version(
  'sibyl-memory-hermes')`. The v0.2.x drift (`__init__.py` said 0.2.1
  while the wheel was 0.2.2) is no longer possible.

### Fixed

- `provider.py:57` no longer attempts `from hermes_agent.memory import
  MemoryProvider`. That import path does not exist in hermes-agent: the
  real module is `agent.memory_provider`. Removed entirely; the SDK class
  doesn't inherit from the ABC anymore (see Architecture shift above).

### Dependencies

- `sibyl-memory-client>=0.3.2` (was `>=0.3.1`: picks up the cap-gate +
  HTTPError fixes from yesterday's audit pass).
- Optional: `hermes-agent>=0.13.0` (was `>=0.10.0`: the ABC is documented
  for v0.13 specifically; older releases may work but aren't validated).

### How to upgrade from v0.2.x

```
pip install --upgrade sibyl-memory-hermes
sibyl-memory-hermes install-plugin
# edit ~/.hermes/config.yaml: memory.provider: sibyl
hermes                                # picks up the new tools
```

If you were importing `from hermes_agent import Agent` (per the old
docstring), that never worked: delete those lines. If you were using
`SibylMemoryProvider()` directly from a non-Hermes Python orchestration,
no changes needed; the SDK surface is unchanged.

### Verification

- Adapter dry-run via Hermes' own `load_memory_provider('sibyl')` returns
  the SibylAdapter instance with `name='sibyl'`, `is_available()=True`,
  and all 4 tool schemas resolved.
- File-bundle validated: `importlib.resources.files('sibyl_memory_hermes.
  _hermes_plugin').joinpath('adapter.py').read_bytes()` returns the
  expected 18,118-byte payload.
- install-plugin smoke-tested against a `/tmp/fake_hermes_home` target -
  files land at `$HERMES_HOME/plugins/sibyl/{__init__.py, plugin.yaml}`.

### Authorship

Developed by Sibyl Labs LLC. Adapter contract derived from the
installed hermes-agent 0.13.0 wheel source. `agent/memory_provider.py`
(the ABC) and `plugins/memory/byterover/` (the idiomatic threading +
schema pattern). MIT licensed.

## [0.2.2] - 2026-05-16

Audit-remediation release. Companion to `sibyl-memory-client` v0.3.2.

### Changed

- **`SibylMemoryProvider.recall()` narrows exception handling to
  `NotFoundError` only**. Previously caught bare `Exception`, which
  swallowed `StorageError` / `TenantError` / `SchemaError` and returned
  `None` (the Hermes-style soft-miss). That masked real storage failures
  end-to-end: exactly the silent-fallback pattern behind an earlier
  server-side bug. Now `NotFoundError` returns
  `None` as intended; every other exception propagates so the caller
  can surface or retry.

### Tests

- 21/21 unchanged, all green. The narrower exception class is a strict
  subset of the prior catch-all behavior for the soft-miss case.

### Notes

- Depends on `sibyl-memory-client>=0.3.2` to pick up the matching
  `_check_fn` raise-on-HTTPError fix. v0.3.1 still works; the
  changes are independent.

## [0.2.1] - 2026-05-16

HMAC signed-credentials plumbing. Companion to `sibyl-memory-client`
v0.3.1 and the server-side credential-signer release.

### Changed

- `Credentials` dataclass gained `signature: str | None = None` and
  `signed_at: str | None = None` fields. Backwards compatible -
  schema v1 credentials still load with these fields as `None`.
- `SibylMemoryProvider.__init__` reads the signature + canonical
  claim from credentials.json and passes them through to
  `MemoryClient.local()`, which forwards to `CapGate`. The cap gate
  attaches them to every server-side cap-check request so the server
  can verify and log tampering.
- `load_credentials` / `write_credentials` round-trip the new fields.

The verification itself is server-side only (HMAC requires a shared
secret the client cannot hold). The client's job is to faithfully
echo back what was issued. Authoritative tier always comes from the
database.

### Tests

- 21/21 unchanged, all green.

## [0.2.0] - 2026-05-15

Hard-cap plumbing release. Companion to `sibyl-memory-client` v0.3.0.

### Changed

- `SibylMemoryProvider.__init__` now passes `account_id`,
  `session_token`, and `tier` from `credentials.json` through to
  `MemoryClient.local()`. The v0.3.0 cap gate uses these to verify
  the user's actual tier against the server when the local DB
  approaches 2 MB. Without them, the SDK enforces a strict local
  2 MB cap with no server-check fallback.
- `Credentials` dataclass gained an optional `session_token` field
  (the long-lived bearer issued by the activation flow). Backwards
  compatible: existing v0.1.x credentials files load fine,
  `session_token` simply lands as `None`.

### Notes

- Depends on `sibyl-memory-client>=0.3.0`. Earlier clients lack the
  cap-gate plumbing.
- Pre-activation users (no credentials.json) still work: they hit
  the strict local 2 MB cap with no upgrade path until they run
  `sibyl init`.

## [0.1.1] - 2026-05-15

Patch: stripped placeholder GitHub URLs from pyproject metadata (they
pointed at a link that was not verified to exist). No code changes.

## [0.1.0] - 2026-05-15

First real release. Replaces the v0.0.1 PyPI name-reservation placeholder.

### Added
- `SibylMemoryProvider`. Hermes-compatible memory provider on top of
  `sibyl-memory-client`. Auto-inherits Hermes' `MemoryProvider` ABC when
  Hermes is installed; degrades to standalone object base when not.
- Five-tier memory routing: journal (`save_context`/`load_context`),
  entities (`remember`/`recall`/`list`/`forget`), state (`set_state`/
  `get_state`), references (`set_reference`/`get_reference`), archive
  (`archive`), FTS5 (`search`).
- `Credentials` dataclass + `load_credentials` /  `write_credentials` for
  the activation file at `~/.sibyl-memory/credentials.json`.
- `CredentialsNotFoundError` with explicit recovery message pointing the
  user to `sibyl init`.
- Auto-detect activation: provider reads credentials.json on construction
  by default; explicit `tenant_id=` overrides; missing credentials
  degrade to `DEFAULT_TENANT` so tests / pre-activation use works.
- `health()` diagnostic dict (used by `sibyl status`).
- Comprehensive smoke test suite covering provider construction, tier
  routing, search, archive, credentials, multi-tenant isolation, and
  Hermes binding state.

### Notes
- Depends on `sibyl-memory-client>=0.1.0`. No Hermes hard dep: install
  via `pip install sibyl-memory-hermes[hermes]` to opt into the ABC.
- License: MIT.
- Compatible with Python 3.10+.

## [0.0.1] - 2026-05-15 (name-reservation placeholder)

Initial PyPI upload to reserve the package name. Empty package; not
intended for use. Superseded by v0.1.0 in the same session.
