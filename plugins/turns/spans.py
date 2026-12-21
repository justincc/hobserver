"""What a span is, and how hermes' own spans are read.

The middle of the reader (docs/design/adr/0002): `assembler` builds spans out
of paired ATOF events and hangs them off turns; this says what one *holds* and
what its payloads *mean*. Everything a row or a page shows about a single span
comes from here.

Split from `assembler.py`, which had grown to do both and was named for only
one of them. The rule that decides which file a thing belongs in:

- **Reading** — a fact about one span, worked out from its own payloads.
  Here.
- **Assembly** — anything that needs more than one event to answer: pairing a
  start with an end, placing a span in a turn, bounding a turn, summing a
  session. `assembler.py`.

The dependency runs one way, `assembler` → `spans`, and must keep doing so:
a span does not know what turn it is in, and a test pins that.

**These readings are hermes' tools, and only hermes'.** Another system's spans
are read by whoever owns that system — `plugins/memory/mem0/spans.py` is the worked
example — and reach a spec as contributed readers (docs/design/adr/0017). A
`Span` property is this tab reading its own tool, not the place for
everyone's.

**Payloads are opaque per the ATOF spec**, so every read here type-guards and
none of them raises on a shape it did not expect. See
docs/design/atof-reader.md for the mapping and the traps, and
docs/design/span-rendering.md for what each of these ends up showing.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, List, Optional

from plugins.turns.atof_reader import (AtofEvent, LineRef,
                                         generic_payload_fields)

# The ATOF `category` of a span, which is what identifies a model call
# wherever its name is the provider's rather than the tool's.
AGENT_CATEGORY = "agent"
LLM_CATEGORY = "llm"
TOOL_CATEGORY = "tool"

# hermes wraps a prompt before it goes on the wire. The plugin's turn mark
# carried `user_message` already unwrapped; reading the wire message back is
# the only route left, so the two known wrappers come off again here.
# Anything unrecognized is left whole rather than cut at a guess.
WORKSPACE_PREFIX = re.compile(r"\A\[[A-Za-z_]+::v\d+:[^\]]*\]\n+")
MEMORY_CONTEXT = re.compile(r"\n*<memory-context>.*?</memory-context>\n*",
                            re.DOTALL)


# How much of an assistant message shows on the span. It is a start, not the
# message: these routinely run to thousands of characters, so the row shows
# the opening and then says how many there were.
LLM_TEXT_PREVIEW_CHARS = 400



# The token counts, as the tree they actually form. The three relations behind the indent do not
# hold equally firmly, and it is worth knowing which is which:
#
#   cache read + in + cache write == prompt   structural, and true by
#       construction rather than by luck: whichever of `prompt` and `in` a
#       producer did not report, `atof_reader` derives from the other and
#       the cache counts, so the relation is the definition of the missing
#       figure. Which one is reported varies by provider convention.
#   reasoning <= out                          observed, not enforced.
#
# So the children of `prompt` are its parts by construction, and `reasoning`
# is a slice of `out` — counted within it, not added to it. A flat list
# would have said these were six peers.
#
# depth is the indent; subset marks a row that is part of its parent rather
# than a share of it, which is the difference between a figure that can be
# added up and one that must not be. Note that "the leaves are reported and
# the parents derived" is *not* reliably true: on Anthropic's convention the
# leaf `in` is the reported figure and the parent `prompt` is the sum.
#
# There is deliberately no `total` row. It is `prompt + out`, both of which
# are here — and it is the one figure the tree could not vouch for, since
# hermes' codex path takes the provider's reported total over the computed
# sum, so nothing on screen depends on that agreement. The buckets sit at
# depth 1, and the template's `tokens` label heads the tree, carrying no
# number of its own.
TOKEN_TREE = (
    ("prompt_tokens", "prompt", 1, False,
     "What the model was sent, however it was served — the rows below it "
     "sum to this. The share is how much of it came from the cache, rounded "
     "to whole percent; it never reads 100% unless every last token did."),
    # cache read leads: how much of a prompt the provider already had is the
    # question these rows are usually being read to answer, and `in` reads as
    # the remainder — what was new — once it follows.
    ("cache_read_tokens", "cache read", 2, False,
     "Prompt tokens the provider served from its cache instead of "
     "processing again. This can be most of a prompt, and is often why one "
     "call is quicker than another."),
    ("input_tokens", "in", 2, False,
     "Prompt tokens sent fresh, for the provider to process on this call."),
    ("cache_write_tokens", "cache write", 2, False,
     "Prompt tokens this call processed and the provider stored for later "
     "calls to read. Only providers with an explicit cache report this; it "
     "stays absent otherwise."),
    ("output_tokens", "out", 1, False,
     "Everything the model generated: its reasoning, its reply, and the "
     "arguments of any tool calls."),
    ("reasoning_tokens", "reasoning", 2, True,
     "Hidden reasoning, counted within out rather than added to it. What is "
     "left of out is not simply the reply — it is the reply plus the "
     "arguments of any tool calls, which are shown on the spans below "
     "rather than here."),
    ("request_count", "requests", 0, False,
     "How many provider API calls these figures cover — 1 unless the usage "
     "of several was summed."),
)

# Counts that keep their row at zero, where every other count loses it.
#
# `cache read` and `in` are the split the cache share is read off — cached
# against fresh — and a reader opening the detail view is there to see that
# split, not to infer it from a missing row. `cache read 0` beside
# `in 18,824` states the cold call; a bare `prompt` leaves the reader
# checking whether the row is missing or the figure is.
#
# `cache write` is not in the set: on the codex route hermes hard-codes it to
# zero rather than measuring it (`codex_runtime.py`), so its zero would be a
# claim this app cannot make. `requests` is here because it is always 1.
ALWAYS_SHOWN = ("cache_read_tokens", "input_tokens", "request_count")




def _preview(text: str) -> dict:
    """A long string as much of it as a row can hold: {text, truncated}.

    One cut for every excerpt on a span row, so two of them side by side end
    at the same place. The whole string never reaches the page — not even in
    a title attribute, where a 26 KB prompt would ride every poll of a live
    turn — it is a click away instead (ADR 12).

    `truncated` drives an ellipsis and nothing else. There was a `chars`
    beside it, for a row reading `start of 2,579 chars`; the row went when
    the text became clickable, and the count went with it rather than
    staying as a value nothing reads.
    """
    return {"text": text[:LLM_TEXT_PREVIEW_CHARS],
            "truncated": len(text) > LLM_TEXT_PREVIEW_CHARS}


def _as_dict(data: Any) -> Optional[dict]:
    """Payload as a dict when it is one — directly or as a JSON string.
    Data is opaque per the ATOF spec, so never assume shape."""
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return None
    return data if isinstance(data, dict) else None


# How many of a search_files call's hits the turn page lists under the span;
# the whole result is one click away in the prompt it was fed into.
SEARCH_FILES_SHOWN = 10

# One `matches_text` hit row: indented, then `<line>: <content>`.
_SEARCH_HIT_RE = re.compile(r"^\s+(\d+):\s?(.*)$")


def read_search_files(end: Any, start: Any = None) -> Optional[dict]:
    """A search_files result read into what the turn page and the prompt page
    draw, or None when `end` is not that tool's shape.

    Checked against `SearchResult.to_dict` in
    $HERMES_SOURCE/tools/file_operations_common.py and `search_tool` in
    tools/file_tools.py: `total_count` always, then whichever of `matches_text`
    (path-grouped, 5+ hits), `matches`, `files` or `counts` the target and
    output mode produced, `truncated` with a `limit_reason` when the search
    stopped short, and `_omitted` / `_hint` / `_warning` notes. Older hermes
    appended its hint after the JSON object instead, so a string is read up to
    the end of its first object. `start`, when given, says whether file names
    or file contents were searched; the prompt page has only the result.

    `groups` is one entry per file, in the result's order: `{path, count,
    lines: [{line, content}]}`, with `count` only for `output_mode: count` and
    `lines` only for matched lines. Every other value is kept under its own
    key, in payload order, for the prompt page to label as hermes did: the
    sentences hermes addresses to the model (`_SEARCH_NOTE_KEYS`) as `notes`,
    the rest as `fields`.
    """
    data = end if isinstance(end, dict) else _parse_json_payload(end)
    if not isinstance(data, dict):
        return None
    total = data.get("total_count")
    if isinstance(total, bool) or not isinstance(total, int):
        return None
    start = _as_dict(start) or {}
    lower_bound = data.get("total_count_is_lower_bound") is True

    groups: List[dict] = []
    by_path: dict = {}

    def group(path: str) -> dict:
        if path not in by_path:
            by_path[path] = {"path": path, "count": None, "lines": []}
            groups.append(by_path[path])
        return by_path[path]

    text, matches = data.get("matches_text"), data.get("matches")
    files, counts = data.get("files"), data.get("counts")
    if isinstance(text, str):
        current = None
        for raw in text.splitlines():
            if raw and not raw[0].isspace():
                current = group(raw)
                continue
            hit = _SEARCH_HIT_RE.match(raw)
            if current is not None and hit:
                current["lines"].append({"line": int(hit.group(1)),
                                         "content": hit.group(2)})
    elif isinstance(matches, list):
        for m in matches:
            if isinstance(m, dict) and isinstance(m.get("path"), str):
                line = m.get("line")
                group(m["path"])["lines"].append({
                    "line": line if isinstance(line, int) else None,
                    "content": _str_or_none(m.get("content")) or ""})
    elif isinstance(files, list):
        for path in files:
            if isinstance(path, str) and path:
                group(path)
    elif isinstance(counts, dict):
        for path, n in counts.items():
            if isinstance(path, str):
                group(path)["count"] = n if isinstance(n, int) else None

    if start.get("target") == "files":
        what = "Files whose names matched the pattern"
    elif start.get("output_mode") == "files_only" or isinstance(files, list):
        what = "Files with a line matching the pattern"
    elif isinstance(counts, dict):
        what = "Matching lines, counted per file"
    elif start.get("target") == "content" or text or matches:
        what = "Matching lines"
    else:
        what = "Results"
    if lower_bound:
        what += (" — at least this many: the search stopped short, so the "
                 "real total is higher")

    def note(key):
        value = data.get(key)
        return value if isinstance(value, str) and value else None

    reason = note("limit_reason")
    return {
        "total": f"{total}+" if lower_bound else str(total),
        "total_tooltip": what + ".",
        "groups": groups,
        "hits": sum(len(g["lines"]) or 1 for g in groups),
        "matched_files": (len(groups) if isinstance(text, str)
                          or isinstance(matches, list)
                          or isinstance(counts, dict) else None),
        "truncated": data.get("truncated") is True,
        "limit_reason": reason,
        "omitted": note("_omitted"),
        "fields": [{"key": k, "value": _field_text(v)}
                   for k, v in data.items()
                   if k not in _SEARCH_LIST_KEYS + _SEARCH_NOTE_KEYS
                   and k != "matches_format"],
        "notes": [{"key": k, "value": _field_text(data[k])}
                  for k in data if k in _SEARCH_NOTE_KEYS],
    }


# The keys of a search_files result that hold its hits, one per output shape.
_SEARCH_LIST_KEYS = ("matches_text", "matches", "files", "counts")

# The keys of a search_files result whose value is a sentence to the model
# rather than a figure or a flag.
_SEARCH_NOTE_KEYS = ("_hint", "_warning", "_omitted", "warning")


def _field_text(value: Any) -> str:
    """A scalar payload value as the JSON it was (`true`, not `True`)."""
    return value if isinstance(value, str) else json.dumps(value)


# V4A patch operation headers, per hermes tools/patch_parser.py
_PATCH_FILE_HEADERS = ("*** Update File:", "*** Add File:",
                       "*** Delete File:", "*** Move File:")


def _process_number(data, key):
    """An int under `key` in a process_manage payload, or None; a bool is
    not a number here."""
    value = data.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


@dataclass
class Span:
    uuid: str
    name: str
    category: Optional[str]
    session_id: str
    parent_uuid: Optional[str]
    start_us: int
    end_us: Optional[int]           # None while open (in flight, or end lost)
    metadata: dict
    category_profile: dict          # of the start event
    start_data: Any
    end_data: Any
    model_name: Optional[str]
    tool_call_id: Optional[str]
    api_request_id: Optional[str]
    turn_id: Optional[str]
    line_no: int                    # of the start event

    # --- ADR 11 -----------------------------------------------------------
    # Where each of this span's two lines is in the log, so `hydrate_turn`
    # can read the payloads back for the one turn being viewed; what the
    # index kept when it left them there; and whether they are still out
    # there. A span assembled straight from parsed lines leaves all of these
    # at their defaults and behaves exactly as before.
    start_ref: Optional[LineRef] = None
    end_ref: Optional[LineRef] = None
    projection: dict = field(default_factory=dict)
    payload_elided: bool = False
    payload_problem: Optional[str] = None
    # Last `llm.chunk` seen under this span. Chunks are 94% of the log's
    # lines and reach no template, so the index folds them into these two
    # values rather than carrying them as events (ADR 11): when the stream
    # was last alive, and the token counts the final chunk reported.
    stream_last_us: Optional[int] = None
    stream_usage: Optional[dict] = None
    # Which store entry each of this span's memory ops matched, by position
    # in `memory_ops`: {index: {"entry": str|None, "note": str}}. Filled by
    # `resolve_memory_entries` for the turn being viewed and empty for every
    # other span, because it is read off *other* spans of the same turn.
    memory_entries: dict = field(default_factory=dict)
    # Where this tool call's result was fed back to the model: the uuid and
    # `m{n}` anchor of the prompt section the result landed in, on a *later*
    # llm span of the same turn. Filled by `resolve_tool_result_links` for the
    # turn being viewed (None everywhere else, and while the result is still in
    # flight), so a tool span's row can link straight to its result in context.
    result_prompt_uuid: Optional[str] = None
    result_prompt_anchor: Optional[str] = None

    @property
    def last_activity_us(self) -> int:
        """The last moment anything was seen of this span."""
        return max(x for x in (self.start_us, self.end_us, self.stream_last_us)
                   if x is not None)

    @property
    def duration_us(self) -> Optional[int]:
        if self.end_us is None:
            return None
        return self.end_us - self.start_us

    @property
    def is_open(self) -> bool:
        return self.end_us is None

    # symmetry with AtofEvent.is_mark so templates branch on one flag
    @property
    def is_mark(self) -> bool:
        return False

    # data payloads are opaque per the ATOF spec and vary in practice —
    # e.g. the nemo_relay plugin emits hermes tool results as raw JSON
    # strings — so every field access must type-guard, never assume dict.
    @property
    def usage(self) -> Optional[dict]:
        """The call's token counts, from wherever this provider reported them.

        The end payload first, then the stream. A provider that reports
        usage only on the final chunk — the openrouter route does, and
        leaves `usage` null on the end event — has its counts read from
        there.
        """
        if isinstance(self.end_data, dict):
            reported = self.end_data.get("usage")
            if isinstance(reported, dict) and reported:
                return reported
        return self.stream_usage or None

    @property
    def finish_reason(self) -> Optional[str]:
        if isinstance(self.end_data, dict):
            value = self.end_data.get("finish_reason")
            if isinstance(value, str):
                return value
        return None

    # Every tool that fails says so the same two ways, whatever the scope:
    # metadata.status is "error" on the end event, and the end payload
    # carries an "error" string. That is how the tools in $HERMES_SOURCE/tools/ report
    # errors, and it has held for every failing call seen here — terminal,
    # patch, read_file, search_files, write_file, execute_code, web_search,
    # skill_view, skill_manage, memory — so this is one generic pair rather
    # than per-scope readers.
    @property
    def failed(self) -> bool:
        return (self.metadata.get("status") == "error"
                or self.transport_error is not None)

    # A call that failed before it returned a payload of its own. hermes'
    # observability wrapper stamps OpenTelemetry's ERROR status and the
    # exception onto the span's end event, and there is no end payload to
    # carry a message the way a tool's does. This is how an llm call surfaces
    # a failure: a provider backend erroring (an `APIError: servers
    # overloaded`, say) leaves `end_data` null, so finish_reason, tokens and
    # text are all absent, and this is what says why the call is bare — the
    # usual sight being a run of retried calls with no spans between them.
    #
    # Distinct from `error` below: that is a call that *ran* and reported its
    # own failure string; this one never ran to completion. `otel.status_code`
    # is read only as the positive ERROR signal, never inverted to mean
    # success — it reads OK on failing hermes tool calls (see
    # atof_reader.normalize_relay_runtime), where the tool's own error string
    # is the signal instead. So a tool failure still comes through `error`,
    # and this adds the transport failure a payload string cannot express.
    @property
    def transport_error(self) -> Optional[str]:
        if self.metadata.get("otel.status_code") != "ERROR":
            return None
        for key in ("otel.status_description", "exception.type", "error.type"):
            value = self.metadata.get(key)
            if isinstance(value, str) and value:
                return value
        return "the call failed before it returned"

    @property
    def error(self) -> Optional[str]:
        """The call's failure message. A tool's own error string from its end
        payload, or — when the call failed before returning one — the
        transport error the observability wrapper stamped (`transport_error`).
        Shown whenever it is present, even if the status did not say error —
        ADR 2's loud-failure rule."""
        end = _as_dict(self.end_data)
        if end is not None:
            value = end.get("error")
            if isinstance(value, str) and value:
                return value
        return self.transport_error

    def _start_str(self, key: str) -> Optional[str]:
        data = _as_dict(self.start_data)
        if data is not None:
            value = data.get(key)
            if isinstance(value, str) and value:
                return value
        return None

    # --- llm scopes ---------------------------------------------------
    # An llm span's end payload holds what the model decided, what it said
    # and what it cost. Read here rather than left to the generic fallback,
    # which only ever reads a start payload — and an llm start carries an
    # empty headers dict and a usually-empty content.
    @property
    def is_llm(self) -> bool:
        return self.category == "llm"

    # What this call was *for*, when it was not the ordinary one. hermes
    # stamps `call_role` on every llm span, and its value space is wider
    # than it looks (checked against the emit sites in $HERMES_SOURCE/agent/, not just
    # the log): "primary", "delegated" for a subagent's call, "fallback"
    # when the configured model failed and a backup answered,
    # "iteration_summary", and "auxiliary:<task>" for work like context
    # compression. The auxiliary tasks are open-ended — hermes exposes
    # `register_auxiliary_task` to plugins — so the value is shown as it
    # arrives rather than matched against a list this app maintains.
    #
    # `primary` is withheld: it is 216 of the 218 calls in the log, and a
    # tag every row carries is one no row is read for. Its absence is what
    # says the call was ordinary.
    #
    # hermes also stamps `auxiliary_task` beside it, which is not read
    # here: the two are built from one value in the same dict literal
    # (`$HERMES_SOURCE/agent/auxiliary_client.py`), `call_role` being the f-string
    # "auxiliary:{task}". They cannot disagree, and only `call_role` is
    # present on the non-auxiliary roles.
    @property
    def call_role(self) -> Optional[str]:
        role = self.metadata.get("call_role")
        if not isinstance(role, str) or not role or role == "primary":
            return None
        return role

    # Which attempt this was, 0-based, within one request — so a non-zero
    # value means the call was retried or walked its fallback chain, which
    # is often the whole reason a span is slow. Zero is withheld for the
    # same reason a zero cache write is: it is every row, and says nothing.
    @property
    def retry_count(self) -> Optional[int]:
        count = self.metadata.get("retry_count")
        if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
            return None
        return count

    @property
    def request_prompt(self) -> Optional[str]:
        """The prompt this llm call was answering, from its own request.

        Only meaningful for the first call of a turn — later ones carry the
        same conversation with the assistant's own work appended. The
        assembler uses it for exactly that, and it is the only route left to
        a turn's prompt: the core runtime's turn scope has an empty payload
        where the plugin's turn mark carried `user_message` outright.

        This is a reconstruction, not a value hermes emitted: it is the last
        user-role message on the wire, with hermes' own wrappers taken back
        off. For an agent-initiated turn (a curator pass, say) that message
        is hermes' own instruction rather than a person's, which is correct
        — it is still the prompt the turn ran on.

        Assembly needs this to name a turn the marks never described, and it
        is buried in the largest payload in the log, so it is one of the two
        strings the index projects (ADR 11). Read from there when it is
        there; the reconstruction below is what put it there in the first
        place, and still runs when the payload is at hand.
        """
        projected = self.projection.get("request_prompt")
        if projected is not None:
            return projected or None
        return request_prompt_from_profile(self.category_profile)

    @property
    def _assistant_message(self) -> Optional[dict]:
        end = _as_dict(self.end_data)
        if end is None:
            return None
        return _as_dict(end.get("assistant_message"))

    @property
    def llm_tool_calls(self) -> List[str]:
        """The tools the model asked for, in the order it asked.

        Names only. The spans below ran these and carry their arguments,
        rendered by a branch written for each tool, so repeating the
        arguments here would restate the waterfall — which is why this row
        was left out to begin with. What it adds is that the calls were one
        decision: 441 assistant turns in the log fan out to two or more, and
        one to sixteen, which a column of separate rows does not say.

        A call whose name is missing still takes a slot. The count is the
        point, so dropping one silently would be the wrong kind of tidy.
        """
        message = self._assistant_message
        if message is None:
            return []
        calls = message.get("tool_calls")
        if not isinstance(calls, list):
            return []       # payloads are opaque; a dict or a string here is not a list
        names = []
        for call in calls:
            if not isinstance(call, dict):
                names.append("(unreadable)")
                continue
            name = call.get("name")
            names.append(name if isinstance(name, str) and name else "(unnamed)")
        return names

    @property
    def llm_text(self) -> Optional[dict]:
        """The assistant's own words, as {text, truncated}.

        Empty whenever the model was calling tools rather than talking, and
        long enough otherwise that what shows is the start of it, with the
        whole a click away (ADR 12).
        """
        message = self._assistant_message
        if message is None:
            return None
        text = message.get("content")
        if not isinstance(text, str) or not text:
            return None
        return _preview(text)

    @property
    def request_prompt_excerpt(self) -> Optional[dict]:
        """What this call was asked, as much of it as a row can hold.

        The same shape and the same cut as `llm_text`, because they are the
        same kind of thing on adjacent rows.
        """
        prompt = self.request_prompt
        return _preview(prompt) if prompt else None

    @property
    def reasoning_effort(self) -> Optional[str]:
        """How hard this call asked the model to think, e.g. "low".

        A *request* parameter, so it is read from the call's own start
        payload (`content.reasoning.effort`) rather than from what came
        back — unlike everything else on the llm span, which is in the end
        event. hermes sends it on the codex route as OpenAI's
        `reasoning.effort`, and the values seen are "low", "medium" and
        "high".

        Absent is left absent: a request that named no `reasoning` at all
        gets no value here, and the row does not render. hermes-ui's "None"
        and "Minimal" both reach a model like gpt-5.6 — which has no such
        effort — as an omitted (or "low") reasoning, so an inferred level
        would claim a distinction the payload does not carry. What is shown
        is what was sent.
        """
        content = _as_dict((_as_dict(self.start_data) or {}).get("content"))
        if content is None:
            return None
        reasoning = _as_dict(content.get("reasoning"))
        if reasoning is None:
            return None
        effort = reasoning.get("effort")
        return effort if isinstance(effort, str) and effort else None

    # The two values the excerpts above are excerpts *of*, whole and
    # untruncated, for the page that shows one on its own (ADR 12). Both are
    # in the payloads the index leaves in the log, so both read as nothing
    # until the span is hydrated — which the full page does for the one span
    # it is showing.
    @property
    def llm_response_text(self) -> Optional[str]:
        """Everything the model said, of which `llm_text` shows the start.

        The same string, from the same key: an excerpt that is not a prefix
        of what its link opens would be a quiet lie.
        """
        message = self._assistant_message
        if message is None:
            return None
        text = message.get("content")
        return text if isinstance(text, str) and text else None

    @property
    def llm_request_messages(self) -> Optional[list]:
        """The whole request this call was sent, one labelled section per
        message — see `request_sections_from_profile`.

        Not an excerpt of anything. `request_prompt` beside it is the *last
        user message* of this same request, which is the excerpt the turn
        page shows; this is the conversation it sat at the end of.
        """
        return request_sections_from_profile(self.category_profile)

    @property
    def token_rows(self) -> List[dict]:
        """The call's token counts as rows of the TOKEN_TREE.

        Rows marked `summary` — the top-level buckets, `prompt` and `out` —
        are what a collapsed waterfall row shows; the rest are detail-only,
        because a collapsed row inlines its details onto one clipped line and
        every figure past the cut reads as a real one. Two short figures fit
        where the whole tree would not, and a cache read can be most of a
        prompt, so these belong on the page rather than in the bar's tooltip
        where they were.

        Zero counts are dropped except for ALWAYS_SHOWN — and because the
        leaves partition their parent, dropping one still leaves what is
        shown adding up. On a cold call `prompt` and `in` therefore carry the
        same figure an indent apart; that repetition is the price of the
        detail view always showing the cached/fresh split, rather than
        leaving a reader to infer a zero from an absent row.
        """
        usage = self.usage
        if not usage:
            return []

        def count(key: str) -> Optional[int]:
            value = usage.get(key)
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                return None     # payloads are opaque; a string here is not a count
            return value

        rows = []
        for key, label, depth, subset, tooltip in TOKEN_TREE:
            value = count(key)
            if value is None:
                continue        # not reported — which is not the same as zero
            if key not in ALWAYS_SHOWN and not value:
                continue        # a zero cache write says nothing worth a row
            pct = self._cache_share_pct(key, value)
            rows.append({"label": label, "value": f"{value:,}",
                         # the text and the tint are two readings of one figure;
                         # `share_pct` is what the page colours by, `share` is
                         # what it prints. None on every row but the prompt's.
                         "share": None if pct is None else f"{pct}% cached",
                         "share_pct": pct,
                         "depth": depth, "subset": subset,
                         # the buckets sit at depth 1, under the `tokens`
                         # label, and are what a collapsed row keeps;
                         # requests is outside the tree at depth 0 and does
                         # not earn a place on that line.
                         "summary": depth == 1,
                         "tooltip": tooltip})
        return rows

    @property
    def usage_summary(self) -> Optional[str]:
        """The tree's top-level buckets on one line, for the bar's tooltip.

        Built from `token_rows`, so it names the counts the way the rows do
        and can never disagree with them. None when no bucket was reported:
        a missing figure is left out rather than shown as a placeholder,
        which would read as a count the provider withheld.
        """
        parts = [f"{row['label']} {row['value']}"
                 for row in self.token_rows if row["summary"]]
        return " / ".join(parts) + " tokens" if parts else None

    def _cache_share_pct(self, key: str, prompt: int) -> Optional[int]:
        """The prompt row's cache share as a whole percent — how much of it was
        served from cache — or None when this is not the prompt row or no cache
        read was reported.

        `token_rows` prints this as `89% cached` and the page tints it by size;
        both are readings of this one number, so it lives in one place. On the
        summary line this is the only place the cache shows at all, the parts
        being detail-only. Whole percent, rounded half up rather than to even,
        since a reader comparing rows expects .5 to go up.

        A cold prompt reads 0 rather than dropping the note: the provider
        reported the zero, and every llm row saying the same thing in the same
        shape is worth more than the character it saves. Absent is different
        from zero — a payload that never reported a cache read gets no share at
        all, since this app cannot tell nothing-cached from nothing-said.

        Capped at 99 unless the prompt was cached to the last token: 2.4% of
        the calls in the log round to 100 with hundreds of tokens still
        fresh, and a figure that says everything was cached when it was not
        is worse than one percentage point of imprecision.
        """
        usage = self.usage
        if key != "prompt_tokens" or not usage or prompt <= 0:
            return None
        cached = usage.get("cache_read_tokens")
        if not isinstance(cached, int) or isinstance(cached, bool) or cached < 0:
            return None     # not reported — which is not the same as none
        percent = (cached * 200 + prompt) // (2 * prompt)    # floor(x + 0.5)
        if percent >= 100 and cached < prompt:
            percent = 99
        return percent

    @property
    def generic_fields(self) -> List[dict]:
        """The start payload of a scope nothing here renders specially.

        hermes' tool set is not this app's to know, so a tool these branches
        have never heard of still shows what it was called with. The template
        falls back to this when no scope branch matched — see
        `generic_payload_fields`.
        """
        return generic_payload_fields(self.start_data)

    # terminal tool scopes carry the invocation in their start payload
    @property
    def command(self) -> Optional[str]:
        return self._start_str("command")

    @property
    def workdir(self) -> Optional[str]:
        return self._start_str("workdir")

    # --- manage_connections ---------------------------------------------
    # Hosted app accounts and plain MCP servers (`manage_connections` in
    # $HERMES_SOURCE/tools/connectors/tool.py). The start payload is the call:
    # `action`, its targets under `connectors`, and for a status the
    # `kind` / `state` / `query` filters. The end payload's keys vary by
    # action: status gives `connectors` and `mcp_servers`; an action on
    # targets gives `targets`, each with the `state` it reached; rename gives
    # `renamed`; display gives `connected` and `newly_connected`.

    def _connections_start(self) -> dict:
        if self.name != "manage_connections":
            return {}
        return _as_dict(self.start_data) or {}

    def _connections_end(self) -> dict:
        if self.name != "manage_connections":
            return {}
        return _as_dict(self.end_data) or {}

    @property
    def connection_action(self) -> Optional[str]:
        """The action asked for; hermes reads a call without one as status."""
        if self.name != "manage_connections":
            return None
        return _str_or_none(self._connections_start().get("action")) or "status"

    @property
    def connection_targets(self) -> list:
        """What the call named, one entry each: `name` (with the account's
        alias, and the new one for a rename), and for an MCP install `runs`
        (the URL or command line) and `env_keys` (the secrets the user is
        asked for). `headers` and `env` values are left in the log."""
        raw = self._connections_start().get("connectors")
        targets = []
        for entry in raw if isinstance(raw, list) else [raw]:
            if isinstance(entry, str):
                entry = {"name": entry}
            if not isinstance(entry, dict) or not _str_or_none(entry.get("name")):
                continue
            name = entry["name"]
            if alias := _str_or_none(entry.get("alias")):
                name += f" ({alias})"
            if to := _str_or_none(entry.get("to")):
                name += f" → {to}"
            args, keys = entry.get("args"), entry.get("env_keys")
            command = [entry.get("command"),
                       *(args if isinstance(args, list) else [])]
            targets.append({
                "name": name,
                "runs": _str_or_none(entry.get("url")) or " ".join(
                    c for c in command if isinstance(c, str)) or None,
                "env_keys": ", ".join(k for k in keys if isinstance(k, str))
                            if isinstance(keys, list) else None})
        return targets

    @property
    def connection_hosted_available(self) -> Optional[str]:
        """`hosted_available` as the payload gives it. hermes sends it only
        when it is false; an available one shows as its connectors."""
        value = self._connections_end().get("hosted_available")
        return json.dumps(value) if isinstance(value, bool) else None

    @property
    def connection_mcp_servers(self) -> Optional[str]:
        """`mcp_servers` as the payload gives it, one server to a line."""
        servers = self._connections_end().get("mcp_servers")
        if not isinstance(servers, list):
            return None
        if not servers:
            return "[]"
        return "[\n" + ",\n".join(
            "  " + json.dumps(s, ensure_ascii=False) for s in servers) + "\n]"

    @property
    def connection_change(self) -> Optional[str]:
        """The outcome of any action but a status, whose own keys say it."""
        return (None if self.connection_action == "status"
                else self.connection_outcome)

    @property
    def connection_outcome(self) -> Optional[str]:
        """What came back, in a few words: how many connections a status
        found, or the states an action's targets reached."""
        end = self._connections_end()
        parts = []
        for key, noun in (("connectors", "hosted connector"),
                          ("mcp_servers", "MCP server")):
            if isinstance(end.get(key), list):
                count = len(end[key])
                parts.append(f"{count} {noun}" + ("" if count == 1 else "s"))
        if end.get("hosted_available") is False:
            parts.append("hosted unavailable")
        if isinstance(end.get("targets"), list):
            states = [t["state"] for t in end["targets"]
                      if isinstance(t, dict) and _str_or_none(t.get("state"))]
            parts += (states if len(states) == 1 else
                      [f"{states.count(s)} {s}" for s in dict.fromkeys(states)])
        if isinstance(end.get("renamed"), dict):
            parts.append("renamed")
        if isinstance(end.get("newly_connected"), list):
            parts.append(f"{len(end['newly_connected'])} newly connected")
        return " · ".join(parts) or None

    @property
    def connection_rows(self) -> list:
        """Each connection the call returned: its `name`, `state`, `facts`
        and hermes' `detail` or error about it. A hosted connector reports
        `connected` as a boolean, read here as the state it means. A target's
        `connect_url` is left out: it is a live authorization link. MCP
        servers a status found are `connection_mcp_servers`."""
        end = self._connections_end()
        rows = []
        for key in ("connectors", "targets"):
            entries = end.get(key)
            for entry in entries if isinstance(entries, list) else []:
                if not isinstance(entry, dict):
                    continue
                name = (_str_or_none(entry.get("name"))
                        or _str_or_none(entry.get("connector")))
                if name is None:
                    continue
                if alias := _str_or_none(entry.get("alias")):
                    name += f" ({alias})"
                state = _str_or_none(entry.get("state"))
                if state is None and isinstance(entry.get("connected"), bool):
                    state = "connected" if entry["connected"] else "not_connected"
                facts = ["hosted" if key == "connectors" else
                         _str_or_none(entry.get("kind"))]
                tools = entry.get("tool_count")
                if isinstance(tools, int) and not isinstance(tools, bool):
                    facts.append(f"{tools} tool" + ("" if tools == 1 else "s"))
                accounts = entry.get("accounts")
                for account in accounts if isinstance(accounts, list) else []:
                    if isinstance(account, dict):
                        label = (_str_or_none(account.get("alias"))
                                 or _str_or_none(account.get("label")))
                        if label:
                            facts.append(f"account {label}")
                rows.append({"name": name, "state": state,
                             "facts": " · ".join(f for f in facts if f),
                             "detail": _str_or_none(entry.get("error"))
                                       or _str_or_none(entry.get("detail"))})
        for name in end.get("connected") if isinstance(end.get("connected"), list) else []:
            if isinstance(name, str):
                rows.append({"name": name, "state": "connected",
                             "facts": "hosted", "detail": None})
        return rows

    @property
    def connection_hosted_error(self) -> Optional[str]:
        """Why a status could not list hosted connectors, when it still
        listed the MCP servers and so did not fail."""
        return _str_or_none(self._connections_end().get("hosted_error"))

    @property
    def connection_note(self) -> Optional[str]:
        """hermes' sentence to the model about what to do next."""
        end = self._connections_end()
        return next((end[k] for k in ("note", "notice", "hint")
                     if _str_or_none(end.get(k))), None)

    # --- process_manage -------------------------------------------------
    # hermes' handle on a background terminal process (`process_manage` in
    # $HERMES_SOURCE/tools/process_registry.py). The start payload is the
    # call (`action`, `session_id`, then `timeout` / `offset` / `limit` /
    # `data` by action); the end payload — a JSON string on the nemo-relay
    # route — is the registry's answer, whose keys vary by action: poll gives
    # `output_preview`, `uptime_seconds` and `pid`; wait, log and kill give
    # `output`; wait adds `process_running` and a `timeout_note`; an exited
    # process adds `exit_code` and `completion_reason`; list gives `processes`.

    def _process_end(self) -> Optional[dict]:
        return _as_dict(self.end_data) if self.name == "process_manage" else None

    @property
    def process_exit(self) -> Optional[str]:
        """`exit N` once the process has an exit code."""
        end = self._process_end()
        code = end.get("exit_code") if end else None
        if isinstance(code, bool) or not isinstance(code, int):
            return None
        return f"exit {code}"

    @property
    def process_still_running(self) -> Optional[str]:
        """`still running` when a wait ended with the process alive. Only
        said when `status` does not already say it (poll's `running`)."""
        end = self._process_end()
        if end and end.get("process_running") is True \
                and end.get("status") != "running":
            return "still running"
        return None

    @property
    def process_asked(self) -> Optional[str]:
        """What the call asked for, on one line: the wait and the log page.
        A wait clamped to hermes' limit ran for less than this, which
        `process_note` says."""
        start = (_as_dict(self.start_data) or {}) if self.name == "process_manage" else {}
        facts = []
        if (timeout := _process_number(start, "timeout")) is not None:
            facts.append(f"timeout {timeout}s")
        if (offset := _process_number(start, "offset")) is not None:
            facts.append(f"offset {offset}")
        if (limit := _process_number(start, "limit")) is not None:
            facts.append(f"limit {limit}")
        return " · ".join(facts) or None

    @property
    def process_facts(self) -> Optional[str]:
        """How the process stood, on one line: its pid, uptime, end reason
        and log size, or the count of a list."""
        end = self._process_end() or {}
        number = _process_number
        facts = []
        if (pid := number(end, "pid")) is not None:
            facts.append(f"pid {pid}")
        if (uptime := number(end, "uptime_seconds")) is not None:
            facts.append(f"uptime {uptime}s")
        reason = end.get("completion_reason")
        if isinstance(reason, str) and reason:
            facts.append(reason)
        showing, total = end.get("showing"), number(end, "total_lines")
        if isinstance(showing, str) and showing and total is not None:
            facts.append(f"{showing} of {total}")
        if (cut := number(end, "output_cut")) is not None and cut > 0:
            facts.append(f"output cut by {cut:,} chars")
        processes = end.get("processes")
        if isinstance(processes, list):
            facts.append(f"{len(processes)} process"
                         + ("" if len(processes) == 1 else "es"))
        return " · ".join(facts) or None

    @property
    def process_note(self) -> Optional[str]:
        """hermes' sentence to the model about the call — a wait's
        `timeout_note` (which says when a requested wait was clamped), or a
        `note` on any other action."""
        end = self._process_end()
        if not end:
            return None
        for key in ("timeout_note", "note"):
            value = end.get(key)
            if isinstance(value, str) and value:
                return value
        return None

    @property
    def process_output(self) -> Optional[str]:
        """What the process printed, as far as this call returned it: the
        output tail, or poll's preview of it."""
        end = self._process_end()
        if not end:
            return None
        for key in ("output", "output_preview"):
            value = end.get(key)
            if isinstance(value, str) and value.strip():
                return value
        return None

    @property
    def process_output_last_line(self) -> Optional[str]:
        """The last line the process printed, for the row the whole output
        opens from."""
        output = self.process_output
        if output is None:
            return None
        return next(line for line in reversed(output.splitlines())
                    if line.strip())

    # file tool scopes (patch, read_file, write_file, search_files, …)
    # carry the operated-on path in their start payload
    @property
    def path(self) -> Optional[str]:
        return self._start_str("path")

    # the patch scope has two modes (checked against patch_tool's signature
    # in $HERMES_SOURCE/tools/file_tools.py): "replace" (the default — path plus
    # old_string/new_string) and "patch" (a V4A multi-file patch text, no
    # top-level path). The payload names the mode, but fall back to the
    # keys present so a start-only span still resolves.
    @property
    def patch_mode(self) -> Optional[str]:
        if self.name != "patch" or _as_dict(self.start_data) is None:
            return None
        mode = self._start_str("mode")
        if mode:
            return mode
        return "patch" if self.patch_text else "replace"

    @property
    def patch_text(self) -> Optional[str]:
        return self._start_str("patch") if self.name == "patch" else None

    # patch-mode patch scopes carry no top-level path: the touched files
    # live in the V4A patch text's "*** <Op> File:" headers (see hermes
    # tools/patch_parser.py); a move header keeps its "old -> new" whole
    @property
    def patch_paths(self) -> List[str]:
        text = self.patch_text
        if not text:
            return []
        paths = []
        for line in text.splitlines():
            for header in _PATCH_FILE_HEADERS:
                if line.startswith(header):
                    value = line[len(header):].strip()
                    if value and value not in paths:
                        paths.append(value)
        return paths

    # search_files scopes carry the query in their start payload; "pattern"
    # is too generic a key to trust on other scopes
    @property
    def search_pattern(self) -> Optional[str]:
        return self._start_str("pattern") if self.name == "search_files" else None

    @property
    def file_glob(self) -> Optional[str]:
        return self._start_str("file_glob") if self.name == "search_files" else None

    # What a search_files call found (`read_search_files`), for the turn page.
    # `error` is not read here — the generic error row shows it.
    @property
    def search_files_reading(self) -> Optional[dict]:
        if self.name != "search_files":
            return None
        return read_search_files(self.end_data, self.start_data)

    @property
    def search_files_total(self) -> Optional[str]:
        reading = self.search_files_reading
        return reading["total"] if reading else None

    # {label, value, tooltip} rows, the session_search_stats shape.
    # `total_count` is hermes' own key, kept as the label so it reads as what
    # came back rather than as one of the call's parameters.
    @property
    def search_files_stats(self) -> list:
        reading = self.search_files_reading
        if reading is None:
            return []
        stats = [{"label": "total_count", "value": reading["total"],
                  "tooltip": reading["total_tooltip"]}]
        if reading["matched_files"]:
            stats.append({"label": "in files",
                          "value": reading["matched_files"],
                          "tooltip": "Distinct files the returned matches are "
                          "in — a truncated search returns only a page of "
                          "them."})
        if reading["truncated"]:
            stats.append({"label": "truncated",
                          "value": reading["limit_reason"] or "",
                          "tooltip": "Only one page of results came back; "
                          "the model has to page with offset, or narrow the "
                          "pattern, to see more."})
        if reading["omitted"]:
            stats.append({"label": "omitted", "value": "",
                          "tooltip": reading["omitted"]})
        return stats

    # The first SEARCH_FILES_SHOWN hits, one row each: a matched line as
    # {path, line, content}, a file as {path}, a per-file count as
    # {path, count}.
    @property
    def search_files_hits(self) -> list:
        reading = self.search_files_reading
        if reading is None:
            return []
        hits: List[dict] = []
        for g in reading["groups"]:
            if g["lines"]:
                hits.extend({"path": g["path"], "line": ln["line"],
                             "content": ln["content"]} for ln in g["lines"])
            else:
                hits.append({"path": g["path"], "count": g["count"]})
            if len(hits) >= SEARCH_FILES_SHOWN:
                break
        return hits[:SEARCH_FILES_SHOWN]

    # How many returned hits `search_files_hits` leaves out.
    @property
    def search_files_unshown(self) -> Optional[str]:
        reading = self.search_files_reading
        if reading is None or reading["hits"] <= SEARCH_FILES_SHOWN:
            return None
        return f"+{reading['hits'] - SEARCH_FILES_SHOWN} more returned"

    # web_search and mem0_search scopes carry their search query in the start
    # payload; "query" is too generic a key to trust on other scopes.
    # session_search also has a query but only in one of its four modes, so it
    # is handled by the mode-aware properties below rather than here.
    @property
    def search_query(self) -> Optional[str]:
        if self.name in ("web_search", "mem0_search"):
            return self._start_str("query")
        return None

    # mem0's payloads are read in `plugins/memory/mem0/spans.py`, by the plugin that
    # owns that tool, and reach a spec as span readers (ADR 17). Nothing here
    # knows what a mem0 search result looks like — the properties that did
    # (`mem0_results`, `mem0_result_count`) moved there whole.

    # session_search is a single scope with four modes (see hermes
    # tools/session_search_tool.py): discover (search by query), scroll (a
    # window around an anchor message), read (a whole session), browse (recent
    # sessions). The end payload names the mode outright, but that is absent
    # while the span is open or if its end mark is lost, so fall back to
    # inferring it from the start-payload keys using the tool's own dispatch
    # precedence: an anchor means scroll, else a session_id means read, else a
    # query means discover, else browse.
    @property
    def session_search_mode(self) -> Optional[str]:
        if self.name != "session_search":
            return None
        end = _as_dict(self.end_data)
        if end is not None:
            mode = end.get("mode")
            if isinstance(mode, str) and mode:
                return mode
        start = _as_dict(self.start_data)
        if start is None:
            return None
        if start.get("session_id") and start.get("around_message_id") is not None:
            return "scroll"
        if start.get("session_id"):
            return "read"
        if start.get("query"):
            return "discover"
        return "browse"

    # One-line summary of what a session_search span targets, from the start
    # payload (available while the span is still open). None leaves just the
    # mode tag showing.
    @property
    def session_search_summary(self) -> Optional[str]:
        mode = self.session_search_mode
        if mode is None:
            return None
        start = _as_dict(self.start_data) or {}
        if mode == "discover":
            query = start.get("query")
            return query if isinstance(query, str) and query else None
        if mode == "scroll":
            parts = []
            sid = start.get("session_id")
            if isinstance(sid, str) and sid:
                parts.append(f"session {sid}")
            anchor = start.get("around_message_id")
            if anchor is not None:
                parts.append(f"around msg {anchor}")
            window = start.get("window")
            if isinstance(window, int) and not isinstance(window, bool):
                parts.append(f"window {window}")
            return " · ".join(parts) or None
        if mode == "read":
            sid = start.get("session_id")
            return f"session {sid}" if isinstance(sid, str) and sid else "whole session"
        if mode == "browse":
            return "recent sessions"
        return None

    # Detail-mode result stats for a session_search span, drawn from the end
    # payload — a list of {label, value, tooltip} rows, one per meaningful
    # count the mode reports. Empty while the span is open (no end payload).
    @property
    def session_search_stats(self) -> list:
        if self.name != "session_search":
            return []
        end = _as_dict(self.end_data)
        if end is None:
            return []
        mode = end.get("mode")
        stats: List[dict] = []

        def add_int(key: str, label: str, tooltip: str) -> None:
            value = end.get(key)
            # bool is an int subclass; the payload also carries booleans
            if isinstance(value, bool) or not isinstance(value, int):
                return
            stats.append({"label": label, "value": value, "tooltip": tooltip})

        if mode == "discover":
            add_int("count", "count",
                    "Session entries actually returned — a matched session is "
                    "dropped when it is title-only or its anchored view can't be "
                    "built, so this can be lower than sessions searched.")
            add_int("sessions_searched", "sessions searched",
                    "Distinct matching sessions collected before building result "
                    "views: deduped by session lineage and capped at the requested "
                    "limit — not the size of the corpus scanned. count ≤ sessions "
                    "searched ≤ limit.")
        elif mode == "scroll":
            add_int("messages_before", "before",
                    "Messages in the session before the returned window around the "
                    "anchor message.")
            add_int("messages_after", "after",
                    "Messages in the session after the returned window around the "
                    "anchor message.")
        elif mode == "read":
            add_int("message_count", "messages",
                    "Total messages in the session. When truncated, only the first "
                    "+ last slice is returned; scroll with around_message_id to read "
                    "the middle.")
            if end.get("truncated") is True:
                stats.append({"label": "truncated", "value": "",
                              "tooltip": "The session was longer than the read "
                              "window, so only the first + last slice is shown."})
        elif mode == "browse":
            add_int("count", "sessions",
                    "Number of recent sessions listed.")
        return stats

    # The sessions a discover-mode session_search returned, one dict each,
    # from the end payload's `results`: `session_id`, `label` (its title, or
    # the id when untitled), `when`, `source`, `matched_role`,
    # `snippet` (hermes' own, the hit marked `>>>…<<<`) and `at_us`, the
    # matched message's time in µs — found among the messages the result
    # carries by `match_message_id`, None when it is not among them. Empty
    # in other modes and while the span is open.
    @property
    def session_search_results(self) -> list:
        if self.name != "session_search":
            return []
        end = _as_dict(self.end_data)
        if end is None or end.get("mode") != "discover":
            return []
        results = end.get("results")
        out: List[dict] = []
        for entry in results if isinstance(results, list) else ():
            if not isinstance(entry, dict):
                continue
            sid = _str_or_none(entry.get("session_id"))
            if sid is None:
                continue
            out.append({
                "session_id": sid,
                "label": _str_or_none(entry.get("title")) or sid,
                "when": _str_or_none(entry.get("when")),
                "source": _str_or_none(entry.get("source")),
                "matched_role": _str_or_none(entry.get("matched_role")),
                "snippet": _str_or_none(entry.get("snippet")),
                "at_us": _session_match_us(entry),
            })
        return out

    # The `memory` scope is a different tool from mem0's
    # (checked against $HERMES_SOURCE/tools/memory_tool.py): bounded, file-backed,
    # §-delimited entries in two char-limited stores under
    # $HERMES_HOME/memories/ — MEMORY.md (the agent's own notes, `target`
    # "memory") and USER.md (who the user is, `target` "user") — injected
    # into the system prompt as a snapshot at session start. mem0 is the
    # searched-on-demand store; this one is always in the prompt, which is
    # why its writes are mostly entries being shortened to fit the budget.
    #
    # Two shapes, dispatched by the tool in this order: an `operations` list
    # of {action, content?, old_text?} applied atomically, else a single
    # top-level {action, content?, old_text?}. Both are normalized to one
    # list here so the turn page renders them the same way.
    @property
    def memory_action(self) -> Optional[str]:
        """The mode tag: add/replace/remove, or batch for the list shape.

        `operations` wins over an explicit `action` because the tool
        dispatches on it first — and a staged batch replayed from the
        approval queue carries both (action "batch" plus the list).
        """
        if self.name != "memory":
            return None
        data = _as_dict(self.start_data)
        if data is None:
            return None
        if isinstance(data.get("operations"), list):
            return "batch"
        action = data.get("action")
        return action if isinstance(action, str) and action else None

    @property
    def memory_target(self) -> Optional[str]:
        # which of the two stores was written: "memory" or "user"
        return self._start_str("target") if self.name == "memory" else None

    @property
    def memory_ops(self) -> list:
        """Every write in the span, batch or single, as {action, old_text,
        content}. old_text is the entry matched (a short unique substring,
        not an id — the tool matches by containment); content is what
        replaces it, so an add has only content and a remove only old_text.
        `text` is whichever of the two the summary line should carry.

        Three more keys come from `resolve_memory_entries`, which is the
        only thing that fills `memory_entries` in: `old_entry` is the whole
        entry the fragment matched where the turn itself said what the store
        held, `old_shown` is what the − side displays (that entry, else the
        fragment as logged), and `old_entry_note` is the provenance line the
        page must print beside it. Unresolved, they are None, None and the
        reason — never a silent fallback to the fragment.
        """
        if self.name != "memory":
            return []
        data = _as_dict(self.start_data)
        if data is None:
            return []
        ops = data.get("operations")
        if not isinstance(ops, list):
            ops = [data]
        out = []
        for op in ops:
            if not isinstance(op, dict):
                continue
            action = op.get("action")
            if not (isinstance(action, str) and action):
                continue
            content = op.get("content")
            old_text = op.get("old_text")
            content = content if isinstance(content, str) and content else None
            old_text = old_text if isinstance(old_text, str) and old_text else None
            # keyed by position in this same list, which is why the resolver
            # walks `memory_ops` rather than the raw payload
            found = self.memory_entries.get(len(out)) or {}
            entry = found.get("entry")
            out.append({"action": action, "content": content,
                        "old_text": old_text,
                        "old_entry": entry,
                        "old_shown": entry or old_text,
                        "old_entry_note": found.get("note"),
                        # a remove names only the entry it drops, so that is
                        # the one line worth showing for it
                        "text": content or old_text})
        return out

    # The char budget is the whole story of this tool — a memory span
    # succeeds or fails on it, and the end payload reports it either way
    # (as "97% — 1,335/1,375 chars" on success, a bare "1,338/1,375" on
    # the rejection, so it is shown verbatim rather than reformatted).
    @property
    def memory_stats(self) -> list:
        if self.name != "memory":
            return []
        end = _as_dict(self.end_data)
        if end is None:
            return []
        stats = []
        usage = end.get("usage")
        if isinstance(usage, str) and usage:
            stats.append({"label": "usage", "value": usage,
                          "tooltip": "Characters used of this store's limit "
                          "after the write. Entries must be shortened or "
                          "removed to make room once it is full."})
        count = end.get("entry_count")
        if isinstance(count, int):
            stats.append({"label": "entries", "value": str(count),
                          "tooltip": "Entries in the store after the write."})
        return stats

    # A rejected write comes back with the whole store attached — the error
    # text points at it ("see current_entries below") because the model has
    # to consolidate the existing entries before its own will fit. Detail
    # mode only: it is the store's state, not this write.
    @property
    def memory_current_entries(self) -> list:
        if self.name != "memory":
            return []
        end = _as_dict(self.end_data)
        if end is None:
            return []
        entries = end.get("current_entries")
        if not isinstance(entries, list):
            return []
        return [e for e in entries if isinstance(e, str) and e]

    # execute_code scopes carry the program in their start payload; the
    # first line stands in for it inline, the full text goes in the title
    @property
    def code(self) -> Optional[str]:
        return self._start_str("code") if self.name == "execute_code" else None

    @property
    def code_first_line(self) -> Optional[str]:
        code = self.code
        return code.split("\n", 1)[0] if code else None

    # web_extract scopes carry a list of target urls in their start payload
    @property
    def web_extract_urls(self) -> list:
        if self.name != "web_extract":
            return []
        data = _as_dict(self.start_data)
        if data is None:
            return []
        urls = data.get("urls")
        if not isinstance(urls, list):
            return []
        return [u for u in urls if isinstance(u, str) and u]

    # todo scopes carry the full task list in their start payload; a call
    # without "todos" is a read, and merge-mode items may omit content —
    # both render nothing rather than erroring
    @property
    def todo_contents(self) -> list:
        if self.name != "todo":
            return []
        data = _as_dict(self.start_data)
        if data is None:
            return []
        todos = data.get("todos")
        if not isinstance(todos, list):
            return []
        return [
            t["content"] for t in todos
            if isinstance(t, dict)
            and isinstance(t.get("content"), str) and t["content"]
        ]

    # delegate_task scopes carry the subagent briefs in their start
    # payload — batch mode as a "tasks" list of {goal, context} dicts,
    # single mode as top-level goal/context keys
    @property
    def delegate_tasks(self) -> list:
        if self.name != "delegate_task":
            return []
        data = _as_dict(self.start_data)
        if data is None:
            return []
        tasks = data.get("tasks")
        if not isinstance(tasks, list):
            tasks = [data]
        out = []
        for t in tasks:
            if not isinstance(t, dict):
                continue
            goal = t.get("goal")
            if not (isinstance(goal, str) and goal):
                continue
            context = t.get("context")
            out.append({
                "goal": goal,
                "context": context if isinstance(context, str) and context else None,
            })
        return out

    @property
    def delegate_goals(self) -> list:
        return [t["goal"] for t in self.delegate_tasks]

    # skill scopes (skill_view/skill_manage) describe the skill touched in
    # their start payload — name, optional file within the skill, and for
    # skill_manage the action; the keys are too generic to trust elsewhere
    @property
    def _is_skill_scope(self) -> bool:
        return self.name in ("skill_view", "skill_manage")

    # skill_manage takes two shapes (checked against skill_manage and
    # _skill_manage_batch in $HERMES_SOURCE/tools/skill_manager_tool.py and
    # skill_manager_batch.py): an `operations` list of {action, name, ...}
    # applied atomically — the only shape the tool advertises — else the
    # legacy flat {action, name, ...}, still accepted for old transcripts and
    # staged-write replay. `operations` wins when both are present, as it
    # does in the tool, and an op without a name falls back to the top-level
    # one. Both are normalized to one list here.
    @property
    def skill_ops(self) -> list:
        """Every write in a skill_manage span, as {action, name, file_path,
        category, absorbed_into, old_string, new_string}. new_string keeps
        "" (a patch deleting its matched text); every other empty value is
        None. skill_view has no ops."""
        if self.name != "skill_manage":
            return []
        data = _as_dict(self.start_data)
        if data is None:
            return []
        ops = data.get("operations")
        default_name = data.get("name")
        if not isinstance(ops, list):
            ops, default_name = [data], None
        out = []
        for op in ops:
            if not isinstance(op, dict):
                continue
            action = _str_or_none(op.get("action"))
            if action is None:
                continue
            new_string = op.get("new_string")
            out.append({
                "action": action,
                "name": _str_or_none(op.get("name")) or _str_or_none(default_name),
                "file_path": _str_or_none(op.get("file_path")),
                "category": _str_or_none(op.get("category")),
                "absorbed_into": _str_or_none(op.get("absorbed_into")),
                "old_string": _str_or_none(op.get("old_string")),
                "new_string": new_string if isinstance(new_string, str) else None,
            })
        return out

    @property
    def skill_batch_ops(self) -> list:
        """The ops of a skill_manage call that made more than one write — the
        ones the turn page lists one by one. A lone op, in either shape, is
        shown by the scalar skill_* fields instead, so it reads the same
        whichever shape carried it.

        Each op also gets `own_name`: its skill's name when the batch spans
        several skills, else None — a batch on one skill names it once, on
        the summary line."""
        ops = self.skill_ops
        if len(ops) < 2:
            return []
        mixed = len(self.skill_batch_names) > 1
        return [dict(op, own_name=op["name"] if mixed else None) for op in ops]

    @property
    def skill_batch_names(self) -> list:
        """The distinct skills a batch wrote to, in the order it first
        touched them."""
        ops = self.skill_ops
        if len(ops) < 2:
            return []
        return list(dict.fromkeys(op["name"] for op in ops if op["name"]))

    @property
    def skill_batch_count(self) -> Optional[str]:
        # how many writes a batch made, for the summary line
        n = len(self.skill_ops)
        return f"{n} writes" if n > 1 else None

    def _skill_field(self, key: str) -> Optional[str]:
        """`key` of the one skill this span touched in one write: skill_view's
        payload, or a skill_manage call's lone op. None for a batch."""
        if self.name == "skill_view":
            return self._start_str(key)
        ops = self.skill_ops
        return ops[0][key] if len(ops) == 1 else None

    @property
    def skill_name(self) -> Optional[str]:
        # A batch that wrote to one skill throughout still names it, which is
        # what the summary line and the "view skill" link want.
        if self.name == "skill_manage" and len(self.skill_ops) > 1:
            names = {op["name"] for op in self.skill_ops}
            return names.pop() if len(names) == 1 else None
        return self._skill_field("name") if self._is_skill_scope else None

    @property
    def skill_file_path(self) -> Optional[str]:
        return self._skill_field("file_path") if self._is_skill_scope else None

    @property
    def skill_action(self) -> Optional[str]:
        # "batch" for a call of several writes; each op's own action is on
        # its detail row
        if self.name != "skill_manage":
            return None
        return "batch" if len(self.skill_ops) > 1 else self._skill_field("action")

    @property
    def skill_category(self) -> Optional[str]:
        # only skill_manage "create" payloads carry a category; absent on
        # patch/write_file, so this is None for those actions
        return self._skill_field("category") if self.name == "skill_manage" else None

    # a skill_manage "patch" carries the replaced text as old_string /
    # new_string (checked against skill_manage's signature in
    # $HERMES_SOURCE/tools/skill_manager_tool.py) — not a V4A patch text like the file
    # tools' patch scope, whose "replace" mode names the same two keys.
    # old_string is required and non-empty in both.
    @property
    def skill_old_string(self) -> Optional[str]:
        return self._skill_field("old_string") if self.name == "skill_manage" else None

    @property
    def skill_new_string(self) -> Optional[str]:
        return self._skill_field("new_string") if self.name == "skill_manage" else None

    # replace-mode patch scopes carry the same pair; patch mode carries
    # neither, so these are None there and the patch text renders instead
    @property
    def patch_old_string(self) -> Optional[str]:
        return self._start_str("old_string") if self.name == "patch" else None

    @property
    def patch_new_string(self) -> Optional[str]:
        return self._new_string() if self.name == "patch" else None

    def _new_string(self) -> Optional[str]:
        """A patch's replacement text — possibly the empty string.

        Read straight from the payload rather than through `_start_str`,
        which folds "" into None: an empty new_string is a real patch that
        deletes the matched text (both tools document passing "" for that),
        and the turn page says so. None here means the key was absent.
        """
        data = _as_dict(self.start_data)
        value = data.get("new_string") if data is not None else None
        return value if isinstance(value, str) else None

    @property
    def skill_absorbed_into(self) -> Optional[str]:
        # only a skill_manage "delete" that merged the skill elsewhere names
        # the skill it was folded into; absent otherwise. A delete is always
        # the sole op of its call, so this is never needed on a batch.
        return (self._skill_field("absorbed_into")
                if self.name == "skill_manage" else None)

    # a skill scope that failed on a bare name matching more than one skill
    # names every colliding SKILL.md in a "matches" list on its end payload
    # (checked against skill_view/skill_manage's ambiguity error in
    # $HERMES_SOURCE/tools/skill_tool.py). The error string itself does not
    # carry the paths, so this is the one place they are read. Detail mode only,
    # like memory's current_entries: it is the outcome, not the request.
    @property
    def skill_ambiguous_matches(self) -> list:
        if not self._is_skill_scope:
            return []
        end = _as_dict(self.end_data)
        if end is None:
            return []
        matches = end.get("matches")
        if not isinstance(matches, list):
            return []
        return [m for m in matches if isinstance(m, str) and m]

    # skills_list ($HERMES_SOURCE/tools/skills_tool.py) takes an optional
    # `category` filter and returns `skills` ({name, description, category}
    # each), `categories` and `count`. `categories` is computed *after* the
    # filter, so a filtered call's list is just the filter again, and every
    # skill's category repeats it: both are dropped for a filtered call, since
    # the category tag on the summary line already says it.
    def _skills_list_end(self) -> Optional[dict]:
        if self.name != "skills_list":
            return None
        return _as_dict(self.end_data)

    def _skills_list_filtered(self) -> bool:
        start = _as_dict(self.start_data) or {}
        category = start.get("category")
        return isinstance(category, str) and bool(category)

    @property
    def skills_list_count(self) -> Optional[str]:
        """`N skills`, from `count`, or the list's length when `count` is
        absent (hermes omits it when no skills exist at all)."""
        end = self._skills_list_end()
        if end is None:
            return None
        count = end.get("count")
        if isinstance(count, bool) or not isinstance(count, int):
            skills = end.get("skills")
            if not isinstance(skills, list):
                return None
            count = len(skills)
        return f"{count} skill" + ("" if count == 1 else "s")

    @property
    def skills_list_categories(self) -> Optional[str]:
        end = self._skills_list_end()
        if end is None or self._skills_list_filtered():
            return None
        cats = end.get("categories")
        if not isinstance(cats, list):
            return None
        return ", ".join(c for c in cats if isinstance(c, str) and c) or None

    @property
    def skills_list_skills(self) -> list:
        end = self._skills_list_end()
        if end is None:
            return []
        skills = end.get("skills")
        if not isinstance(skills, list):
            return []
        filtered = self._skills_list_filtered()

        def text(value):
            return value if isinstance(value, str) and value else None

        return [{"name": text(s.get("name")),
                 "description": text(s.get("description")),
                 "category": None if filtered else text(s.get("category"))}
                for s in skills if isinstance(s, dict) and text(s.get("name"))]

    # vision_analyze start payloads carry the image looked at (a URL or local
    # path) and the question asked of it; keys are too generic to trust
    # outside the scope, so gate on the span name
    @property
    def vision_image_url(self) -> Optional[str]:
        return (self._start_str("image_url")
                if self.name == "vision_analyze" else None)

    @property
    def vision_question(self) -> Optional[str]:
        return (self._start_str("question")
                if self.name == "vision_analyze" else None)

    # tool_describe is hermes' lazy-tool lookup: the model asks for the full
    # schema of one or more tools before calling them. The names it asked for
    # ride the start payload (`names`); the definitions come back in the end
    # payload's `tools`, which the generic fallback never reads — so without
    # these the span shows only what was looked up, not what came back.
    @property
    def tool_describe_names(self) -> list:
        if self.name != "tool_describe":
            return []
        data = _as_dict(self.start_data)
        if data is None:
            return []
        names = data.get("names")
        if not isinstance(names, list):
            return []
        return [n for n in names if isinstance(n, str) and n]

    @property
    def tool_describe_tools(self) -> list:
        """Each returned tool as `{name, description}`, for the detail rows.
        The whole schema — parameters and all — is the `schema` Full."""
        if self.name != "tool_describe":
            return []
        return [{"name": d["name"], "description": d["description"]}
                for d in tool_describe_definitions(self.end_data)]

    @property
    def tool_describe_schemas(self) -> list:
        """The returned schemas as labelled sections for the `schema` Full."""
        if self.name != "tool_describe":
            return []
        return tool_describe_sections(self.end_data)


# --- which entry a memory write matched -----------------------------------
#
# The `memory` tool addresses an entry by a fragment of it, not by an id
# ($HERMES_SOURCE/tools/memory_tool.py: `[e for e in entries if old_text in
# e]`), and logs only the fragment. So the − side of a replace is a few
# words where the store held a whole sentence, and nothing in the span says
# what the rest of it was.
#
# The turn often does, though. A write that fails the char budget comes back
# with `current_entries` — the entire store — and consolidating after such a
# rejection is the routine reason for a replace in the first place, so the
# listing and the write that uses it usually sit seconds apart in one turn.
# Matching the fragment against that listing recovers the entry.
#
# Two limits are deliberate, and both are why the note beside the recovered
# text names the listing rather than presenting the entry as logged
# (design principle 2 — derived data says where it came from):
#
# - **The listing is a snapshot, not a running model of the store.** A write
#   that *succeeded* leaves the store somewhere this app cannot see: the
#   success payload reports a char count and an entry count, never the
#   entries. So a landed write drops the snapshot for that store, and later
#   ops go unresolved until another rejection lists it again. Replaying our
#   own idea of the writes onto it would be a second store, kept by us,
#   diverging silently — the thing ADR 2 exists to prevent.
# - **Within one span it is replayed**, because there the log is complete: a
#   batch is applied atomically to one working list and every operation in it
#   is on the span, so the state each op matched against is a reading of the
#   payload rather than a guess about the world.
MEMORY_SCOPE = "memory"


def resolve_memory_entries(turn) -> None:
    """Recover the whole entry behind each memory write's `old_text`, in place.

    Reads across the spans of one turn, so it is a turn-level pass rather
    than a `Span` property, and it is called for the turn being *viewed* —
    it needs end payloads, which are in the log rather than the index
    (ADR 11), so running it over every turn would hydrate the whole log.

    Idempotent: each span's result is rebuilt from scratch, so a re-render of
    a cached assembly gets the same answer.
    """
    listings = {}                      # target -> (entries, as-of us)
    for span in sorted(turn.spans, key=lambda s: s.start_us):
        if span.name != MEMORY_SCOPE:
            continue
        span.memory_entries = {}
        target = span.memory_target
        listed = span.memory_current_entries
        if listed:
            # Every payload carrying `current_entries` is a rejection, and a
            # rejected write — batch included, it is all-or-nothing — changed
            # nothing. The listing therefore describes the store as this span
            # found it, and holds for this span's own ops as well as later ones.
            listings[target] = (listed, span.end_us or span.start_us)
        listing = listings.get(target)
        if listing is not None:
            entries, as_of_us = listing
            working = list(entries)
            # `memory_ops` is read once here, before the results go in, and
            # rebuilt with them when the page asks for it
            for i, op in enumerate(span.memory_ops):
                found = _match_memory_entry(op, working, as_of_us, span)
                if found is not None:
                    span.memory_entries[i] = found
                _replay_memory_op(op, working)
        if _memory_write_landed(span):
            listings.pop(target, None)


def resolve_tool_result_links(turn) -> None:
    """Stamp each tool span with where its result was fed back to the model.

    A tool call runs, and its result is sent into the *next* llm request as a
    `tool_result` message — which lives on a different span from the tool's
    own. This walks the turn's llm spans, finds the `tool_call` section each
    result was fed back under (the same `_message_sections` order the prompt page anchors on,
    so the `m{n}` here is the `m{n}` there), and stamps the tool span whose
    call it answers with that prompt's uuid and anchor. The tool span's row
    then links straight to the call and its result in context
    (`scopes._RESULT_IN_PROMPT`).

    Turn-level, like `resolve_memory_entries` and for the same reason: it reads
    across spans and needs the hydrated request payloads (ADR 11), so it runs
    only for the turn being viewed. Idempotent — rebuilt from scratch each call.

    A result whose call appears in no llm prompt of this turn — still in
    flight, or consumed in a turn this one does not hold — leaves its span
    unstamped, and the link simply does not draw (`spec_link` drops a Link
    whose route args are absent).
    """
    location = {}                      # call_id -> (llm span uuid, m{n} anchor)
    for span in sorted(turn.spans, key=lambda s: s.start_us):
        sections = span.llm_request_messages
        if not sections:
            continue
        for index, sec in enumerate(sections, start=1):
            call_id = sec.get("call_id") if isinstance(sec, dict) else None
            # The first prompt to carry a result is the one that consumed it;
            # a later call resending the same history must not steal the link.
            if call_id and call_id not in location:
                location[call_id] = (getattr(span, "uuid", None), f"m{index}")
    for span in turn.spans:
        uuid, anchor = location.get(span.tool_call_id or "", (None, None))
        span.result_prompt_uuid = uuid
        span.result_prompt_anchor = anchor


def _memory_write_landed(span) -> bool:
    """Whether this write reached the store — i.e. whether a listing taken
    before it still describes what is there.

    Unknown counts as landed. A span still in flight, or one whose end
    payload could not be read, must not leave later rows quoting a store
    that may have moved on.
    """
    end = _as_dict(span.end_data)
    if end is not None and isinstance(end.get("success"), bool):
        return end["success"]
    return not span.failed


def _match_memory_entry(op, entries, as_of_us, span) -> Optional[dict]:
    """The one listed entry this op's fragment matched, with its provenance.

    None when there is nothing to add: an add (no fragment), or a fragment
    that is already the whole entry. Otherwise the note says what happened,
    including when the listing could not answer — an unmatched or ambiguous
    fragment is stated rather than passed over, so the row never looks like
    one we simply chose not to resolve.
    """
    fragment = (op.get("old_text") or "").strip()
    if not fragment:
        return None
    matched = {e for e in entries if fragment in e}
    listing = _listing_phrase(as_of_us, span)
    if len(matched) > 1:
        # what the tool itself rejects as ambiguous, unless the duplicates
        # are identical — either way, not something to pick between here
        return {"entry": None,
                "note": f"{len(matched)} entries in {listing} contain this "
                        "text — not resolved to one"}
    if not matched:
        return {"entry": None,
                "note": f"no entry in {listing} contains this text"}
    entry = next(iter(matched))
    if entry.strip() == fragment:
        return None                    # the fragment was the whole entry
    # The fragment goes in the note because the entry has taken its place on
    # the row: it is what the payload actually says, beside the text this app
    # worked out.
    return {"entry": entry,
            "note": f"matched entry from {listing} · logged as “{fragment}”"}


def _listing_phrase(as_of_us: int, span) -> str:
    """Which store listing answered, and how long before this call it was
    taken — the provenance half of every note above.

    Milliseconds are worth printing: consecutive memory calls in one turn are
    routinely that close, and "0 s earlier" would read as a rounding error
    rather than as the tight loop it is.
    """
    gap_s = (span.start_us - as_of_us) / 1_000_000
    if gap_s <= 0:
        return "the store listing this call returned"
    if gap_s < 1:
        return f"the store listing {gap_s * 1000:.0f} ms earlier in this turn"
    if gap_s < 90:
        return f"the store listing {gap_s:.0f} s earlier in this turn"
    return f"the store listing {gap_s / 60:.0f} min earlier in this turn"


def _replay_memory_op(op, working: list) -> None:
    """Apply one op to the working list, as the tool applies a batch.

    Only ever within a single span (see the note above the module's
    MEMORY_SCOPE). Matching is the tool's own containment rule, so a later op
    in a batch sees what the earlier ones left it rather than the entry one
    of them already replaced.
    """
    action, content = op.get("action"), op.get("content")
    fragment = (op.get("old_text") or "").strip()
    if action == "add":
        if content:
            working.append(content)
        return
    if not fragment:
        return
    idx = next((i for i, e in enumerate(working) if fragment in e), None)
    if idx is None:
        return
    if action == "remove":
        working.pop(idx)
    elif action == "replace" and content:
        working[idx] = content



def _unwrap_prompt(content: str) -> Optional[str]:
    """A wire message with hermes' own envelope taken back off.

    Only the two wrappers hermes is known to add are removed — the
    `[Workspace::v1: …]` header and the recalled-memory block appended after
    the prompt. A message carrying neither comes back whole: cutting at a
    guess would be this app inventing a prompt boundary.
    """
    text = WORKSPACE_PREFIX.sub("", content)
    text = MEMORY_CONTEXT.sub("", text)
    text = text.strip()
    return text or None


def _fence(text: str, lang: str = "") -> str:
    """`text` in a code fence long enough to survive whatever is inside it.

    Tool arguments are JSON and tool results are whatever a tool printed —
    including, routinely, markdown with its own fences. CommonMark closes a
    fence only on a run of backticks at least as long as the opening one, so
    counting the longest run inside and going one better is what keeps a
    result from ending the block that holds it.
    """
    longest = 0
    run = 0
    for char in text:
        run = run + 1 if char == "`" else 0
        longest = max(longest, run)
    ticks = "`" * max(3, longest + 1)
    return f"{ticks}{lang}\n{text}\n{ticks}"


# --- reading a tool result for the prompt page (docs/design/adr/0017) -------
#
# A tool result on the request page is wire text like any message, and is shown
# as a raw dump. A few tools return a shape this app can read into something
# better — and does, as a formatted tab beside the raw one. The reading is
# contributed here because these are hermes' own tools; another system's result
# is read by that system, the same rule the module opens with.
#
# A reader takes the result message's body text and returns a dict the page
# knows how to draw, or None to leave the result a raw dump — the same "read the
# shape, degrade if it isn't there" discipline as every reading here. The body
# is wire content, which for a high-risk tool (web_search, browser_*, mcp_*)
# hermes wrapped in an <untrusted_tool_result> envelope before it reached the
# model; the reader sees through that framing to the payload, but the raw tab
# still shows the verbatim wrapped text, envelope and all. URL scheme-safety for
# any link the formatted view draws is decided at render time, not here — see
# `fulltext._safe_http_url`.


# hermes' own framing (tool_dispatch_helpers.py), not the tool's output: the
# tags of the envelope it wraps a high-risk result in. Case-insensitive to match
# the defang there. Its presence is the signal that the payload is
# attacker-influenceable, which the formatted view keeps even though it reads
# past the wrapper to the data.
_UNTRUSTED_OPEN_RE = re.compile(r'<untrusted_tool_result[^>]*>', re.IGNORECASE)
_UNTRUSTED_CLOSE_RE = re.compile(r'</untrusted_tool_result>', re.IGNORECASE)


def _untrusted_notice(text: str) -> Optional[str]:
    """hermes' own instruction from inside the envelope — the "The following
    content was retrieved…" paragraph it writes between the tag and the payload
    — or None when `text` carries no envelope.

    The paragraph verbatim, not this app's paraphrase: it is what the model was
    actually told about the block, so the formatted view shows it word for word
    (the tags themselves are dropped — they are the wire delimiter, not a
    message). The payload of a readable result is JSON, so its first bracket
    bounds the notice; the closing tag bounds it otherwise."""
    if not isinstance(text, str):
        return None
    match = _UNTRUSTED_OPEN_RE.search(text)
    if match is None:
        return None
    after = _UNTRUSTED_CLOSE_RE.split(text[match.end():], 1)[0]
    brackets = [i for i in (after.find("{"), after.find("[")) if i != -1]
    notice = (after[:min(brackets)] if brackets else after).strip()
    return notice or None


def _first_json_value(text: str) -> Any:
    """The first JSON object or array embedded in `text`, parsed, or None.

    Scans from the first bracket so a fixed preamble ahead of the payload —
    hermes' untrusted-result notice sits between the envelope tags and the data
    — does not defeat the parse. `raw_decode` stops at the end of the first
    value and ignores any trailing text (the closing tag)."""
    starts = [i for i in (text.find("{"), text.find("[")) if i != -1]
    if not starts:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(text, min(starts))
    except ValueError:
        return None
    return value


def _parse_json_payload(text: str) -> Any:
    """A tool result's JSON, whether it arrived bare or inside the envelope.

    The whole string first (a result read straight from the span carries no
    envelope), then the first embedded value (the prompt page's copy is wrapped
    with a notice around it). None when neither yields JSON."""
    if not isinstance(text, str):
        return None
    try:
        return json.loads(text.strip())
    except ValueError:
        return _first_json_value(text)


def _read_web_search_result(text: str) -> Optional[dict]:
    """web_search's result read into `{ok, error, results:[{title, url,
    description, position}]}`, or None when the payload is not that shape.

    The tool returns `{"success": bool, "data": {"web": [...]}}` on a hit and
    `{"success": false, "error": "..."}` on a miss (hermes `tools/web_tools.py`).
    Both are recognized; anything else falls back to the raw dump rather than
    being forced into rows this app cannot vouch for (design principle 3)."""
    data = _parse_json_payload(text)
    if not isinstance(data, dict):
        return None
    inner = data.get("data")
    # Recognizable only as this tool's shape: a success flag, and either a
    # results container or an error. A bare dict that happens to be JSON is not.
    if "success" not in data and not isinstance(inner, dict):
        return None
    ok = bool(data.get("success"))
    results = []
    web = inner.get("web") if isinstance(inner, dict) else None
    if isinstance(web, list):
        for item in web:
            if not isinstance(item, dict):
                continue
            results.append({
                "title": _str_or_none(item.get("title")),
                "url": _str_or_none(item.get("url")),
                "description": _str_or_none(item.get("description")),
                "position": item.get("position"),
            })
    return {
        "ok": ok,
        "error": None if ok else _str_or_none(data.get("error")),
        "results": results,
    }


def _read_web_extract_result(text: str) -> Optional[dict]:
    """web_extract's result read into `{ok, error, results:[{url, title,
    content, error}]}`, or None when the payload is not that shape.

    The tool returns `{"results": [{"url", "title", "content", "error", ...}]}`
    on a run — one entry per requested page, each carrying its own `error` when
    that URL alone could not be fetched (blocked, invalid, unreachable) — and
    `{"success": false, "error": "..."}` when the whole call was refused or
    nothing was reachable (hermes `tools/web_tools.py`). Both are recognized;
    anything else falls back to the raw dump rather than being forced into rows
    this app cannot vouch for (design principle 3)."""
    data = _parse_json_payload(text)
    if not isinstance(data, dict):
        return None
    entries = data.get("results")
    # This tool's shape: a per-page `results` list, or the whole-call error
    # form (a bare `success` flag). A dict that is neither is left a raw dump.
    if not isinstance(entries, list) and "success" not in data:
        return None
    # The results form carries no `success` key; its presence at all means the
    # call succeeded. The error form sets it False.
    ok = bool(data.get("success", True))
    results = []
    for item in entries or ():
        if not isinstance(item, dict):
            continue
        results.append({
            "url": _str_or_none(item.get("url")),
            "title": _str_or_none(item.get("title")),
            "content": _str_or_none(item.get("content")),
            "error": _str_or_none(item.get("error")),
        })
    return {
        "ok": ok,
        "error": None if ok else _str_or_none(data.get("error")),
        "results": results,
    }


# Keyed by the tool a result answers (from the paired call). Add a tool by
# adding its reader here; nothing else in the page changes.
def _read_search_files_result(text: str) -> Optional[dict]:
    """search_files' result for the prompt page: the `read_search_files`
    reading under `search`, beside the `{ok, error, results}` every reader
    returns. A result without `total_count` is not this tool's shape and stays
    a raw dump."""
    reading = read_search_files(text)
    if reading is None:
        return None
    error = _str_or_none(_parse_json_payload(text).get("error"))
    return {"ok": error is None, "error": error, "results": [],
            "search": reading}


# The keys of a terminal or execute_code result whose value is a sentence (or a
# traceback) addressed to the model rather than a figure or a flag.
_COMMAND_NOTE_KEYS = ("hint", "warning", "truncation_note", "user_summary",
                      "traceback")


def _read_command_result(text: str) -> Optional[dict]:
    """A terminal or execute_code result for the prompt page: what the command
    printed, under `command`, beside the `{ok, error, results}` every reader
    returns.

    Checked against `_error_json` / `_fatal_error_json` in
    $HERMES_SOURCE/tools/terminal_tool.py (`output`, `exit_code`, `error`, then
    extras) and `_remote_result` / `_error_result` in
    tools/code_execution_tool.py (`status`, `output`, metadata; the error form
    has no `output`). `command` is `{output, error, fields, notes}`: `output`
    the printed text or None, `error` the call's error or None — kept here
    rather than as the reading's `error`, since a timed-out call carries both
    an error and output worth reading — and every other value under its own
    key, the sentences to the model (`_COMMAND_NOTE_KEYS`) as `notes` and the
    rest as `fields`, in payload order. A dict with neither a string `output`
    nor an `error` is not this shape and stays a raw dump."""
    data = _parse_json_payload(text)
    if not isinstance(data, dict):
        return None
    output, error = data.get("output"), _str_or_none(data.get("error"))
    if not isinstance(output, str) and error is None:
        return None
    rest = [(k, v) for k, v in data.items()
            if k not in ("output", "error") and v is not None]
    return {"ok": error is None, "error": None, "results": [],
            "command": {
                "output": output if isinstance(output, str) and output else None,
                "error": error,
                "fields": [{"key": k, "value": _field_text(v)}
                           for k, v in rest if k not in _COMMAND_NOTE_KEYS],
                "notes": [{"key": k, "value": _field_text(v)}
                          for k, v in rest if k in _COMMAND_NOTE_KEYS]}}


def _session_messages(entry: dict) -> list:
    """The messages a session_search result carries, in order: the opening
    bookend, the window around the match, the closing bookend. Dicts only."""
    out = []
    for key in ("bookend_start", "messages", "bookend_end"):
        value = entry.get(key)
        if isinstance(value, list):
            out.extend(m for m in value if isinstance(m, dict))
    return out


def _session_match_us(entry: dict) -> Optional[int]:
    """The matched message's timestamp in µs, from among the messages a
    session_search result carries, or None. hermes stamps a message with
    epoch seconds as a float."""
    target = entry.get("match_message_id")
    if target is None:
        return None
    for message in _session_messages(entry):
        if message.get("id") == target:
            ts = message.get("timestamp")
            if isinstance(ts, (int, float)) and not isinstance(ts, bool):
                return int(ts * 1_000_000)
    return None


def _session_transcript(entry: dict) -> Optional[str]:
    """The messages a session_search result carries, as markdown: one
    heading per message — its role and id — over its content, with a gap
    marked where the bookends and the window are not contiguous. A message
    hermes cut short says so, and a tool-call-only message names its calls.
    None when the result carries no messages."""
    parts = []
    previous = None
    for message in _session_messages(entry):
        mid = message.get("id")
        if (isinstance(previous, int) and isinstance(mid, int)
                and mid > previous + 1):
            parts.append("*…*")
        previous = mid if isinstance(mid, int) else previous
        role = _str_or_none(message.get("role")) or "message"
        head = f"**{role}** · msg {mid}" if mid is not None else f"**{role}**"
        if mid is not None and mid == entry.get("match_message_id"):
            head += " · *match*"
        body = message.get("content")
        lines = [head]
        if isinstance(body, str) and body:
            lines.append(body)
        calls = [c.get("function", {}).get("name")
                 for c in message.get("tool_calls") or ()
                 if isinstance(c, dict) and isinstance(c.get("function"), dict)]
        calls = [c for c in calls if isinstance(c, str) and c]
        if calls:
            lines.append("tool calls: " + ", ".join(f"`{c}`" for c in calls))
        if message.get("content_truncated") is True:
            total = message.get("original_content_chars")
            lines.append(f"*(cut short by hermes, of {total} chars)*"
                         if isinstance(total, int) else "*(cut short by hermes)*")
        parts.append("\n\n".join(lines))
    return "\n\n---\n\n".join(parts) if parts else None


def _read_session_search_result(text: str) -> Optional[dict]:
    """A discover-mode session_search result for the prompt page: one row per
    session returned — its title, hermes' snippet, its facts, and the
    messages the model was given from it as `content` — with the counts as
    the whole result's facts. Checked against `_discover` in
    $HERMES_SOURCE/tools/session_search_tool.py. Any other mode, or a dict
    without a `results` list, stays a raw dump; an error reads as one."""
    data = _parse_json_payload(text)
    if not isinstance(data, dict):
        return None
    error = _str_or_none(data.get("error"))
    if error is not None and data.get("success") is False:
        return {"ok": False, "error": error, "results": []}
    entries = data.get("results")
    if data.get("mode") != "discover" or not isinstance(entries, list):
        return None
    fields = [{"key": k, "value": _field_text(data[k])}
              for k in ("count", "sessions_searched", "detail")
              if data.get(k) is not None]
    rows = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        facts = [{"key": k, "value": _field_text(entry[k])}
                 for k in ("session_id", "when", "source", "model",
                           "matched_role", "match_message_id", "detail",
                           "messages_before", "messages_after")
                 if entry.get(k) not in (None, "")]
        rows.append({"title": _str_or_none(entry.get("title"))
                     or _str_or_none(entry.get("session_id")),
                     "description": _str_or_none(entry.get("snippet")),
                     "fields": facts,
                     "content": _session_transcript(entry)})
    return {"ok": True, "error": None, "fields": fields, "results": rows}


# This tab's readings of hermes' own tools' results. Another system's tool is
# read by whoever owns it, contributed as `RESULT_READERS` beside its specs
# and merged over this table (ADR 26).
_PROCESS_NOTE_KEYS = ("timeout_note", "note")


def _read_process_result(text: str) -> Optional[dict]:
    """A process_manage result for the prompt page, in the same command
    reading a terminal result gets. poll names its output `output_preview`,
    read here as the output; `timeout_note` and `note` are hermes' sentences
    to the model, so they sit with the notes. A `list` result (`processes`)
    has no output and stays a raw dump."""
    data = _parse_json_payload(text)
    if not isinstance(data, dict):
        return None
    if "output" not in data and isinstance(data.get("output_preview"), str):
        data = {("output" if k == "output_preview" else k): v
                for k, v in data.items()}
    reading = _read_command_result(json.dumps(data))
    if reading is None:
        return None
    command = reading["command"]
    moved = [f for f in command["fields"] if f["key"] in _PROCESS_NOTE_KEYS]
    command["fields"] = [f for f in command["fields"] if f not in moved]
    command["notes"] = moved + command["notes"]
    return reading


RESULT_READERS = {"execute_code": _read_command_result,
                  "process_manage": _read_process_result,
                  "terminal": _read_command_result,
                  "search_files": _read_search_files_result,
                  "session_search": _read_session_search_result,
                  "web_search": _read_web_search_result,
                  "web_extract": _read_web_extract_result}


def read_tool_result(name: Optional[str], text: Any,
                     readers: Optional[dict] = None) -> Optional[dict]:
    """A structured reading of a tool result for the prompt page, or None to
    leave it a raw dump.

    `name` is the tool the result answers, `text` its wire body, `readers`
    the table to read it by (this tab's `RESULT_READERS` when not given). A
    reader must never break the page, so a raising one, or one returning
    something other than a dict, is treated as no reading (principle 1,
    degrade per component)."""
    reader = (RESULT_READERS if readers is None else readers).get(name or "")
    if reader is None or not isinstance(text, str):
        return None
    try:
        reading = reader(text)
    except Exception:  # noqa: BLE001 - a reader may come from outside this tree
        return None
    if not isinstance(reading, dict):
        return None
    # Envelope detection is hermes' framing, not the tool's, so it is done
    # here (generic) rather than in each reader: the formatted view keeps the
    # untrusted notice the raw view carries in the wrapper itself.
    return {**reading, "untrusted_notice": _untrusted_notice(text)}


def apply_result_readings(value: Any, readers: Optional[dict] = None) -> Any:
    """A request's sections with each tool result's reading added as
    `result`, by the `tool` its call stamped on it (`_message_sections`) and
    the `readers` given — the merged table, contributed readers included.
    Anything that is not a list of sections comes back as it was."""
    if not isinstance(value, list):
        return value
    out = []
    for section in value:
        if isinstance(section, dict) and section.get("tool"):
            reading = read_tool_result(section["tool"], section.get("text"),
                                       readers)
            if reading is not None:
                section = {**section, "result": reading}
        out.append(section)
    return out


def _str_or_none(value: Any) -> Optional[str]:
    """A non-empty string as itself, anything else as None — so a row field the
    payload left absent or gave the wrong type simply does not draw."""
    return value if isinstance(value, str) and value else None


def _message_body(message: dict) -> str:
    """One request message as text, whatever kind of message it is.

    The relay's annotator — not hermes, so there is no tool signature to
    check this against (design principle 3) — writes five kinds of message
    into one list, and only two of them use `content`:

        user / assistant   content: str
        tool_call          name, arguments, call_id  (content: None)
        tool_result        output, call_id           (content: None)
        provider_native    kind, provider, value     (content: None)

    So this reads the shape in front of it rather than one key: a string
    body where there is one, a fenced dump where the body is structured, and
    a fenced dump of the whole message where it is something this has never
    seen. Nothing is dropped for being unrecognized — the point of the page
    it feeds is that it holds everything.
    """
    for key in ("content", "output", "text", "value"):
        value = message.get(key)
        if isinstance(value, str) and value.strip():
            return value
    if isinstance(message.get("arguments"), str):
        return _fence(message["arguments"], "json")
    rest = {k: v for k, v in message.items() if k != "role"}
    if not rest:
        return ""
    if len(rest) == 1:
        only = next(iter(rest.values()))
        if isinstance(only, str):
            return only
    return _fence(json.dumps(rest, indent=2, default=str), "json")


def read_call_arguments(message: dict) -> Optional[list]:
    """A tool call's arguments as `[{key, value}]`, in the order the model
    wrote them, or None when they are not an object this can read.

    The relay's annotator writes `arguments` as the JSON string the model
    produced on the openai route and as an object on others; both are read,
    and nothing about the tool is assumed — this reads the call's shape, not
    any tool's (design principle 3). `value` is the parsed value itself; the
    page decides how each one shows (fulltext.py `_call_for_render`)."""
    arguments = message.get("arguments")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return None
    if not isinstance(arguments, dict):
        return None
    return [{"key": str(k), "value": v} for k, v in arguments.items()]


def _message_label(message: dict) -> str:
    """`tool_call · read_file` — the role, and what names the message within
    it. A call and its result are otherwise two identical labels with the
    interesting part inside the fence.

    A label, not a heading: it is rendered as page furniture beside the
    message rather than written into the message's own markdown. Written in,
    it was one more `##` among the dozen a system prompt already has, and a
    reader had no way to tell this app's words from the model's.
    """
    role = message.get("role")
    role = role if isinstance(role, str) and role else "(no role)"
    for key in ("name", "kind"):
        value = message.get(key)
        if isinstance(value, str) and value:
            return f"{role} · {value}"
    return role


def _tool_call_ids(messages: list) -> set:
    """The `call_id` of every `tool_call` in a request.

    Pairing only. The labels say nothing about which call a result answers —
    `tool_result` is the whole label — because the layout says it: the
    result is drawn inside its call's card. A label repeating what the box
    around it already shows is one more thing to read and to keep true.
    """
    return {m.get("call_id") for m in messages
            if isinstance(m, dict) and m.get("role") == "tool_call"
            and isinstance(m.get("call_id"), str) and m.get("call_id")}


def _dispatched_tool(call: dict) -> Optional[str]:
    """The tool a `tool_call` message ran, by the name its result answers to.

    A deferred tool is called through hermes' `tool_call` bridge, `{"calls":
    [{"name", "arguments"}]}`. One entry dispatches that tool alone and its
    result comes back verbatim, so the result is read as that tool's
    (`resolve_underlying_call` in $HERMES_SOURCE/tools/tool_search.py). A
    batch, or anything unparseable, stays `tool_call`."""
    name = call.get("name")
    if name != "tool_call":
        return name
    args = call.get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return name
    calls = args.get("calls") if isinstance(args, dict) else None
    if isinstance(calls, list) and len(calls) == 1 \
            and isinstance(calls[0], dict):
        inner = calls[0].get("name")
        if isinstance(inner, str) and inner:
            return inner
    return name


def _message_sections(messages: list) -> list:
    """A request's messages as sections, with each result under its call.

    **This is not the wire order, and the page says so** (the `prompt`
    Full's `note`, design principle 2). The wire sends every call of a turn
    and then every result — 957 of 957 such requests in the log are blocked
    that way, never interleaved — so five results arrive as five boxes with
    nothing tying them to the five calls above them. `call_id` pairs them
    exactly: 26,944 results in the log, none of them orphaned.

    A result whose `call_id` matches no call in this request stays exactly
    where it arrived. It has never happened here, but inventing a position
    for one would be the reordering doing harm rather than good, and a
    reader who sees an ungrouped result should be able to trust that it
    really was unpaired.
    """
    calls = _tool_call_ids(messages)
    results = {}
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "tool_result":
            continue
        call_id = message.get("call_id")
        if call_id in calls:
            results.setdefault(call_id, []).append(message)

    def section(message, **flags):
        if not isinstance(message, dict):
            out = {"label": "(unreadable)",
                   "text": _fence(json.dumps(message, indent=2, default=str),
                                  "json")}
        else:
            out = {"label": _message_label(message),
                   "text": _message_body(message)}
        out.update(flags)
        return out

    sections = []
    for message in messages:
        if (isinstance(message, dict)
                and message.get("role") == "tool_result"
                and message.get("call_id") in calls):
            continue            # emitted under its call, below
        owned = (results.get(message.get("call_id"), ())
                 if isinstance(message, dict)
                 and message.get("role") == "tool_call" else ())
        # `nests` and `nested` are two halves of one fact, and both are
        # needed: the pair is drawn as a single card, so the call has to
        # know to run into what follows it and not only the result to know
        # it is inside something.
        # `call_id` rides a call's section once its result is paired under it,
        # so a turn-level pass can find where a tool's result was fed back —
        # the anchor a link from the tool's own span jumps to
        # (`resolve_tool_result_links`). The call, not the result, is the
        # target: the reader lands on what was asked with the answer below it.
        call_id = message.get("call_id") if isinstance(message, dict) else None
        flags = {"nests": True, "call_id": call_id} if owned else {}
        # A call's arguments, read for the page's formatted tab beside the
        # wire JSON (`read_call_arguments`); None leaves the JSON alone.
        arguments = read_call_arguments(message) \
            if isinstance(message, dict) and message.get("role") == "tool_call" \
            else None
        if arguments is not None:
            flags["call"] = arguments
        sections.append(section(message, **flags))
        # The call names the tool; its result carries only a call_id, so the
        # call's name is stamped on the result's section here, where the pair
        # is already in hand, as `tool`. The page reads the result by it
        # (`apply_result_readings`) with the result readers it was given.
        name = _dispatched_tool(message) if isinstance(message, dict) else None
        for result in owned:
            flags = {"nested": True}
            if isinstance(name, str) and name:
                flags["tool"] = name
            sections.append(section(result, **flags))
    return sections


def _tool_facts(tool: dict) -> tuple:
    """`(name, description, parameters, flags)` for one tool schema.

    The relay's annotator writes the openai function shape — `{type:
    "function", function: {name, description, parameters, strict}}` — but this
    is not a hermes tool signature to check against (design principle 3), and
    another provider route names the same facts differently (anthropic puts
    them at the top level, with the schema under `input_schema`). So this
    reaches for each in the places it is known to sit and reports what it
    found; a tool matching neither shape comes back with no name, description
    or parameters and is shown as its raw schema rather than dropped.

    `flags` are the tool-level attributes beside those — `type` (the wire
    envelope, ordinarily `function`) and `strict` (whether the model must
    match the schema exactly) — each a `{label, value}`, and a `title` where
    the attribute is worth explaining. A flag absent from the schema is absent
    from the list rather than guessed.
    """
    fn = tool.get("function")
    holder = fn if isinstance(fn, dict) else tool
    name = holder.get("name")
    description = holder.get("description")
    parameters = holder.get("parameters")
    if not isinstance(parameters, dict):
        parameters = holder.get("input_schema")
    flags = []
    ttype = tool.get("type")
    if isinstance(ttype, str) and ttype:
        flags.append({
            "label": "type", "value": ttype,
            "title": (
                "The kind of tool. hermes runs its own tools, so it declares "
                "them all as `function` (a name and a JSON-schema signature it "
                "calls itself). The API's type space is wider — provider-hosted "
                "tools like web_search, file_search, code_interpreter or "
                "computer_use carry other types and shapes — so this is shown "
                "rather than assumed.")})
    strict = holder.get("strict")
    if isinstance(strict, bool):
        flags.append({
            "label": "strict", "value": "yes" if strict else "no",
            "title": (
                "OpenAI structured-outputs flag. On: the provider constrains "
                "the model's arguments to match this schema exactly while "
                "decoding — every required field present, no unlisted keys, "
                "types and enums obeyed — rather than only supplying the "
                "schema and trusting the model to follow it; it needs a closed "
                "schema (additionalProperties false). Off or absent: the "
                "schema is advisory and the caller must validate.")})
    return (name if isinstance(name, str) and name else None,
            description if isinstance(description, str) and description
            else None,
            parameters if isinstance(parameters, dict) else None,
            flags)


def _param_type(prop: dict) -> str:
    """A JSON-schema property's type, as a short phrase for a reader.

    `{type: "string"}` → `string`; an array says what it holds
    (`string[]`); a property given by `enum` or `anyOf`/`oneOf` rather than a
    plain `type` is named as that instead of coming back blank. This is a
    reading for the eye — the raw view carries the schema in full — so it
    stays one line and does not recurse into nested objects.
    """
    kind = prop.get("type")
    if isinstance(kind, list):                       # e.g. ["string", "null"]
        kind = "|".join(str(k) for k in kind)
    if kind == "array":
        items = prop.get("items")
        inner = _param_type(items) if isinstance(items, dict) else ""
        return f"{inner}[]" if inner else "array"
    if kind:
        return str(kind)
    if isinstance(prop.get("enum"), list):
        return "enum"
    for combinator in ("anyOf", "oneOf", "allOf"):
        if isinstance(prop.get(combinator), list):
            return combinator.lower()
    return ""


def _enum_values(prop: dict) -> list:
    """The allowed values of a parameter, if it is constrained to a set.

    The `enum` sits on the property for a scalar (`action`) and on the items
    for an array of a fixed set. Values are stringified for display — most are
    strings already; a non-string one is shown as its JSON so it reads as the
    literal it is.
    """
    enum = prop.get("enum")
    if not isinstance(enum, list):
        items = prop.get("items")
        if isinstance(items, dict) and isinstance(items.get("enum"), list):
            enum = items["enum"]
    if not isinstance(enum, list):
        return []
    return [v if isinstance(v, str)
            else json.dumps(v, ensure_ascii=False, default=str) for v in enum]


# How many levels of parameters the reading shows — the top-level parameters
# are level 1, an object's own fields level 2, and so on. Beyond this the raw
# schema is left to say the rest. Headroom over what the tools actually reach
# (no hermes tool nests past two): deep enough that the eye rarely meets the
# raw tab for structure, shallow enough that a pathological or self-referential
# schema cannot walk forever.
_MAX_PARAM_DEPTH = 4


def _tool_params(parameters: Optional[dict], _depth: int = 1) -> list:
    """A tool's parameters broken out of its schema, one row each.

    `parameters` is a JSON schema of the call's arguments — an object whose
    `properties` are the parameters and whose `required` names the ones that
    must be given. This turns that into rows so the page can list them instead
    of printing the schema as a block of JSON. Each row carries `name`, `type`,
    `required` and `description`, plus the two facts most often wanted next:
    `enum` (the allowed values, when the parameter is a fixed set) and
    `default`.

    It also follows nesting: an object parameter's own properties, or the
    fields of the objects in an array parameter, are read out as `children` —
    the same rows again — so a shape like delegate_task's array-of-tasks shows
    its `goal`/`context`/… fields rather than collapsing to `object[]`. It
    follows this down to `_MAX_PARAM_DEPTH` levels; beyond that, and for the
    long tail of JSON-schema constraints (`minItems`, `pattern`, `format`, …),
    the raw schema is left to say the rest — this is a reading for the eye, not
    a second copy of the schema. Order is the schema's own (`properties` key
    order is what the producer wrote). A schema this cannot read as that shape
    yields no rows, and the tool falls back to showing its raw schema.
    """
    if not isinstance(parameters, dict):
        return []
    properties = parameters.get("properties")
    if not isinstance(properties, dict):
        return []
    required = parameters.get("required")
    required = set(required) if isinstance(required, list) else set()
    rows = []
    for name, prop in properties.items():
        prop = prop if isinstance(prop, dict) else {}
        description = prop.get("description")
        # Nested fields: an object's own properties, or the object `items` of
        # an array. Followed to _MAX_PARAM_DEPTH; the raw schema holds the rest.
        children = []
        if _depth < _MAX_PARAM_DEPTH:
            nested = prop
            if prop.get("type") == "array" and isinstance(prop.get("items"), dict):
                nested = prop["items"]
            if isinstance(nested.get("properties"), dict):
                children = _tool_params(nested, _depth + 1)
        rows.append({
            "name": str(name),
            "type": _param_type(prop),
            "required": name in required,
            "description": (description if isinstance(description, str)
                            and description else None),
            "enum": _enum_values(prop),
            "default": (json.dumps(prop["default"], ensure_ascii=False,
                                   default=str) if "default" in prop else None),
            "children": children,
        })
    return rows


def _tools_sections(request: dict) -> list:
    """The tools this call was offered, as a trailing `tools` band.

    `tools` sits beside `messages` in `annotated_request`: the function
    schemas the model could call this turn, the other half of what it was
    sent, so it belongs on this page as much as the conversation does. It
    trails the messages rather than leading them — it is standing reference
    the whole call could reach, not a step in the exchange, so a reader
    following the conversation meets it last.

    A `divider` heads the band, carrying the count and the
    `tool_choice`/`parallel_tool_calls` settings — this app's reading *of* the
    tools, so out of any box (design principle 2) — and opens the group box
    the tools are drawn inside (`grouped`), subordinate to it rather than
    first-class beside the messages. Each tool names itself in its label and
    carries two tabs: a formatted reading of its whole definition — its
    description (`summary`), its tool-level flags (`facts`) and its parameters
    broken out one row each (`params`), shown by default — and the raw schema
    (`text`). So the reading is there for the eye and the verbatim wire is one
    tab away and untouched, with no page-wide switch needed.

    A tool whose shape this does not recognise keeps its place with its whole
    schema and no description or parameter rows — degraded, not dropped
    (design principle 1).
    """
    tools = request.get("tools")
    if not isinstance(tools, list) or not tools:
        return []
    bits = [f"{len(tools)} available"]
    choice = request.get("tool_choice")
    if choice is not None:
        bits.append("tool_choice=" + (choice if isinstance(choice, str)
                    else json.dumps(choice, ensure_ascii=False, default=str)))
    parallel = request.get("parallel_tool_calls")
    if isinstance(parallel, bool):
        bits.append("parallel_tool_calls=" + ("yes" if parallel else "no"))
    sections = [{"label": "tools", "text": "", "divider": True,
                 "summary": " · ".join(bits)}]
    for tool in tools:
        schema = _fence(json.dumps(tool, indent=2, ensure_ascii=False,
                                   default=str), "json")
        name, description, parameters, flags = (
            _tool_facts(tool) if isinstance(tool, dict)
            else (None, None, None, []))
        sections.append({"label": name or "(tool)", "text": schema,
                         "summary": description, "facts": flags,
                         "params": _tool_params(parameters), "grouped": True})
    return sections


def tool_describe_definitions(end_data: Any) -> list:
    """The tool definitions a `tool_describe` call handed back, in order.

    `tool_describe` is hermes' lazy-tool lookup: the model asks for the full
    schema of one or more tools before it calls them. The definitions come
    back in the end payload's `tools`, keyed by tool name — but that payload
    is opaque per the ATOF spec and reaches this app as a JSON *string* on the
    nemo-relay route, so it is parsed here rather than read as a dict, and a
    shape that is not the expected one yields nothing rather than raising.

    Each entry is `{name, description, parameters}` — the name is the key the
    definition sat under (it is not repeated inside), the other two are the
    tool's own, either absent when the schema did not carry them. `parameters`
    is a JSON schema, left as-is for `_tool_params` to break out.
    """
    data = _as_dict(end_data)
    if data is None:
        return []
    tools = data.get("tools")
    if not isinstance(tools, dict):
        return []
    out = []
    for name, defn in tools.items():
        if not isinstance(name, str) or not name:
            continue
        defn = defn if isinstance(defn, dict) else {}
        description = defn.get("description")
        parameters = defn.get("parameters")
        out.append({
            "name": name,
            "description": (description if isinstance(description, str)
                            and description else None),
            "parameters": parameters if isinstance(parameters, dict) else None,
            "definition": defn,
        })
    return out


def tool_describe_sections(end_data: Any) -> list:
    """A `tool_describe` call's returned schemas as a `tools` band.

    The same shape `_tools_sections` builds for a request's own tool menu, so
    the Full page draws each returned tool the same way: a formatted reading —
    its description (`summary`) and its parameters broken out (`params`) —
    beside its raw schema (`text`), with a `divider` heading the group. The
    returned shape carries no tool-level envelope (`type`/`strict`), so there
    are no `facts` — the definition is `{description, parameters}` under the
    tool's name, not the openai/anthropic wire tool that `_tool_facts` reads.

    A definition this cannot read parameters from keeps its place with its
    whole schema and no parameter rows — degraded, not dropped (design
    principle 1), exactly as an unfamiliar tool does in the request band.
    """
    definitions = tool_describe_definitions(end_data)
    if not definitions:
        return []
    sections = [{"label": "tools", "text": "", "divider": True,
                 "summary": f"{len(definitions)} returned"}]
    for defn in definitions:
        schema = _fence(json.dumps(defn["definition"], indent=2,
                                   ensure_ascii=False, default=str), "json")
        sections.append({"label": defn["name"], "text": schema,
                         "summary": defn["description"], "facts": [],
                         "params": _tool_params(defn["parameters"]),
                         "grouped": True})
    return sections


def request_sections_from_profile(category_profile: Any) -> Optional[list]:
    """A whole llm request as `[{label, text}]` — one entry per message.

    The *split* is this app's (design principle 2, derived data says so on
    screen); every `text` is the wire content untouched. Keeping them apart
    is the whole point of the shape: the page draws each label as its own
    chrome, so nothing this app wrote can be mistaken for something the model
    was sent.

    The *order* is this app's too, in one respect: a tool result is moved to
    sit under the call it answers — see `_message_sections`.

    `instructions` leads — the system prompt on the openai_responses path,
    which sits beside `messages` rather than inside it — then the messages,
    then the tool menu when the request carries one (see `_tools_sections`),
    which trails as the reference it is rather than a step in the exchange.
    """
    if not isinstance(category_profile, dict):
        return None
    request = category_profile.get("annotated_request")
    if not isinstance(request, dict):
        return None
    sections = []
    instructions = request.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        sections.append({"label": "instructions", "text": instructions})
    messages = request.get("messages")
    if isinstance(messages, list):
        sections.extend(_message_sections(messages))
    sections.extend(_tools_sections(request))
    return sections or None


def request_prompt_from_profile(category_profile: Any) -> Optional[str]:
    """Reconstruct a turn's prompt from an llm call's request payload.

    See `Span.request_prompt`, whose docstring is the record of what this
    reconstruction is and is not. Module-level because the index runs it at
    index time, on a payload it then leaves in the log (ADR 11) — the value
    has to be derived the same way from either side.
    """
    if not isinstance(category_profile, dict):
        return None
    request = category_profile.get("annotated_request")
    if not isinstance(request, dict):
        return None
    messages = request.get("messages")
    if not isinstance(messages, list):
        return None
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = _message_text(message.get("content"))
        if content:
            return _unwrap_prompt(content)
    return None


def _message_text(content: Any) -> Optional[str]:
    """A wire message's text: the string itself, or its text parts joined.

    A message's content is either a string or a list of typed parts; only
    the text parts carry the prompt, so an image or file part adds nothing.
    """
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    texts = [part.get("text") for part in content
             if isinstance(part, dict)
             and part.get("type") in ("text", "input_text")
             and isinstance(part.get("text"), str)]
    return "".join(texts)


def user_message_from_data(data: Any) -> Optional[str]:
    """The prompt from a turn-start mark's payload.

    Public because the index projects this value out of a payload it is
    about to leave in the log, and must reach it the same way (ADR 11).
    """
    data = _as_dict(data)
    if data is not None:
        value = data.get("user_message")
        if isinstance(value, str) and value:
            return value
    return None


def _mark_user_message(mark: AtofEvent) -> Optional[str]:
    """The prompt a turn-start mark named, from wherever it survives.

    A turn mark's payload averages 570 KB — it repeats the conversation —
    and this short field is all assembly wants from it, so the index keeps
    the field and leaves the payload in the log (ADR 11).
    """
    return mark.projected("user_message") or user_message_from_data(mark.data)
