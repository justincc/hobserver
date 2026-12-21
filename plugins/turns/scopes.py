"""What this app's known scopes show, scope by scope (ADR 7).

The vocabulary is in `scope_spec`; this file is only the data. Each entry is
keyed by the hermes tool's own scope name, checked against the tool's
signature in the hermes source rather than against shapes seen in the log —
`$HERMES_SOURCE/tools/`, and `$HERMES_SOURCE/plugins/memory/mem0/` for the
mem0 tools. `$HERMES_SOURCE` is wherever hermes-agent is checked out; it is
notation for a reader, not a variable anything here resolves, and it is not
`$HERMES_HOME` (that is hermes' config directory, which this app does read).

A scope with no entry here renders its payload through the generic fallback.
That is the right destination for a tool this app has never heard of, and a
spec module named in `hobserver.toml` can override or extend this table
without forking — see docs/design/design-principles.md.

Specs are alphabetical, and so is the SCOPES table at the foot, so a scope can
be looked up rather than hunted for. Nothing depends on the order — a spec is
reached by key — so where two belong together, adjacency wins over the
alphabet and the exception is marked.

`docs/design/span-rendering.md` narrates what each of these shows and why.
"""

from dataclasses import replace

from scope_spec import (Alt, Diff, Each, Field, Full, Items, Link,
                                        Row, Scope, const, first, item, joined,
                                        mapped, payload, payload_end)


def _view_skill_label(_name):
    """The 'view skill' link's text is fixed; the source it reads
    (`skill_name`) is only there to gate it — a skill scope that names no skill
    resolves to nothing and gets no link (ADR 22). The leading ↗ marks it as a
    link to another page, the same glyph every such link across the tab wears."""
    return "↗ view skill"


def tilde(path):
    """Collapse this host's home-dir prefix to ~ for display. Shared with the
    template filter of the same name — a spec transforms the text while the
    title attribute keeps the path in full."""
    import os

    home = os.path.expanduser("~")
    if path and home != "~":
        if path == home or path.startswith(home + os.sep):
            return "~" + path[len(home):]
    return path


# A detail-only link to this tool call's result in the prompt it was fed into,
# shared by the tools whose result is worth jumping to (execute_code,
# search_files, terminal, web_extract, web_search). It lands on the tool_call
# the result is drawn under, so the call's arguments are in view above it. `result_prompt_uuid`/`result_prompt_anchor` are
# stamped on the span by
# `resolve_tool_result_links` (a tool result lives on a *later* llm span's
# prompt, not this one), so this is a plain declarative Link over two span
# values. It draws only once the target exists: with no consuming prompt yet the
# uuid is absent, `url_for` cannot build the route, and `spec_link` drops the
# row (detail-only, so it never crowds the summary line). The ↗ marks it as a
# link to another page, like every such link across the tab.
_RESULT_IN_PROMPT = Link(
    endpoint="turns.span_full",
    params={"span_uuid": "result_prompt_uuid", "key": const("prompt"),
            "_anchor": "result_prompt_anchor"},
    text=const("↗ view results"),
    title=const("Jump to this call's results where they were fed back to the "
                "model, in the full prompt of the next llm call."),
    layer="detail", new_tab=True)

# The same link worded for tools whose result is the output of what they ran
# (execute_code, process_manage, terminal).
_OUTPUT_IN_PROMPT = replace(
    _RESULT_IN_PROMPT, text=const("↗ view output"),
    title=const("Jump to this call's output where it was fed back to the "
                "model, in the full prompt of the next llm call."))


DELEGATE_TASK = Scope(rows=[
    Row([Field(first("delegate_goals"), clip="wide",
               title=joined("delegate_goals"), more="delegate_tasks")],
        layer="summary"),
    Each("delegate_tasks", [
        Row([Field(item("goal"), clip="wide-wrap")],
            layer="detail", cls="task-goal"),
        Row([Field(item("context"), clip="wide-wrap")],
            layer="detail", cls="ctx"),
    ]),
])

EXECUTE_CODE = Scope(rows=[
    Row([Field("code_first_line", font="mono", title="code")],
        layer="summary"),
    Row([Field("code", font="mono", clip="wrap")], layer="detail"),
    _OUTPUT_IN_PROMPT,
])

# read_file and write_file are the file tools carrying a plain path; the other
# two, patch and search_files, have specs of their own. Checked against the
# tool names registered in $HERMES_SOURCE/tools/file_tools.py.
FILE_PATH = Scope(rows=[
    Row([Field("path", clip="tail", transform=tilde)]),
])

# What each key of a manage_connections span's detail rows is, on hover.
# Checked against $HERMES_SOURCE/tools/connectors/.
_CONNECTION_KEYS = {
    "action": "What the call asked for. status and display only look; "
              "connect, reconnect and rename act on hosted app accounts; "
              "install, enable, disable, remove and authorize act on MCP "
              "servers.",
    "query": "Status filter: only connections whose name contains this text. "
             "For MCP servers, the transport is searched too.",
    "kind": "Status filter: which connections to check — hosted app accounts "
            "(hosted), MCP servers (mcp) or both (all).",
    "state": "Status filter: only connections in this state.",
    "target": "A hosted app or MCP server the call named, with the URL or "
              "command when it is an MCP install.",
    "hosted_available": "Whether this session can use hosted connectors: app "
                        "accounts such as Gmail, connected through Nous "
                        "Portal. hermes sends this only when it is false. It "
                        "says nothing about MCP servers.",
    "mcp_servers": "The MCP servers in hermes' own config that match the "
                   "filters, as the result gives them. Empty means none "
                   "matched, not that none are configured.",
    "connection": "A hosted app account, or a target the action worked on, "
                  "with the state it is in after the call.",
    "detail": "What hermes said about the connection above: an error, or "
              "where it has got to.",
    "hosted error": "Why hosted connectors could not be listed "
                    "(hosted_error). The MCP servers were still checked.",
    "note to model": "What hermes told the model to do next: the result's "
                     "note, notice or hint.",
}


def _connection_key(name, col=True):
    """The `Field` arguments for one of those keys, in the key column or,
    on the summary line, straight before its value."""
    return {"label": name, "label_title": _CONNECTION_KEYS[name],
            **({"key_col": True} if col else {"label_deco": "key"})}


# Hosted app accounts and MCP servers, inspected or changed. The summary says
# what was done to what and how it came out. Detail gives each argument a row,
# with what an install would run or contact, then what came back: a status'
# `hosted_available` and `mcp_servers` as the payload has them, each other
# connection returned, and hermes' note to the model.
MANAGE_CONNECTIONS = Scope(rows=[
    Row([Field("connection_action", deco="action",
               **_connection_key("action", col=False)),
         Field(first(mapped("connection_targets", "name")), font="mono",
               title=joined(mapped("connection_targets", "name")),
               more="connection_targets"),
         *(Field(payload(key), **_connection_key(key, col=False))
           for key in ("query", "kind", "state")),
         Field("connection_outcome", deco="cat", sep_if="connection_outcome")],
        layer="summary"),
    Row([Field("connection_action", deco="action", **_connection_key("action")),
         Field("connection_change", deco="cat")], layer="detail"),
    *(Row([Field(payload(key), **_connection_key(key))], layer="detail")
      for key in ("query", "kind", "state")),
    Each("connection_targets", [
        Row([Field(item("name"), font="mono", **_connection_key("target")),
             Field(item("runs"), font="mono", clip="wrap", sep_if=item("runs")),
             Field(item("env_keys"), deco="cat", prefix="asks for ",
                   sep_if=item("env_keys"),
                   title=const("Secrets the user is asked to enter; the "
                               "values are not in the call."))],
            layer="detail"),
    ]),
    Row([Field("connection_hosted_available", font="mono",
               **_connection_key("hosted_available"))], layer="detail"),
    Row([Field("connection_mcp_servers", font="mono", clip="wide-wrap",
               **_connection_key("mcp_servers"))], layer="detail"),
    Each("connection_rows", [
        Row([Field(item("name"), font="mono", **_connection_key("connection")),
             Field(item("state"), deco="tag"),
             Field(item("facts"), deco="cat")], layer="detail"),
        Row([Field(item("detail"), clip="wide-wrap",
                   **_connection_key("detail"))], layer="detail"),
    ]),
    Row([Field("connection_hosted_error", clip="wide-wrap",
               **_connection_key("hosted error"))], layer="detail"),
    Row([Field("connection_note", clip="wide-wrap",
               **_connection_key("note to model"))], layer="detail"),
    _RESULT_IN_PROMPT,
])

# The in-prompt stores (MEMORY.md / USER.md), not mem0. Most writes are
# entries being shortened to fit the char budget, so a batch reads as the
# list of edits it is. The end payload's stats and current_entries are
# outcome rows and stay with the error row in the template.
#
# The − side is `old_shown`, not the logged `old_text`: the tool matches an
# entry by a fragment of it, so the fragment is what the log holds and the
# whole entry is what a reader is trying to see. `resolve_memory_entries`
# recovers it from a store listing elsewhere in the turn where it can, and
# the `.prov` row below says so — the same shape mem0's recovered text uses,
# for the same reason (design principle 2). Where nothing was recovered the
# − side falls back to the fragment and the note says why.
MEMORY = Scope(rows=[
    Row([Field("memory_action", deco="tag"),
         Field("memory_target", deco="cat", prefix="· ")]),
    Row([Field(first(mapped("memory_ops", "text")), clip="wide",
               title=joined(mapped("memory_ops", "text")),
               more="memory_ops")], layer="summary"),
    # One pass, so each op's label stays with its own − / + pair. A lone op
    # is already named by the mode tag above, hence `when_many`.
    Each("memory_ops", [
        Row([Field(item("action"), deco="action")],
            layer="detail", when_many=True),
        Diff(item("old_shown"), item("content")),
        Row([Field(item("old_entry_note"), deco="plain",
                   title=const(
                       "The log records only the fragment the tool matched "
                       "on, never the entry it resolved to: `old_text` is a "
                       "short unique substring, matched by containment. This "
                       "app recovers the entry by matching that fragment "
                       "against the whole store, which a write rejected for "
                       "the char budget hands back — so it is the entry as "
                       "that listing showed it, not something the tool "
                       "reported having replaced. A listing is only used "
                       "until a write lands, since a successful write says "
                       "what it cost but never what the store now says."))],
            layer="detail", cls="prov"),
    ]),
])

# Two modes: replace edits one path and shows the two sides; patch applies a
# V4A text naming its own files. The Alt is the either/or between them.
PATCH = Scope(rows=[
    Row([Field("patch_mode", deco="tag"),
         Alt([Field("path", clip="tail", transform=tilde),
              Field(first("patch_paths"), clip="tail", transform=tilde,
                    title=joined("patch_paths"), more="patch_paths")])]),
    Diff("patch_old_string", "patch_new_string"),
    Row([Field("patch_text", font="mono", clip="wrap")], layer="detail"),
])

def _path_end(path):
    """The last two components of a path, after `tilde`: `…/src/app` for
    `/home/u/src/app`. Plain text rather than a `tail` clip, so on a crowded
    summary line the cell edge cuts it character by character instead of
    dropping it whole."""
    path = tilde(path)
    parts = path.rstrip("/").split("/")
    return path if len(parts) <= 3 else "…/" + "/".join(parts[-2:])


# A background terminal process, polled, waited on, read or signalled. The
# summary says what was done to which process and how it stood afterwards;
# detail adds the command it is running, the numbers of the call, hermes'
# note to the model (where a clamped wait says so) and the last line printed,
# which opens the whole output tail the call returned.
PROCESS_MANAGE = Scope(rows=[
    Row([Field(payload("action"), deco="action", label="action", key_col=True),
         Field(payload("session_id"), font="mono"),
         Field(payload_end("status"), deco="tag", sep_if=payload_end("status")),
         Field("process_exit"),
         Field("process_still_running", deco="cat")]),
    Row([Field(payload_end("command"), font="mono", clip="wrap",
               label="command", key_col=True)],
        layer="detail"),
    Row([Field("process_asked", deco="cat", label="asked", key_col=True)],
        layer="detail"),
    Row([Field("process_facts", deco="cat", label="process", key_col=True)],
        layer="detail"),
    Row([Field("process_note", clip="wide-wrap", label="note to model", key_col=True)],
        layer="detail"),
    Row([Field(payload("data"), font="mono", clip="wide-wrap", label="data", key_col=True)],
        layer="detail"),
    Row([Field("process_output_last_line", font="mono", clip="wide",
               full="output", title=False, label="last line", key_col=True)],
        layer="detail"),
    _OUTPUT_IN_PROMPT,
], fulls=[
    Full(key="output", source="process_output", render="text",
         title=const("Process output"),
         note=const("The output this call returned, verbatim from its end "
                    "payload: the tail of what the process had printed by "
                    "then, not necessarily all of it.")),
])

# The summary line carries what came back as hermes' own `total_count`, and
# the path shortened to its end (full on hover). Detail mode has the full path,
# the counts, the first hits (spans.py SEARCH_FILES_SHOWN) and the link to the
# whole result in the prompt it was fed into.
SEARCH_FILES = Scope(rows=[
    Row([Field("search_pattern", font="mono")]),
    Row([Field("search_files_total", prefix="total_count ",
               title=const("Results found: hermes' total_count."))],
        layer="summary"),
    Row([Field("file_glob", clip="wide")]),
    Row([Field("path", transform=_path_end)], layer="summary"),
    Row([Field("path", clip="tail", transform=tilde)], layer="detail"),
    Each("search_files_stats", [
        Row([Field([item("label"), item("value")], deco="plain",
                   title=item("tooltip"))], layer="detail"),
    ]),
    Each("search_files_hits", [
        Row([Field(item("path"), clip="tail", transform=tilde),
             Field(item("line"), deco="key"),
             Field(item("count"), deco="key", prefix="count "),
             Field(item("content"), font="mono")],
            layer="detail", cls="search-hit"),
    ]),
    Row([Field("search_files_unshown", deco="omitted")], layer="detail"),
    _RESULT_IN_PROMPT,
])

def _linked(text):
    """Link text wearing the ↗ every link to another page across the tab
    leads with."""
    return "↗ " + text


def _match_in(role):
    """A session_search hit's `matched_role` as where the hit was."""
    return f"match in {role} message"


# Four modes, named by a tag, with the limit and sort the call asked for; the
# per-mode counts the end payload reports sit on detail-only rows, each with
# its own tooltip. A discover search then lists each session it returned: its
# title on a line of its own, linking to that session's turn on this tab
# (`turns.session`, which 404s for a session this log does not hold); when it
# started, where, and whose message the hit was in; and hermes' snippet with
# the hit highlighted.
SESSION_SEARCH = Scope(rows=[
    Row([Field("session_search_mode", deco="tag"),
         Field("session_search_summary", font="mono", clip="wrap"),
         Field(payload("limit"), deco="cat", prefix="limit ",
               sep_if=payload("limit"),
               title=const("The most sessions the call asked for.")),
         Field(payload("sort"), deco="cat", sep_if=payload("sort"),
               title=const("The order the call asked for results in."))]),
    Each("session_search_stats", [
        Row([Field([item("label"), item("value")], deco="plain",
                   title=item("tooltip"))], layer="detail"),
    ]),
    Each("session_search_results", [
        Link(endpoint="turns.session",
             params={"session_id": item("session_id"), "at": item("at_us")},
             text=item("label"), transform=_linked,
             title=const("Open the turn in this session that holds the "
                         "matched message, if this log holds the session."),
             layer="detail", cls="op-head", new_tab=True),
        Row([Field(item("when"), deco="cat"),
             Field(item("source"), deco="cat", sep_if=item("source")),
             Field(item("matched_role"), deco="cat", transform=_match_in,
                   sep_if=item("matched_role"),
                   title=const("Whose message the search matched in."))],
            layer="detail"),
        Row([Field(item("snippet"), clip="wide-wrap",
                   marks=(">>>", "<<<"))],
            layer="detail"),
    ]),
    _RESULT_IN_PROMPT,
])

# skill_view and skill_manage share a shape. The middots are conditional on
# what is beside them, which is why they ride `sep_if` on the following
# field rather than being cells of their own.
SKILL = Scope(rows=[
    # A batch (skill_manage `operations`) shows as action "batch", the skill
    # it wrote to — or the first of several, with the rest counted — and how
    # many writes it made. A lone op, in either shape, fills the scalar
    # fields and none of the batch ones.
    Row([Field("skill_action", deco="action"),
         Field("skill_category", deco="cat"),
         Alt([Field("skill_name", font="mono", sep_if="skill_category"),
              Field(first("skill_batch_names"), font="mono",
                    title=joined("skill_batch_names"),
                    more="skill_batch_names")]),
         Field("skill_file_path", clip="tail", sep_if="skill_name"),
         Field("skill_absorbed_into", font="mono",
               label="→ absorbed into"),
         Field("skill_batch_count", prefix="· ")]),
    # a skill_manage patch replaces text; it never carries a V4A patch the
    # way the file tools' patch scope does, so it renders as a replace pair
    Diff("skill_old_string", "skill_new_string"),
    # One pass per op of a batch, so each op's label stays with its own
    # − / + pair. The skill is named per op only when the batch spans
    # several (`own_name`). `op-head` rules off each op from the one above.
    Each("skill_batch_ops", [
        Row([Field(item("action"), deco="action"),
             Field(item("category"), deco="cat"),
             Field(item("own_name"), font="mono", sep_if=item("category")),
             Field(item("file_path"), clip="tail", sep_if=item("own_name"))],
            layer="detail", cls="op-head"),
        Diff(item("old_string"), item("new_string")),
    ]),
    # To the skill on disk (ADR 22): name and file_path are what the route
    # resolves against the configured roots. Detail-only, like the pair above.
    Link(endpoint="turns.skill",
         params={"name": "skill_name", "path": "skill_file_path",
                 "span": "uuid"},
         text="skill_name", transform=_view_skill_label,
         title=const("Open this skill's SKILL.md and files."),
         layer="detail", new_tab=True),
])

# The filter (if any) and how many came back sit on the summary line; the
# categories and every skill are detail-only, one row each, since an
# unfiltered listing runs to a hundred-odd rows.
SKILLS_LIST = Scope(rows=[
    Row([Field(payload("category"), deco="cat"),
         Field("skills_list_count", sep_if=payload("category"))]),
    Row([Field("skills_list_categories", clip="wide-wrap",
               label="categories")], layer="detail"),
    Each("skills_list_skills", [
        Row([Field(item("name"), font="mono"),
             Field(item("category"), deco="cat", sep_if=item("category")),
             Field(item("description"), clip="wrap",
                   sep_if=item("description"))], layer="detail"),
    ]),
])

# The command runs in monospace and keeps its line breaks in detail mode, so
# a heredoc or a multi-command script stays readable. Its output is reached
# through the shared output link.
TERMINAL = Scope(rows=[
    Row([Field("command", font="mono", clip="wrap"),
         Field("workdir", prefix="in ", transform=tilde)]),
    _OUTPUT_IN_PROMPT,
])

# a todo call without `todos` is a read of the current list and shows nothing
TODO = Scope(rows=[Items("todo_contents")])

# tool_describe is hermes' lazy-tool lookup: the model asks for the full schema
# of one or more tools before it calls them. The summary names what was looked
# up (`names`, from the start payload); the detail gives each returned tool's
# name and description, and the whole returned schema — parameters and all —
# is the `schema` Full, drawn the same formatted-vs-raw way a request's own
# tool menu is (spans.py `tool_describe_sections`). The generic fallback would
# show only the requested names and nothing that came back.
TOOL_DESCRIBE = Scope(rows=[
    Row([Field(first("tool_describe_names"), font="mono", clip="wide",
               title=joined("tool_describe_names"),
               more="tool_describe_names")], layer="summary"),
    Each("tool_describe_tools", [
        Row([Field(item("name"), font="mono", full="schema")], layer="detail"),
        Row([Field(item("description"), clip="wide-wrap")], layer="detail"),
    ]),
], fulls=[
    Full(key="schema", source="tool_describe_schemas", render="sections",
         title=const("Returned schema"),
         note=const("The tool definitions tool_describe handed back, verbatim "
                    "from the call's end payload — one section per tool, its "
                    "description and parameters read out beside the raw "
                    "schema.")),
])

VISION_ANALYZE = Scope(rows=[
    Row([Field("vision_image_url", clip="tail", transform=tilde)]),
    Row([Field("vision_question", font="mono", clip="wrap")], layer="detail"),
])

WEB_EXTRACT = Scope(rows=[
    Items("web_extract_urls"),
    _RESULT_IN_PROMPT,
])

WEB_SEARCH = Scope(rows=[
    Row([Field("search_query", font="mono", clip="wrap")]),
    _RESULT_IN_PROMPT,
])

# --- the one that keeps hand-written Jinja ---------------------------
#
# `render=` is the escape hatch: instead of declaring rows, the scope names a
# macro in one of templates/turns/_scope_*.html that renders it by hand,
# which the turn page dispatches to. Set render or rows, never both. The only names
# that work are the ones that file defines, listed in
# scope_spec.RENDER_MACROS — anything else is rejected at load rather than
# quietly falling through to the payload dump. See `Scope` in scope_spec.py
# for the full contract.
#
# Reach for it only when the vocabulary genuinely cannot say what a scope
# needs. llm is the last one: its token tree runs a separator state machine,
# tracking whether anything precedes a row so one with nothing to its left
# takes no leading dot, and that is not a shape the vocabulary should learn.
#
# ADR 7 shipped three. The two mem0 scopes were the same missing thing twice
# — a link and a published accessor — and ADR 9 put both in the vocabulary
# rather than leaving them privileged for being in this tree. A second
# exception now would mean the same question is worth asking again; a test
# fails when this set changes, so it cannot drift by accident.

# The two full values (ADR 12) are declared here rather than in the macro
# that draws their icons: the route serving the page reads this list, so a
# key exists in both places or in neither.
#
# Both are on the llm scope by *category*, so every model call has them
# whatever it was for — a turn's own prompt, a compaction, a subagent's
# delegated call. That is the point of them: they are the one place hermes'
# background work shows its prompt, since the turn header shows the turn's
# user message and an auxiliary call does not have one.
LLM = Scope(render="llm", fulls=[
    # `prompt` throughout — the key, the URL segment, the heading, and the row
    # whose icon opens it. That is what the word means everywhere else in the
    # payload too (`usage.prompt_tokens`, `api_specific.prompt_cache_key`):
    # the whole of what a call was sent, which is what this page shows. Only
    # the *source* keeps the other word, because `annotated_request` is what
    # the relay called the thing it wrote.
    Full(key="prompt", source="llm_request_messages", render="sections",
         title=const("Prompt"),
         note=const("Every message of this call's annotated_request, then — "
                    "when the call carried one — its tools, grouped below: "
                    "each named, with a Formatted tab (its description, flags "
                    "and parameters broken out one row each) and a Raw tab of "
                    "the schema beside it. The labels are this app's, and so "
                    "is one thing about the order: each tool result is shown "
                    "under the call it answers, where the wire sends all the "
                    "calls and then all the results. The Formatted tab is this "
                    "app's reading of each schema; the Raw tab is the verbatim "
                    "wire.")),
    Full(key="response", source="llm_response_text", render="markdown",
         title=const("Response"),
         note=const("The assistant message from this call's end payload, "
                    "verbatim.")),
])


# An llm span is named for the provider that answered it ("anthropic"), not
# for what it is, so it is the one scope identified by category.
SCOPES_BY_CATEGORY = {"llm": LLM}

# Alphabetical, so a scope is looked up rather than hunted for. Lookup is by
# key, so the order is for readers only.
#
# One exception, marked below: write_file sits out of order beside read_file
# because they are one spec, and splitting the pair would leave each looking
# like a scope of its own. skill_manage/skill_view and the mem0 writes share a
# spec too, but alphabetical order already puts those together.
SCOPES = {
    "delegate_task": DELEGATE_TASK,
    "execute_code": EXECUTE_CODE,
    "manage_connections": MANAGE_CONNECTIONS,
    "memory": MEMORY,
    "patch": PATCH,
    "process_manage": PROCESS_MANAGE,
    "read_file": FILE_PATH,
    "write_file": FILE_PATH,   # out of order: one spec with read_file
    "search_files": SEARCH_FILES,
    "session_search": SESSION_SEARCH,
    "skill_manage": SKILL,
    "skill_view": SKILL,
    "skills_list": SKILLS_LIST,
    "terminal": TERMINAL,
    "todo": TODO,
    "tool_describe": TOOL_DESCRIBE,
    "vision_analyze": VISION_ANALYZE,
    "web_extract": WEB_EXTRACT,
    "web_search": WEB_SEARCH,
    # The hand-written ones, kept apart because what they have in common is
    # that they are not declared here at all. mem0's writes stay in lifecycle
    # order — they are one spec, and add/update/delete reads as the sequence
    # it is.
}
