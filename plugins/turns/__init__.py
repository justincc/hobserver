"""The Turns view (blueprint `turns`) — per-turn waterfalls from the
NeMo Relay ATOF stream.

Reader per docs/design/adr/0002: tailer (byte-offset incremental read) → parser
(JSONL line → typed event) → index (spine cached in SQLite, payloads left in
the log, docs/design/adr/0011) → assembler (events → sessions → turns →
waterfall), with `spans` reading what each span holds. Views refresh the
index on each request and assemble in memory; the turn page reads back the
payloads of the one turn it is showing.

Per ADR 2's fail-open caveat, the page states loudly when the source is
missing or silent instead of rendering an empty timeline,
and parse errors / assembly anomalies are always surfaced, never dropped —
as collapsed problem sections on the turn-list page only, so turn pages
stay uncluttered.
"""

import importlib
import os
import re
import time
from typing import Optional

from flask import (Blueprint, abort, current_app, redirect, render_template,
                   request, url_for)
from werkzeug.routing import BuildError

import hermes_paths
from console import console
from plugins.turns import fulltext, skills, skill_provenance, skill_index
from plugins.turns.assembler import assemble, containing_turn
from plugins.turns.atof_index import (AtofIndex, default_index_path,
                                        hydrate_span, hydrate_turn)
from plugins.turns.index_builder import IndexBuilder, IndexBuilding
from plugins.turns.tailer import file_size
from providers import USAGE_SHAPES, check_shapes
from scope_spec import (SpecTable, check_readers, check_result_readers,
                                        check_table, full_for, full_link,
                                        render_macro, resolve_full,
                                        resolve_source, rows_for)
from plugins.turns.scopes import SCOPES, SCOPES_BY_CATEGORY
from plugins.turns.spans import (RESULT_READERS, Span,
                                  apply_result_readings,
                                  resolve_memory_entries,
                                  resolve_tool_result_links)

PLUGIN_API = 1
bp = Blueprint("turns", __name__, template_folder="templates")
TAB_LABEL = "Turns"
URL_PREFIX = "turns"

# An in-flight turn silent this long is treated as a lost end mark, not a
# running prompt, and dropped from the in-flight strip. Two hours: an agentic
# turn can legitimately go quiet for many minutes — a slow model call or a long
# tool run emits no ATOF events meanwhile — so a short cutoff would retire turns
# that are still working.
STALE_AFTER_US = 2 * 60 * 60 * 1_000_000

# Turns per page of the turn list. Page 1 is the newest. The list polls, and
# every poll re-renders and re-parses the whole page, so this bounds that cost
# however long the log grows.
TURNS_PER_PAGE = 100

# The `(89% cached)` figure on the prompt token row is tinted by how much of the
# prompt was served from cache, so a reader can see the split at a glance without
# reading the number. The tint is a colour drawn from a list of bands, each a
# colour that applies from a percent upward; the figure takes the last band it
# reaches. Nothing here is a fixed count or a colour name — the bands are opaque
# ordered data, so an operator can configure two, three or ten of them, in any
# palette, with no notion of "the red one" baked into the code. The number is
# always printed beside the tint, so the colour only ever reinforces a fact
# already on the page (design principle 4). The default is three bands tuned to
# read on the app's light surfaces. `cache_share_config` is the one reader.
CACHE_SHARE_DEFAULTS = {
    "bands": [
        {"from": 0, "color": "#c0392b"},     # cold — little or none cached
        {"from": 30, "color": "#a07b12"},    # amber
        {"from": 90, "color": "#1f8a3b"},    # hot — nearly all cached
    ],
}

_HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{3}([0-9a-fA-F]{3})?$")


def _default_bands():
    """A fresh copy of the default bands, so a caller cannot mutate the module
    table by editing what it was handed."""
    return [dict(band) for band in CACHE_SHARE_DEFAULTS["bands"]]


def cache_share_config(settings, warn=None):
    """The prompt-row cache tint as an ordered list of `{from, color}` bands.

    `cache_share.bands` in this tab's settings, each band a colour that applies
    from its `from` percent upward; classification takes the last band a figure
    reaches (`_cache_share_context`). Absent, the default three bands are used.

    Read defensively and never fatally (design-principles §1, degrade to the
    generic per component): a band whose `from` is not an int in 0..100 or whose
    `color` is not a `#rgb`/`#rrggbb` string is dropped with a warning, and if
    that leaves no bands at all the default list is used. Bands are sorted by
    `from`, so the config may list them in any order.
    """
    raw = settings.get("cache_share") or {}
    if not isinstance(raw, dict):
        if warn:
            warn("cache_share: expected a table, got %s; using defaults"
                 % type(raw).__name__)
        return {"bands": _default_bands()}

    if "bands" not in raw:
        return {"bands": _default_bands()}

    raw_bands = raw["bands"]
    if not isinstance(raw_bands, (list, tuple)):
        if warn:
            warn("cache_share.bands: expected a list, got %s; using defaults"
                 % type(raw_bands).__name__)
        return {"bands": _default_bands()}

    bands = []
    for i, band in enumerate(raw_bands):
        if not isinstance(band, dict):
            if warn:
                warn("cache_share.bands[%d]: expected a table, got %s; dropped"
                     % (i, type(band).__name__))
            continue
        start = band.get("from")
        color = band.get("color")
        if isinstance(start, bool) or not isinstance(start, int) \
                or not 0 <= start <= 100:
            if warn:
                warn("cache_share.bands[%d].from: expected an integer percent "
                     "0..100, got %r; band dropped" % (i, start))
            continue
        if not isinstance(color, str) or not _HEX_COLOR.match(color):
            if warn:
                warn("cache_share.bands[%d].color: expected a #rgb/#rrggbb "
                     "colour, got %r; band dropped" % (i, color))
            continue
        bands.append({"from": start, "color": color})

    if not bands:
        if warn:
            warn("cache_share.bands: no usable bands; using defaults")
        return {"bands": _default_bands()}

    bands.sort(key=lambda b: b["from"])
    return {"bands": bands}


def atof_path(settings):
    """The ATOF log to read: the `atof_log` setting, else the nemo_relay
    exporter's default under the hermes config dir. A path is always returned
    — if it does not exist this tab says so itself, naming the path it looked
    at, which beats the vaguer unconfigured state."""
    if settings.get("atof_log"):
        return settings["atof_log"]
    return os.path.join(hermes_paths.hermes_config_dir(), "nemo-relay",
                        "atof", "hermes-atof.jsonl")


def index_db_path(settings):
    """Where this tab caches its index of the log (ADR 11).

    The `index_db` setting, else a file of our own named after the log. Never
    beside the log — that directory is hermes'. Deleting the file costs a
    rebuild and nothing else; it holds no fact the log does not.
    """
    if settings.get("index_db"):
        return settings["index_db"]
    return default_index_path(atof_path(settings))


def spec_modules(settings):
    """Modules contributing scope specs, from the `scope_specs` setting.

    A string is accepted as well as a list, because writing one module path
    without brackets is the obvious thing to try.
    """
    value = settings.get("scope_specs") or []
    if isinstance(value, str):
        value = [value]
    return [str(v) for v in value] if isinstance(value, (list, tuple)) else []


def provider_modules(settings):
    """Modules contributing provider usage shapes, from `provider_specs`.

    A string is accepted as well as a list, for the same reason `scope_specs`
    accepts one: writing a single module path without brackets is the obvious
    thing to try.
    """
    value = settings.get("provider_specs") or []
    if isinstance(value, str):
        value = [value]
    return [str(v) for v in value] if isinstance(value, (list, tuple)) else []


def usage_shape_table(settings):
    """This tree's provider shapes with any contributed module in front (ADR 13).

    Returns `(shapes, notes)`. Contributed shapes are tried **first**, not
    merged: a shape is a probe, and the built-in `openai_compatible` claims
    any payload carrying a recognisable OpenAI-ish key. Something more
    specific can only win by being asked first, which is the same
    "most explicit wins" rule `spec_table` applies by merging.

    A module that cannot be imported, offers no shapes, or offers malformed
    ones is reported and skipped — its provider's counts fall back to the
    built-in reading, which is what they were before it was installed. It
    never takes the tab down: the log still renders, minus one provider's
    token rows.
    """
    shapes = list(USAGE_SHAPES)
    notes = []
    for path in provider_modules(settings):
        note = {"label": "provider spec", "path": path, "from": "settings",
                "required": False, "problem": None}
        try:
            module = importlib.import_module(path)
            contributed = getattr(module, "USAGE_SHAPES", None)
            if not contributed:
                raise ValueError("no USAGE_SHAPES in module")
            faults = check_shapes(contributed)
            if faults:
                raise ValueError("; ".join(faults))
        except Exception as exc:  # noqa: BLE001 - third-party module
            note["problem"] = f"{type(exc).__name__}: {exc}"
            notes.append(note)
            continue
        named = ", ".join(s.name for s in contributed)
        note["from"] = f"settings, tried before {USAGE_SHAPES[0].name} ({named})"
        shapes = list(contributed) + shapes
        notes.append(note)
    return tuple(shapes), notes


def tab_spec_tables(app):
    """Scope specs, span readers and result readers the other loaded tabs
    contribute (ADR 10, ADR 17, ADR 26).

    A tab that owns a kind of span describes it itself — mem0's spans are
    declared in `plugins/memory/mem0/scopes.py` and read in `plugins/memory/mem0/spans.py`,
    not here — and the shell collects them before any tab registers. Reading
    them from `app.extensions` rather than importing anything keeps ADR 4's
    rule intact: this tab knows no other plugin by name.

    Their lifetime is the contributing tab's. Disable that tab and its specs
    go with it, which is what stops a span linking to a page nobody serves.

    A fault in either table skips the whole contribution: the two arrive
    from one module and describe one tool between them, and half of it —
    rows naming readings that never loaded — is worse than the payload dump
    they replace.
    """
    out = []
    for name, tables in (app.extensions.get("tab_scopes") or {}).items():
        by_name = tables.get("SCOPES") or {}
        by_category = tables.get("SCOPES_BY_CATEGORY") or {}
        readers = tables.get("SPAN_READERS") or {}
        result_readers = tables.get("RESULT_READERS") or {}
        # This tab exposes SCOPES too — it owns the specs for hermes' own
        # tools — and the shell offers them back like any other tab's. They
        # are already the base here, so skip them rather than merging a table
        # over itself and reporting it as a contribution.
        if by_name is SCOPES or by_category is SCOPES_BY_CATEGORY:
            continue
        faults = (check_table(by_name, by_category) + check_readers(readers)
                  + check_result_readers(result_readers))
        out.append({"tab": name, "by_name": by_name,
                    "by_category": by_category, "readers": readers,
                    "result_readers": result_readers,
                    "problem": "; ".join(faults) if faults else None})
    return out


def spec_table(settings, app=None):
    """This tree's scope specs with any contributed module laid over them.

    Later wins: someone whose tool payload differs from hermes' replaces our
    handling of it rather than losing to it, and the override is named in the
    startup banner rather than applied silently (ADR 7). A module that cannot
    be imported, or that offers no table, is reported and skipped — the
    scopes it would have described fall back to the generic payload renderer,
    which is what they had before it was installed.
    """
    table = SpecTable(dict(SCOPES), dict(SCOPES_BY_CATEGORY),
                      result_readers=dict(RESULT_READERS))
    notes = []
    # Three layers, each overriding the last: this tree's defaults, then what
    # the loaded tabs contribute, then modules named in settings — most
    # explicit wins, and every override is named in the banner.
    for contributed in (tab_spec_tables(app) if app is not None else []):
        note = {"label": "scope spec", "path": f"tab {contributed['tab']}",
                "from": "contributed", "required": False,
                "problem": contributed["problem"]}
        if note["problem"] is None:
            taken = table.overrides_of(contributed["by_name"],
                                       contributed["by_category"],
                                       contributed["readers"],
                                       contributed["result_readers"])
            taken += _shadowed_properties(contributed["readers"])
            if taken:
                note["from"] = f"contributed, overriding {', '.join(taken)}"
            table = table.merged_with(contributed["by_name"],
                                      contributed["by_category"],
                                      contributed["readers"],
                                      contributed["result_readers"])
        notes.append(note)
    for path in spec_modules(settings):
        note = {"label": "scope spec", "path": path, "from": "settings",
                "required": False, "problem": None}
        try:
            module = importlib.import_module(path)
            by_name = getattr(module, "SCOPES", None) or {}
            by_category = getattr(module, "SCOPES_BY_CATEGORY", None) or {}
            readers = getattr(module, "SPAN_READERS", None) or {}
            result_readers = getattr(module, "RESULT_READERS", None) or {}
            if not isinstance(by_name, dict) or not isinstance(by_category, dict):
                raise TypeError("SCOPES must be a dict of scope name to Scope")
            # Readers alone are a legitimate module: replacing this app's
            # reading of a payload without touching how it shows is exactly
            # the override design principle 1 allows (ADR 17). What is not
            # legitimate is a module that does nothing, which is what this
            # catches.
            if not by_name and not by_category and not readers \
                    and not result_readers:
                raise ValueError("no SCOPES, SPAN_READERS or RESULT_READERS "
                                 "in module")
            faults = (check_table(by_name, by_category)
                      + check_readers(readers)
                      + check_result_readers(result_readers))
            if faults:
                raise ValueError("; ".join(faults))
        except Exception as exc:  # noqa: BLE001 - third-party module
            note["problem"] = f"{type(exc).__name__}: {exc}"
            notes.append(note)
            continue
        taken = (table.overrides_of(by_name, by_category, readers,
                                    result_readers)
                 + _shadowed_properties(readers))
        if taken:
            note["from"] = f"settings, overriding {', '.join(taken)}"
        table = table.merged_with(by_name, by_category, readers,
                                  result_readers)
        notes.append(note)
    return table, notes


def _shadowed_properties(readers) -> list:
    """Which of these readers stand in front of a `Span` property of the
    same name, for the startup line.

    A reader beating a property is legitimate — someone whose payload
    differs from hermes' replaces our reading of it (design principle 1) —
    but it is the kind of override nothing else would show: the rows keep
    rendering, with different values in them. `SpecTable.overrides_of`
    cannot see it, because a property is not in any table.
    """
    return sorted(f"Span.{name}" for name in (readers or {})
                  if hasattr(Span, name))


def sources(settings):
    """What this tab reads, for the startup banner (ADR 5).

    Not required: the log is allowed to be absent — hermes may simply not have
    run with the exporter on — and the tab explains that itself rather than
    being replaced by a shell error page. Contributed spec modules are listed
    the same way, so an override or a failed import is visible at startup
    beside the log it renders.
    """
    path = atof_path(settings)
    entries = [{"label": "ATOF log", "path": path, "required": False,
                "problem": None if os.path.exists(path) else "no such file"}]
    entries.append({"label": "ATOF index",
                    "path": index_db_path(settings),
                    "required": False, "problem": None})
    entries.extend(spec_table(settings)[1])
    entries.extend(usage_shape_table(settings)[1])
    # The skill roots the skill view (ADR 22) is confined to. Not required —
    # a root that is absent simply holds no skills to open — but named here
    # because they are files this tab reads, and a reader looking for
    # "what does this touch" should find them.
    for root in skills.skill_roots(settings):
        entries.append({"label": "skill root", "path": root, "required": False,
                        "problem": None if os.path.isdir(root)
                        else "no such directory"})
    return entries


def init_app(app, settings):
    """Resolve the source once, at registration, so every request and the
    banner agree on which file this tab is reading.

    The spec table is resolved here too: importing a contributed module is
    startup work, not per-request work, and a turn page polling every 2 s
    must not pay for it.
    """
    app.config["ATOF_PATH"] = atof_path(settings)
    app.config["ATOF_INDEX_DB"] = index_db_path(settings)
    app.config["SCOPE_SPECS"] = spec_table(settings, app)[0]
    app.config["USAGE_SHAPES"] = usage_shape_table(settings)[0]
    # Resolved once, like the sources above: the skill view (ADR 22) confines
    # every read to these, and reading config.yaml on each request is startup
    # work a polling page must not pay for.
    app.config["SKILL_ROOTS"] = skills.skill_roots(settings)
    app.config["CACHE_SHARE"] = cache_share_config(settings, warn=app.logger.warning)
    _warm_index(app)


@bp.context_processor
def _cache_share_context():
    """Give this tab's templates the cache-tint bands resolved in `init_app`.

    A blueprint context processor, so it reaches only pages this tab serves —
    the shell and other tabs never see these names. `cache_share_band` maps a
    share percent to its band index; the page turns that into a `cache-b{i}`
    class and `cache_share_bands` gives the colours those classes are painted
    (the `_cache_share_style` partial). Falls back to the defaults if a request
    somehow arrives before `init_app` ran.
    """
    cfg = current_app.config.get("CACHE_SHARE", CACHE_SHARE_DEFAULTS)
    bands = cfg["bands"]

    def band(pct):
        # The last band the figure reaches — bands are sorted ascending, so the
        # highest `from` not above pct wins. A figure below the first band's
        # `from` still takes that first band, which is the floor.
        if pct is None:
            return None
        index = 0
        for i, b in enumerate(bands):
            if b["from"] <= pct:
                index = i
            else:
                break
        return index

    return {"cache_share_band": band, "cache_share_bands": bands}


def _index_report(state, announced: Optional[str] = None) -> str:
    """One console line saying what bringing the index up to date came to.

    The distinction the reader is usually after is reused-vs-rebuilt: a
    rebuild re-reads the whole log (~20 s on a multi-gigabyte one) and is the
    reason a first page can stall, so it says how long it took, and why it
    happened unless that is `announced`, the reason the line before it gave.
    Reuse and a small extend are the fast, ordinary cases.
    """
    # "ATOF log lines" not just "lines": the count is how far through the log
    # the index reaches, not a number of turns, spans or index rows.
    lines = f"{state.indexed_lines:,} ATOF log lines"
    if state.action == "rebuilt":
        rebuilt = f"ATOF index rebuilt in {state.seconds:.1f}s ({lines})"
        if state.reason and state.reason != announced:
            rebuilt += f" — {state.reason}"
        return rebuilt
    if state.action == "extended":
        return (f"ATOF index extended in {state.seconds:.1f}s "
                f"(+{state.lines:,} lines, {lines} total)")
    return f"ATOF index reused from cache ({lines})"


def _duration_human(seconds: float) -> str:
    """A rough duration, to the unit worth saying: 40s, 3 min, 1 h 10 min."""
    seconds = max(1, round(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes = round(seconds / 60)
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min" if minutes else f"{hours} h"


def _read_estimate(size: int, seconds: Optional[float]) -> str:
    """How long reading `size` bytes of log should take, for the line said
    before it: `seconds`, at the speed of the last timed rebuild, or just the
    size when there has been none."""
    if seconds is None:
        return (f"{bytes_human(size)} to read, no earlier rebuild to estimate "
                "the time from")
    return (f"{bytes_human(size)} to read, about {_duration_human(seconds)} at "
            "the last rebuild's speed")


def _announce_refresh(reason: Optional[str], size: int,
                      seconds: Optional[float]) -> None:
    """Say on the console that a refresh worth mentioning is starting."""
    estimate = _read_estimate(size, seconds)
    if reason is None:
        console(f"Turns: ATOF index is behind the log; catching up — {estimate}")
        return
    console(f"Turns: ATOF index is stale ({reason}); rebuilding — {estimate}")
    note = getattr(reason, "note", None)
    if note:
        console(f"Turns: {note}")


def _announce_failure(exc: Exception) -> None:
    console(f"Turns: could not read the ATOF index "
            f"({type(exc).__name__}: {exc}); will retry on request")


def _new_builder(index: AtofIndex) -> IndexBuilder:
    return IndexBuilder(
        index,
        on_start=lambda build: _announce_refresh(build.reason, build.size,
                                                 build.estimate),
        on_done=lambda build, state: console(
            f"Turns: {_index_report(state, announced=build.reason)}"),
        on_error=_announce_failure)


def _warm_index(app):
    """Bring the index up to date at startup, and say on the console whether
    that reused the cache or rebuilt it.

    A refresh too long for a request runs in the background from here, so the
    app starts serving at once and this tab shows a holding page until it is
    done (`index_builder`). The builder is stored where `get_builder` looks,
    so the first request finds the same one.

    Degrades per component (design principle 1): a log that is absent, or an
    index that will not open, is the tab's own to report at request time, so
    neither stops the app coming up.
    """
    path = app.config["ATOF_PATH"]
    if not os.path.exists(path):
        return
    db_path = app.config.get("ATOF_INDEX_DB") or default_index_path(path)
    index = AtofIndex(path, db_path, app.config.get("USAGE_SHAPES"))
    builder = _new_builder(index)
    try:
        reason = index.rebuild_pending()
        size = file_size(path)
        if reason is not None and size <= builder.max_bytes:
            _announce_refresh(reason, size, index.rebuild_seconds_estimate())
        state = builder.refresh()
    except IndexBuilding:
        app.extensions["atof_builder"] = builder
        console("Turns: serving a holding page until the index is ready")
        return
    except Exception as exc:  # noqa: BLE001 - a bad index must not stop serving
        _announce_failure(exc)
        return
    app.extensions["atof_builder"] = builder
    console(f"Turns: {_index_report(state, announced=reason)}")


def get_builder() -> IndexBuilder:
    """The app-lifetime index for the configured ATOF path, with what keeps
    it current."""
    path = current_app.config["ATOF_PATH"]
    db_path = current_app.config.get("ATOF_INDEX_DB") or default_index_path(path)
    shapes = current_app.config.get("USAGE_SHAPES")
    builder = current_app.extensions.get("atof_builder")
    index = builder.index if builder is not None else None
    if (index is None or index.log_path != path or index.db_path != db_path
            or index.usage_shapes != (tuple(shapes) if shapes else None)):
        builder = _new_builder(AtofIndex(path, db_path, shapes))
        current_app.extensions["atof_builder"] = builder
    return builder


# How often the holding page reloads itself.
HOLDING_REFRESH_SECONDS = 3


@bp.errorhandler(IndexBuilding)
def _holding_page(exc):
    """What every page of this tab is while the index is being built.

    A 503, so the live-poll script leaves a page that is already open as it
    is until there is something to swap in. The `Refresh` header reloads the
    address asked for, which becomes the real page once the index is ready.
    """
    build = exc.build
    left = build.seconds_left
    return render_template(
        "turns/building.html", build=build,
        percent=int(build.fraction * 100),
        left=_duration_human(left) if left is not None else None,
        elapsed=_duration_human(build.elapsed),
        refresh_seconds=HOLDING_REFRESH_SECONDS), 503, {
            "Refresh": str(HOLDING_REFRESH_SECONDS),
            "Retry-After": str(max(HOLDING_REFRESH_SECONDS, round(left or 0))),
            "Cache-Control": "no-store"}


@bp.app_template_filter("us_dur")
def us_dur(us):
    """Microseconds → a duration in seconds, two decimals; em dash when unknown.

    Always seconds — never ms or µs — so every turn and span time reads on one
    scale and the columns line up. Anything under 5 ms rounds to 0.00 s, which
    is fine when the point is where a turn's time went.
    """
    if us is None:
        return "—"
    return f"{us / 1_000_000:.2f} s"


@bp.app_template_filter("us_secs")
def us_secs(us):
    """Microseconds → whole seconds (`N s`); em dash when unknown.

    For the in-flight strip's "since update", which advances a second at a
    time client-side: two decimals there are noise that never settles. The
    per-turn and span times keep us_dur's two decimals, where the fraction is
    the point.
    """
    if us is None:
        return "—"
    return f"{round(us / 1_000_000)} s"


@bp.app_template_filter("us_mmss")
def us_mmss(us):
    """Microseconds → m:ss (minutes and whole seconds); em dash when unknown.

    The all-turns table uses this instead of us_dur: turns easily run for
    minutes, and a raw second count ("372 s") is hard to read at a glance where
    6:12 is not. Per-turn pages and everywhere else keep the two-decimal us_dur.
    Rounded to the nearest second; durations here are never negative.
    """
    if us is None:
        return "—"
    total = int(us / 1_000_000 + 0.5)
    minutes, seconds = divmod(total, 60)
    return f"{minutes}:{seconds:02d}"


@bp.app_template_filter("tilde")
def tilde(path):
    """Collapse this host's home-dir prefix to ~ for display. Workdirs from
    another host pass through untouched; the full path stays in the title
    attribute either way."""
    home = os.path.expanduser("~")
    if path and home != "~":
        if path == home or path.startswith(home + os.sep):
            return "~" + path[len(home):]
    return path


@bp.app_template_global("spec_link")
def spec_link(endpoint, params):
    """A URL for a spec's `Link`, or None when nothing serves that endpoint.

    Tying spec lifetime to the contributing tab (ADR 10) is what normally
    stops a link outliving its target. This is the second line: a spec named
    in settings can point at a tab that is not loaded, and a typo in an
    endpoint is an ordinary mistake. `url_for` raises BuildError for both,
    which on a turn page would be a 500 for every span of that scope — where
    the right answer is to drop one row and render everything else.
    """
    try:
        return url_for(endpoint, **(params or {}))
    except BuildError:
        return None


@bp.app_template_filter("bytes_human")
def bytes_human(n):
    """A byte count in the largest unit that keeps it short: 3.2 GB, 48 MB,
    900 KB, 512 B. Decimal (1000-based) units, and one decimal place only
    where it adds information — below 10 in the chosen unit."""
    if n is None:
        return "—"
    size = float(n)
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    for unit in units:
        if size < 1000 or unit == units[-1]:
            if unit == "B":
                return f"{int(size)} {unit}"
            return f"{size:.1f} {unit}" if size < 10 else f"{size:.0f} {unit}"
        size /= 1000
    return f"{size:.0f} {units[-1]}"


def _source_problem():
    """The loud no-source state; None when the file is readable.

    A path is always resolved (the setting, else the default), so an absent
    log is always a path that does not exist, and this says which.
    """
    atof_path = current_app.config["ATOF_PATH"]
    if not os.path.exists(atof_path):
        return render_template("turns/index.html", state="missing",
                               atof_path=atof_path)
    return None


def _assembly():
    """The turn model, rebuilt only when the index has actually moved.

    A live page polls every 2–3 s and assembly is the expensive step left
    once payloads are out of the picture, so the result is kept until the
    index reports a different extent or a rebuild. Both pages call this, so
    the strip and the waterfall always describe the same moment.

    Raises `IndexBuilding` while the index cannot be read, which
    `_holding_page` answers.
    """
    builder = get_builder()
    index, state = builder.index, builder.refresh()
    key = (state.generation, state.indexed_bytes, state.indexed_lines)
    cached = current_app.extensions.get("atof_assembly")
    if cached is not None and cached[0] == key:
        return cached[1], cached[2]
    assembly = assemble(index.events(), index.stream_activity(),
                        index.stream_usage())
    errors = index.parse_errors()
    current_app.extensions["atof_assembly"] = (key, assembly, errors)
    return assembly, errors


def _inflight_entries(assembly, now_us):
    """Still-running turns, newest first, dressed for the status strip.

    Three kinds of open turn are not running and are dropped: one superseded
    by a later turn in its session (Turn.is_live), a subagent the parent has
    already reported stopped, and one silent past STALE_AFTER_US — a turn
    left open by a lost end mark.

    `now_us` is the caller's single render-time clock, shared with the page's
    `data-server-now-us` anchor so the silence the strip shows and the client
    clock that advances it start from the same instant.
    """
    stopped = assembly.finished_subagent_sessions
    turns = sorted(
        (t for s in assembly.sessions for t in s.turns
         if t.is_live and t.session_id not in stopped
         and now_us - t.last_activity_us <= STALE_AFTER_US),
        key=lambda t: t.start_us,
        reverse=True,
    )
    # silence_us — time since the turn last emitted anything, not since it
    # started. A working turn resets it to ~0 on each span; a stalled one lets
    # it climb, so it reads as progress where elapsed-since-start does not.
    return [{
        "turn": t,
        "silence_us": now_us - t.last_activity_us,
    } for t in turns]


def _latest_turn(assembly, inflight):
    """The newest turn follow mode may land on, or None for an empty log.

    That is every turn except an open one the strip has dropped as not
    running (see _inflight_entries): a finished turn qualifies, so a tab that
    was closed or asleep while a turn ran start to end still finds it.
    """
    running = {id(e["turn"]) for e in inflight}
    stopped = assembly.finished_subagent_sessions
    return max(
        (t for s in assembly.sessions for t in s.turns
         if not t.is_live or t.session_id in stopped or id(t) in running),
        key=lambda t: t.start_us, default=None)


def _neighbours(assembly, turn):
    """The turns either side of this one in the turn list's own ordering.

    The list is every session's turns interleaved by start time, so
    neighbours cross session boundaries just as the list does. Returns
    (older, newer); either may be None at the ends.
    """
    ordered = sorted(
        (t for s in assembly.sessions for t in s.turns),
        key=lambda t: t.start_us,
    )
    i = next((n for n, t in enumerate(ordered) if t is turn), None)
    if i is None:
        return None, None
    return (ordered[i - 1] if i > 0 else None,
            ordered[i + 1] if i + 1 < len(ordered) else None)


def _log_token() -> str:
    """The change token: the log's byte size, as the probe and pages give it."""
    return str(file_size(current_app.config["ATOF_PATH"]))


@bp.route("/live")
def live_token():
    """A cheap "has anything changed?" token for the live-poll loop.

    To decide whether to reload, the client fetches this instead of the whole
    page. We just read the log file's size — one stat() call, no parsing. The
    size grows whenever the exporter appends a line, so this catches every
    real change; it may also change for a line in a different turn than the
    one being viewed, but an occasional needless reload is far cheaper than
    reloading on every tick, and no real change is ever missed. A shorter file
    (rotation or overwrite) is a different token too, so that reloads as well.
    """
    # No token while the index is being built: a page that took one would
    # count the change as seen, though it could not be shown it.
    builder = current_app.extensions.get("atof_builder")
    if builder is not None and builder.building:
        raise IndexBuilding(builder.building)
    size = _log_token()
    # no-store: the whole point is to detect a change the instant it lands, so
    # a browser or proxy serving even a few-seconds-stale size would defeat it —
    # the swap would wait out the cache rather than the log.
    return current_app.response_class(
        size, mimetype="text/plain",
        headers={"Cache-Control": "no-store"})


@bp.route("/")
def index():
    problem = _source_problem()
    if problem is not None:
        return problem
    # Read before assembling, so the token can only trail what the page
    # shows: a line appended meanwhile makes one needless swap, never a miss.
    token = _log_token()
    assembly, parse_errors = _assembly()
    turns = sorted(
        (turn for session in assembly.sessions for turn in session.turns),
        key=lambda t: t.start_us,
        reverse=True,
    )
    pager = _page_of(turns, request.args.get("page"))
    last_us = max((s.last_us for s in assembly.sessions
                   if s.last_us is not None), default=None)
    atof_path = current_app.config["ATOF_PATH"]
    # What the refresh in _assembly came to: it carries the count of log
    # lines the index has read — one entry per JSONL line.
    index_state = get_builder().index.state
    now_us = int(time.time() * 1_000_000)
    inflight = _inflight_entries(assembly, now_us)
    return render_template(
        "turns/index.html",
        state="ok",
        atof_path=atof_path,
        atof_size=os.path.getsize(atof_path),
        atof_entries=index_state.indexed_lines,
        turns=pager["turns"],
        pager=pager,
        last_us=last_us,
        now_us=now_us,
        live_token=token,
        inflight=inflight,
        latest=_latest_turn(assembly, inflight),
        anomalies=assembly.anomalies,
        parse_errors=parse_errors,
    )


def _page_of(turns, requested):
    """One page of the newest-first turn list, with what the pager needs.

    A page number that is missing, malformed or out of range is clamped to
    the nearest real page rather than refused: the list grows at the newest
    end while a reader sits on a page, so an address that was valid a
    moment ago can run past the oldest page by the next poll.
    """
    pages = max(1, -(-len(turns) // TURNS_PER_PAGE))
    try:
        page = int(requested)
    except (TypeError, ValueError):
        page = 1
    page = min(max(page, 1), pages)
    first = (page - 1) * TURNS_PER_PAGE
    shown = turns[first:first + TURNS_PER_PAGE]
    return {"turns": shown, "page": page, "pages": pages,
            "total": len(turns), "first": first + 1,
            "last": first + len(shown)}


def _accessors():
    """The accessors other plugins have published, for specs that name one.

    Passed whole rather than looked up here: which accessor a scope wants is
    the spec's business, not this tab's (ADR 9), so no plugin is reachable
    only because this tab knows about it. `app.extensions` also holds this
    tab's own entries; a spec can only reach what it names, and names are the
    published contract.
    """
    return current_app.extensions


def _find_turn(assembly, session_id, start_us):
    """The turn a URL names, or None. The pair is what identifies one.

    Assembly can revise a turn's key out from under a URL two ways, and both
    are follow mode navigating to a turn the strip showed mid-race:

    - Its `session_id` changes. A turn whose spans have not yet named a session
      is filed under `(unknown session)`; once a later span names it, the turn
      moves to its real session — its `start_us` unchanged. A link built while
      it was unknown then names a session it has left (often gone entirely).
    - Its `start_us` changes. A `hermes.turn` scope and its prompt boundary
      mark are seen a few ms apart (the two exporters race); the scope merges
      into the mark-built turn and the start is pulled back to the earliest of
      the two (assembler `min`), within the one session.

    So match exactly in the named session, else by start across every session
    (the session-changed case), else by interval within the named session (the
    start-revised case). The route redirects any inexact hit to the turn's
    canonical `session_id`/`start_us`.
    """
    session = next((s for s in assembly.sessions
                    if s.session_id == session_id), None)
    if session is not None:
        exact = next((t for t in session.turns if t.start_us == start_us), None)
        if exact is not None:
            return exact
    cross = next((t for s in assembly.sessions for t in s.turns
                  if t.start_us == start_us), None)
    if cross is not None:
        return cross
    return containing_turn(session, start_us) if session is not None else None


@bp.route("/session/<session_id>")
def session(session_id):
    """A hermes session, by its id, as one of its turns: the turn holding
    `at` (µs) when that is given — the last to start before it, when it falls
    between turns — else the session's first. What links here knows a
    session id and a moment, not a turn's key: a session_search result names
    the session and the message it matched. 404 for a session this log does
    not hold, or holds no turns of."""
    problem = _source_problem()
    if problem is not None:
        return problem
    assembly, _ = _assembly()
    found = next((s for s in assembly.sessions
                  if s.session_id == session_id), None)
    if found is None or not found.turns:
        abort(404)
    target = found.turns[0]
    at_us = request.args.get("at", type=int)
    if at_us is not None:
        target = (containing_turn(found, at_us)
                  or next((t for t in reversed(found.turns)
                           if t.start_us <= at_us), target))
    return redirect(url_for("turns.turn", session_id=target.session_id,
                            start_us=target.start_us))


@bp.route("/turn/<session_id>/<int:start_us>")
def turn(session_id, start_us):
    problem = _source_problem()
    if problem is not None:
        return problem
    # Read before assembling, so the token can only trail what the page
    # shows: a line appended meanwhile makes one needless swap, never a miss.
    token = _log_token()
    assembly, _ = _assembly()
    found = _find_turn(assembly, session_id, start_us)
    if found is None:
        abort(404)
    # Matched by a fallback, not exactly: the URL names a session or a start
    # this turn no longer carries (see _find_turn). Send the reader to its
    # canonical key so the address bar settles and the page's own polling stops
    # chasing the old one.
    if found.session_id != session_id or found.start_us != start_us:
        return redirect(url_for("turns.turn", session_id=found.session_id,
                                start_us=found.start_us))
    # The payloads live in the log; read back the ones this turn needs and
    # no others (ADR 11). Hydrating into the cached assembly means a reload
    # of the same turn costs nothing, and the next append drops the lot.
    hydrate_turn(found, current_app.config["ATOF_PATH"],
                 current_app.config.get("USAGE_SHAPES"))
    # After hydration and only for this turn: it reads one memory span's
    # store listing to make sense of another's, which needs the end payloads
    # the line above just fetched.
    resolve_memory_entries(found)
    # Also turn-level and post-hydration: pair each tool span with the prompt
    # section its result was fed into, so a tool's row can link to its result
    # in context. Needs the hydrated request payloads of this turn's llm spans.
    resolve_tool_result_links(found)
    # Scale for the bars: a turn still in flight is drawn against the last
    # thing we saw in it.
    span_edges = [s.end_us or s.start_us for s in found.spans]
    scale_end = found.end_us or max(span_edges, default=found.start_us)
    scale_us = max(scale_end - found.start_us, 1)
    older, newer = _neighbours(assembly, found)
    table = _spec_table()
    accessors = _accessors()
    now_us = int(time.time() * 1_000_000)
    inflight = _inflight_entries(assembly, now_us)
    return render_template(
        "turns/turn.html",
        turn=found,
        current=found,
        scale_us=scale_us,
        now_us=now_us,
        live_token=token,
        inflight=inflight,
        latest=_latest_turn(assembly, inflight),
        older=older,
        newer=newer,
        scope_rows=lambda span: rows_for(span, table, accessors),
        scope_render=lambda span: render_macro(span, table),
        # For the hand-written macros, which have no Field to carry a
        # `full=` and so ask for the link by the key their scope declared.
        scope_full=lambda span, key: full_link(span, table, key, accessors),
    )


def _spec_table():
    """The resolved spec table, or this tree's own when nothing resolved it.

    Both the turn page and the full page need it, and a bare test app with
    no `init_app` behind it still renders.
    """
    return current_app.config.get("SCOPE_SPECS") or SpecTable(
        dict(SCOPES), dict(SCOPES_BY_CATEGORY))


def _find_span(assembly, span_uuid):
    """(turn, span) for a uuid, or (None, None).

    Turns first, then the spans that landed in none — an llm call parented
    to the session rather than to a turn is exactly the kind whose prompt is
    otherwise nowhere on the site, so addressing it by uuid is what makes it
    readable at all.
    """
    for session in assembly.sessions:
        for turn in session.turns:
            for span in turn.spans:
                if span.uuid == span_uuid:
                    return turn, span
    for session in assembly.sessions:
        for span in session.unassigned_spans:
            if span.uuid == span_uuid:
                return None, span
    return None, None


@bp.route("/span/<span_uuid>/<key>")
def span_full(span_uuid, key):
    """One whole value of one span, on a page of its own (ADR 12).

    Addressed by span uuid rather than through its turn: the uuid is already
    on the row and in the copy button beside it, it does not change when the
    assembly does, and it reaches a span no turn claimed.

    `raw` shows the same value as characters. Markdown is a reading of the
    text, and a reader who suspects the reading needs somewhere to check —
    which is also the only view a value's whitespace survives.
    """
    problem = _source_problem()
    if problem is not None:
        return problem
    assembly, _ = _assembly()
    turn, span = _find_span(assembly, span_uuid)
    if span is None:
        abort(404)
    table = _spec_table()
    full = full_for(span, table, key)
    if full is None:
        abort(404)
    # One span's payloads, not its turn's: this page shows one value.
    hydrate_span(span, current_app.config["ATOF_PATH"],
                 current_app.config.get("USAGE_SHAPES"))
    accessors = _accessors()
    # The readers as well as the accessors: a whole value can be a reading of
    # a payload just as a row can, and the two pages must resolve a source
    # the same way or a `Full` would open on nothing (ADR 17).
    readers = table.readers
    # A request's tool results are read here, by the merged table, so a
    # contributed result reader reaches the page (ADR 26).
    value = apply_result_readings(resolve_full(span, full, accessors, readers),
                                  table.result_readers)
    rendered = fulltext.render(value, full.render)
    return render_template(
        "turns/full.html",
        span=span,
        turn=turn,
        full=full,
        title=resolve_source(full.title, span, accessors, readers) or full.key,
        note=resolve_source(full.note, span, accessors, readers),
        rendered=rendered,
        raw=request.args.get("raw") is not None,
    )


@bp.route("/skill")
def skill():
    """A skill on disk, on a page of its own (ADR 22).

    Reached from a `skill_view`/`skill_manage` row. The `name` and `path` a
    scope carries come from the log and are not trusted: `path` is admitted
    only when it resolves inside a configured root, and everything served —
    the manifest, a sidebar file, a chosen `sel` — is held to the same
    containment. A skill outside every root, or no roots at all, is refused
    rather than read.
    """
    roots = current_app.config.get("SKILL_ROOTS") or []
    name = request.args.get("name") or None
    path = request.args.get("path") or None
    sel = request.args.get("sel") or None
    span_uuid = request.args.get("span") or None
    raw = request.args.get("raw") is not None

    # The assembly, when there is a log to read one from, serves both the
    # "back to the turn" link and the effective-description lookup below.
    assembly = _assembly()[0] if _source_problem() is None else None
    turn = None
    if span_uuid and assembly is not None:
        turn, _ = _find_span(assembly, span_uuid)

    # No roots configured (or pyyaml/config.yaml unreadable and no standard
    # root on disk): the feature is simply unavailable, said on its own page
    # rather than as a 404 that reads like a missing skill.
    if not roots:
        return render_template("turns/skill.html", available=False,
                               skill_name=name, turn=turn), 404

    skill_dir = skills.resolve_skill_dir(roots, name, path)
    if skill_dir is None:
        abort(404)

    # Which file to show: an explicit sidebar pick (validated), else the
    # scope's own file when it is one inside this skill, else the manifest.
    target, rel, text, problem = None, None, None, None
    rendered, frontmatter = None, None
    if sel is not None:
        target = skills.safe_target(skill_dir, sel)
        if target is None:
            abort(404)
    elif path and skills.containing_root(path, [skill_dir]) \
            and os.path.isfile(os.path.realpath(path)):
        target = os.path.realpath(path)
    else:
        manifest = os.path.join(skill_dir, skills.MANIFEST)
        target = manifest if os.path.isfile(manifest) else None

    if target is not None:
        rel = os.path.relpath(target, skill_dir)
        text, problem = skills.read_text(target)
        if text is not None and skills.is_markdown(target) and not raw:
            # Held out of the markdown and shown verbatim: a `key:` line closed
            # by `---` is a setext heading to CommonMark, and frontmatter is
            # data, not a heading (ADR 22).
            frontmatter, body = skills.split_frontmatter(text)
            rendered = fulltext.render(body, "markdown")
        elif text is not None:
            rendered = fulltext.render(text, "text")

    return render_template(
        "turns/skill.html",
        available=True,
        skill_name=name or os.path.basename(skill_dir),
        skill_dir=skill_dir,
        provenance=skill_provenance.classify(skill_dir, roots),
        effective_description=skill_index.effective_description_for_skill(
            skill_dir, skills._identity(skill_dir) or os.path.basename(skill_dir),
            assembly, current_app.config.get("ATOF_PATH"),
            current_app.config.get("USAGE_SHAPES")),
        files=skills.list_skill_files(skill_dir),
        current=rel,
        rendered=rendered,
        frontmatter=frontmatter,
        read_problem=problem,
        turn=turn,
        nav_params={"name": name, "path": path, "span": span_uuid},
        raw=raw,
    )
