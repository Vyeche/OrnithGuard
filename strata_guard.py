#!/usr/bin/env python3
"""OrnithGuard: a small proxy between a coding agent (omp, opencode) and a local model server.

Rules and evidence: see README.md and the wiki. Made 2026-12-20.
The agent talks to :8161, and the proxy passes everything on to the model server on :8160. On /v1/chat/completions it:
  1. caps thinking for each request (reasoning_budget_tokens, for servers that read it, such as Strata);
  2. cuts long tool results to their head and tail, and caps the total tool text;
  3. counts identical tool calls and identical errors: a note on the 3rd, the turn ends on the 4th;
  4. stage gates: READ, MODIFY, VERIFY. Asks for a check after 3 edits without one, and asks not to report done
     after a failed check;
  5. life bar (mode "life"): a budget that drains on a wrong path and refills on passing checks, which sets
     how strict 1-4 are; under 15 the turn ends with a short state summary.
It keeps no state of its own: the agent resends the whole history on every request, and every check reads that.
Modes: off (pass through, but still log and compute the life bar), guard (1-4 at fixed settings), life (1-5).
Python standard library only. One JSONL line per request goes to --log.
"""
from __future__ import annotations

import argparse
import sys
import hashlib
import http.client
import http.server
import json
import os
import re
import socketserver
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

# ---------------------------------------------------------------- settings
TRUNC_LIMIT = 8000          # a tool result longer than this (characters) is cut
TRUNC_HEAD = 2500
TRUNC_TAIL = 4000           # more of the tail: errors usually come last
OLD_HEAD, OLD_TAIL = 400, 800   # older results, when the total tool text is over budget
KEEP_RECENT = 3             # the newest tool results never get the harder cut
TOOL_SHARE = 0.40           # total tool text at most this share of the context
CHARS_PER_TOKEN = 3.5

TIERS = [  # (lowest life, name, thinking cap, loop strike limit, hard gate)
    (70, "normal", 4096, 3, False),
    (40, "tight", 2048, 3, False),
    (15, "strict", 2048, 2, True),
]
OUT_OF_LIFE = 15

READ_TOOLS = {"read", "grep", "find", "ls", "glob", "search", "recall", "lsp", "ast_grep", "view", "list"}
MODIFY_TOOLS = {"edit", "write", "multiedit", "apply_patch", "patch", "create", "notebook_edit", "replace"}
VERIFY_DEVICE = re.compile(r"(check|capture|screenshot|look|test|run|render|validate|verify)", re.I)
# a tool that runs code the model hands it (execute_blender_code, run_python, eval_js): what it wrote did run
RUN_CODE_VERB = re.compile(r"(exec|execute|run|evaluate|eval)_")


def runs_code(name):
    """True for a tool name such as execute_blender_code or run_script: a verb, then what it runs at the end of the word."""
    for word in re.findall(r"\w+", name.lower()):
        for what in ("code", "script", "python", "js"):
            if word.endswith(what) and RUN_CODE_VERB.search(word[:-len(what)]):
                return True
    return False


SHELL_TOOL_RE = re.compile(r"(?:^|[;&|\n(]\s*)(mcp__[\w.-]+[^\n;&|]*)")
READ_DEVICE = re.compile(r"(status|inspect|list|info|read|get|tree|search)", re.I)
VERIFY_HEAD = re.compile(       # a check is a command that starts with one of these (after cd/env/timeout/nice/xvfb-run)
    r"^(pytest\b|python3?\s+-m\s+(pytest|unittest|py_compile)\b|python3?\s+[\w./-]+\.py\b|"
    r"npm\s+(run\s+)?(test|build)\b|npx\s+(tsc|eslint|playwright|vitest|jest)\b|"
    r"node\s+(--check\s+)?[\w./-]+\.(m?js|cjs|ts)\b|(deno|bun)\s+(run|test)\b|(deno|bun)\s+[\w./-]+\.(m?js|cjs|tsx?)\b|"
    r"flatpak\s+run\s+(\S+\s+)*org\.godotengine\.godot\b|godot[\w.-]*\b|"
    r"cargo\s+(build|test|check|run)\b|make\b|tsc\b|eslint\b|playwright\b|node\s+--test\b|"
    r"go\s+(test|build|vet|run)\b|dotnet\s+(test|build|run)\b|(mvn|gradlew?)\s+(-\S+\s+)*[\w:-]*(test|build|check|verify)\b|"
    r"(rspec|phpunit|ctest|tox|nox|ruff|mypy|pyright|vitest|jest|mocha)\b|(yarn|pnpm)\s+(run\s+)?(test|build)\b|ruby\s+[\w./-]+\.rb\b|"
    r"(ba)?sh\s+[\w./-]*test[\w./-]*\.sh\b|\$\{?\w*godot\w*\}?|(chromium|chromium-browser|google-chrome|chrome)\b.*--headless|"
    r"blender\b.*\s(-b|--background)\b|curl\b.*\b(localhost|127\.0\.0\.1))",
    re.I)
CMD_PREFIX = re.compile(r"^((\w+=\S*|env|nice(\s+-n\s*-?\d+)?|timeout(\s+-\w+(\s+\d+\S*)?)*\s+\d+\S*|"
                        r"xvfb-run(\s+-\S+)*|exec|time|do|then|else|if|while|until|!)\s+)+")
PATH_PREFIX = re.compile(r"^(\S*/)(?=[\w.-]+(\s|$))")         # /abs/path/godot -> godot
QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")
HEREDOC = re.compile(r"<<-?\s*['\"]?(\w+)['\"]?[^\n]*\n.*?\n\s*\1\b", re.S)


VERSION_PROBE = re.compile(r"(\s--version\b|\s--help\b|^\S+\s+-[vVh]\s*$)")   # `godot --version`, `node -v`: a look, not a check
UNVERIFIED_FIRM, UNVERIFIED_STOP = 15, 30     # edits with no real check: firm note, then the run ends (pass 16, platforms L2a)
STALL_NOTE, STALL_STOP = 25, 40               # assistant turns with no passing check: note, then the run ends
# A name the model made up: the engine or library says it does not exist. Group 1..n hold the name (for the log only).
GUESS_MEMBER_RE = re.compile(          # a member asked of an engine or library object
    r"Cannot find member \\?\"([\w.]+)|Nonexistent function '([\w.]+)'|Invalid assignment of property or key '([\w.]+)'|"
    r"Invalid (?:get|set) index '([\w.]+)'|Function \\?\"([a-z_][\w.]*)\(\)\\?\" not found in base self|Function \\?\"([\w.]+)\(\)\\?\" not found in base (?!self)|has no attribute '([\w.]+)'|"
    r"does not provide an export named '([\w.$]+)'|No module named '([\w.]+)'|cannot import name '([\w.]+)'|"
    r"TypeError: ([A-Z][\w$]*\.[\w.$]+) is not a (?:function|constructor)|"
    r"has no exported member '([\w.$]+)'|Property '([\w$]+)' does not exist on type '(?:typeof )?[A-Z]|"       # tsc
    r"Cannot find (?:module|package) '((?![./])[@\w][\w./@-]*)'|Can't resolve '((?![./])[@\w][\w./@-]*)'|"      # node, bundlers
    r"got an unexpected keyword argument '(\w+)'|no (?:method|field|function|associated item) named `(\w+)`|"   # python, rust
    r"enum \\?\"(\w+)\\?\" not found in")
GUESS_TYPE_RE = re.compile(            # a bare type or constant: only Capitalised names count, a lower-case one is its own variable
    r"Could not find type \\?\"([A-Z][\w.]*)|Identifier \\?\"([A-Z][\w.]*)\\?\" not declared|"
    r"(?:ReferenceError|NameError): (?:name ')?([A-Z][\w.$]*)'? is not defined")
# Code handed to a tool that runs it (a browser or notebook cell, an "execute code" tool): the check is the model's own code.
# A member that the tool's objects do not have is a guess at the tool's API (H2 diorama: tab.console.all, page.on; the page's
# real error was never read). Lower-case objects only: a Capitalised one is a library name and is counted above.
TOOL_MEMBER_RE = re.compile(r"TypeError: ([a-z_$][\w$]*(?:\.[\w$]+)+) is not a function")
PAGE_GLOBALS = {"window", "document", "console", "globalThis", "self", "navigator", "location", "localStorage", "sessionStorage",
                "history", "performance", "screen", "process", "module", "exports", "require", "this", "e", "el", "evt", "event"}
# The error was raised by a line of that inline code itself, not by the product: the check broke, the product was not checked.
# Notebook-style cells only: a "<string>" or "<stdin>" frame may be code that builds the product itself (a scene, a document).
INLINE_FRAME_RE = re.compile(r"(at <anonymous> \((?:js-cell-|\[eval\]|evalmachine|REPL\d*)[^)]*\)|\bat \[eval\]:\d+)")
INLINE_OWN_ERR_RE = re.compile(r"(?m)^\s*(TypeError|AttributeError|NameError|ReferenceError|SyntaxError|ValueError|KeyError|IndexError)\b")
TOOL_GUESS_NOTE_AT = 2                        # distinct unknown tool members before the note
OWN_NAME_RE = re.compile(r"(?:class_name|class|func|function|def|var|let|const|signal|enum)\s+([A-Za-z_]\w*)")
# what the model was given to consult: a skill, a rule, saved notes, a tool's help (present in real use, absent in clean tests)
LOCAL_LOOKUP_RE = re.compile(r"(^|[\s\"'])(skill|rule|help|memory|notes?|docs?)://|[\w/.-]*/(managed-)?skills?/[\w/.-]+|\bSKILL\.md\b|\bAGENTS\.md\b", re.I)
LOCAL_LOOKUP_TOOLS = {"recall", "skill", "read_skill", "use_skill"}
LOCAL_EMPTY_RE = re.compile(r"(^No relevant|^No tool\b|not found|No such file|withheld this tool output)", re.I)
LOOKUP_KEEP = 24000                           # a looked-up page or skill is cut later than a log: the answer may sit in its middle
LOOKUP_TOOL_RE = re.compile(r"(search|fetch|sear_?xng|browse|web|docs?)", re.I)
WEB_URL = r"https?://(?!localhost|127\.|0\.0\.0\.0|\[::1\])"            # a page somewhere else, not the build's own local server
LOOKUP_CMD_RE = re.compile(r"(has_method|_apicheck|getOwnPropertyNames|Reflect\.ownKeys|getPrototypeOf|" + WEB_URL + r"|--doctool|ClassDB|class_exists|\bpydoc\b|\bhelp\(|npm (view|info)|\bdir\()")
OWN_OBJECT_RE = re.compile(r"'(\w+)' object has no attribute '[\w.]+'|does not exist on type '(?:typeof )?(\w+)'[^\n]*"
                           r"|\b(\w+)(?:\.\w+)?\(\) got an unexpected keyword argument '\w+'")
GUESS_NOTE_AT = 2                             # distinct made-up names in the run before the note
GUESS_NEW, GUESS_NO_LOOKUP = -2, -5           # a failed check with a new set of unknown names; the same, 3+ names in and no lookup yet


# An error line that only says an earlier error stopped something else: quoting it points the model at the symptom.
CASCADE_RE = re.compile(r"(Failed to load script|Failed to compile depended scripts|Compilation failed|"
                        r"Failed to instantiate an autoload|Failed loading resource|Can't load script|leaked at exit|"
                        r"still in use at exit|ObjectDB instance|Unhandled|During handling of the above|^\s*at\b|^\s*File \")", re.I)
ERROR_LINE_RE = re.compile(r"(\bSCRIPT ERROR\b|\bERROR\b|\b\w*Error\b|\bFAIL(ED)?\b|\bException\b|not found|not declared|Nonexistent"
                           r"|\berror(\s+[A-Z]+\d+|\[[\w-]+\])?:|\bpanicked at\b|^\s*(not ok|✗|✕|×)\s)")    # tsc, rustc, gcc, go, TAP, test runners
# A line that only announces the error that follows ("... threw a JavaScript exception:", "Traceback (most recent call last):")
HEADER_LINE_RE = re.compile(r"(threw an? [\w ]*exception:?\s*$|^Traceback \(most recent call last\):?\s*$|^Uncaught\s*$|:\s*$)")
PY_FRAME_RE = re.compile(r'^\s*File "([^"<][^"]*)", line (\d+)')
JS_FRAME_RE = re.compile(r"^\s*at (?:.*\()?((?!node:|internal/)[^()\s]+?):(\d+)(?::\d+)?\)?\s*$")
JSON_ERR_RE = re.compile(r'\{.*"(?:exception_type|name|type)":\s*"(\w*(?:Error|Exception)\w*)".*?"message":\s*"((?:[^"\\]|\\.)*)"')
EVIDENCE_MAX, EVIDENCE_CHARS = 2, 170


# A runtime's own internal log line, not a statement about the product: the glog form that browsers and other C++ programs
# print ([pid:tid:MMDD/HHMMSS.micro:ERROR:dir/file.cc:175] ...), or any log prefix that gives a level and the runtime's own
# C/C++ source line (ERROR:gpu/x.cc(12), "ALSA lib pcm.c:2664:(snd_pcm_open_noupdate)"). H4 diorama: turns 88, 92 and 96 were
# told to "start with" D-Bus and socket lines from the browser its harness had launched. A compiler's "src/main.cpp:12:5:
# error: ..." begins with the file and is not this form.
RUNTIME_LOG_RE = re.compile(
    r"(\[\d+:\d+:\d{4}/\d{6}\.\d+:(?:ERROR|WARNING|FATAL|INFO|VERBOSE\d*):[^\]\s]+\]"
    r"|\[[^\]\n]{0,60}\b(?:ERROR|WARNING|FATAL):[\w/.+-]+\.(?:cc|cpp|cxx|c|mm|h|hpp)[:(]\d+\)?\]"
    r"|\b(?:ERROR|WARNING|FATAL|E|W):[\w/.+-]+/[\w.+-]+\.(?:cc|cpp|cxx|c|mm)[:(]\d+"
    r"|^\s*\w[\w-]* lib [\w.+-]+\.c:\d+:\()")


def error_in_string(ln: str) -> str:
    """When the error sits inside a quoted value on a longer line (a JSON dump of console entries), that value alone."""
    m = ERROR_ANYWHERE_RE.search(ln)
    if not m:
        return ln
    a = ln.rfind('"', 0, m.start())
    if a < 0 or ln.count('"', 0, m.start()) % 2 == 0:     # not inside a quoted value
        return ln
    b = m.end()
    while b < len(ln) and not (ln[b] == '"' and ln[b - 1] != "\\"):
        b += 1
    return ln[a + 1:b].replace('\\"', '"')


def key_errors(res: str, limit: int = EVIDENCE_MAX) -> list:
    """The first error lines of a failed check that state a cause, quoted as they are (with their place, when the output gives
    one). Warnings, leak notices and lines that only report the knock-on effect of an earlier error are passed over."""
    items = []
    try:
        d = json.loads(res)
        for e in d.get("errors") or [] if isinstance(d, dict) else []:
            if isinstance(e, dict) and e.get("message"):
                items.append((str(e["message"]), str(e.get("at") or "")))
    except (ValueError, AttributeError, TypeError):
        pass
    if not items:
        lines = [ln.strip() for ln in (res or "").splitlines()]
        py_place = ""
        for i, ln in enumerate(lines):
            f = PY_FRAME_RE.match(ln)
            if f:                                         # Python names the place before the error: keep the innermost frame
                py_place = f"{f.group(1)}:{f.group(2)}"
                continue
            if not ln or not ERROR_LINE_RE.search(ln) or re.match(r"(WARNING|warning)\b", ln):
                continue
            j = JSON_ERR_RE.search(ln)                    # a tool that wraps the exception in JSON: quote the exception itself
            if j:
                frames = re.findall(r'File \\?"([^"<\\][^"\\]*)\\?", line (\d+)', ln)
                items.append((f"{j.group(1)}: {j.group(2)}", ":".join(frames[-1]) if frames else ""))
                continue
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            if HEADER_LINE_RE.search(ln):                 # it only announces the error: the next line states it
                if not nxt or JS_FRAME_RE.match(nxt) or PY_FRAME_RE.match(nxt) or nxt.startswith("Traceback"):
                    continue
                ln, i = nxt, i + 1
                nxt = lines[i + 1] if i + 1 < len(lines) else ""
            at = nxt[3:].strip() if nxt.startswith("at:") else ""
            if not at:
                jf = next((m for m in (JS_FRAME_RE.match(x) for x in lines[i + 1:i + 6]) if m), None)
                at = f"{jf.group(1)}:{jf.group(2)}" if jf else py_place
            py_place = ""
            items.append((error_in_string(ln), at))
    items = [it for it in items if not RUNTIME_LOG_RE.search(it[0])]    # never quoted: in every recorded case where nothing else
    # was there (7), the lines were noise: 5 checks had not failed at all, 2 had another cause
    out, seen, places = [], set(), set()
    for msg, at in items:
        place = (re.search(r"(res://[^\s)]+|[\w./-]+\.\w{1,5}:\d+)", at) or [""])[0]
        if re.search(r"(site-packages|node_modules|/lib/python|/scripts/addons/|^node:)", place):
            place = ""                                    # a library's or the tool's own file: not the place to fix
        knock_on = "Cannot infer the type of" in msg and place in places      # the line above it already failed
        if place:
            places.add(place)
        if CASCADE_RE.search(msg) or knock_on or msg in seen:
            continue
        seen.add(msg)
        at = at if place and not re.search(r"\.(cpp|h|c|cc):\d+", place) else ""          # the project's own file, not engine source
        out.append((msg + (f" (at {at})" if at else ""))[:EVIDENCE_CHARS])
        if len(out) >= limit:
            break
    return out


def guessed_names(res: str, own=()) -> list:
    """Names the engine or library says do not exist, minus the names the model defined itself (its own classes, functions)."""
    mine = set(own) | {"NoneType"}                        # a missing value or its own class: a bug in its code, not a made-up name
    res = OWN_OBJECT_RE.sub(lambda m: "" if next(x for x in m.groups() if x) in mine else m.group(0), res or "")
    found = {next(x for x in m if x) for rx in (GUESS_MEMBER_RE, GUESS_TYPE_RE) for m in rx.findall(res)}
    return sorted(n for n in found if n not in own and not n.startswith("_") and n.split(".")[-1] not in own)


ENGINE_LOOKUP_RE = re.compile(r"(--doctool|ClassDB|class_exists|has_method|getOwnPropertyNames|Reflect\.ownKeys|getPrototypeOf|\bpydoc\b|\bhelp\(|\bdir\(|_apicheck|npm (view|info))")
# Phase caps (pass 20): in the Godot runs L2a-L4c, turns that hit the 4096 cap were 42-72% of the wall time, most of them while
# planning (8 turns) or writing the first files (7). Thinking is capped by what the turn is for; a life tier can only lower it.
PLAN_DONE, PLAN_BY_TURN = 1500, 6                # thinking tokens that make a turn "the plan"; latest turn the full cap waits for it
PHASE_CAPS_ON = True
# debug: the turn right after a failed product check (median 603 thinking tokens, p90 3,077 over 113 turns);
# debug_more: the turns after it until a check passes (median 63, p90 1,066 over 599 turns): pass 21
# plan: 8192 since pass 28. Six replays of the diorama first-write request (capture H2-03, fp16 engine): at 1024 and at 4096
# every answer hit the cap and 0 of 4 pages set up (a scope bug, a made-up method, two misspelt names); at 8192 it used
# 8,169 and 5,927 tokens and 2 of 2 set up. Unguarded first writes used 3,011 to 11,323. One turn per run pays for it.
PHASE_CAPS = {"plan": 8192, "plan_more": 1024, "build": 1024, "debug": 4096, "debug_more": 2048, "steady": 2048}
WITHHOLD_AFTER = 3                            # firm verify notes ignored in a row before the editing tools are withheld for a turn
WITHHOLD_ON = False                           # opt-in (--withhold-edits): it changes the tools list, so the prompt is re-read


def edit_targets(args) -> list:
    """The file an editing call names: its path argument, or the header of a patch-style input. Not names inside the new text."""
    a = args
    if isinstance(a, str):
        try:
            a = json.loads(a)
        except ValueError:
            a = {}
    a = a if isinstance(a, dict) else {}
    for k in ("path", "file_path", "filename", "file"):
        if a.get(k):
            return [str(a[k])]
    head = str(a.get("input") or a.get("patch") or a.get("diff") or "")
    return re.findall(r"(?m)^(?:\[|\*\*\* (?:Update|Add) File: |[-+]{3} [ab]/)([\w/.-]+\.\w{1,5})", head)[:4]


def inline_code(name: str, shown: str, args) -> str:
    """The code of a call that hands code to a tool to run (not a shell command), or ""."""
    low = shown.lower()
    if not (low in ("eval", "evaluate", "execute", "run_code", "notebook", "python", "repl") or runs_code(low)):
        return ""
    a = args
    if isinstance(a, str):
        try:
            a = json.loads(a)
        except ValueError:
            return ""
    if not isinstance(a, dict):
        return ""
    return str(a.get("code") or a.get("script") or a.get("source") or "")


def own_check_error(res: str) -> bool:
    """The inline code itself raised a programming error: the last Python frame, or the first JS frame, is the inline code."""
    if not INLINE_OWN_ERR_RE.search(res or ""):
        return False
    py = re.findall(r'File "([^"]+)", line \d+', res)
    if py:
        return bool(re.match(r"<(cell-\d+|ipython-input[^>]*)>$", py[-1]))
    js = re.search(r"(?m)^\s+at .*$", res)
    return bool(js and INLINE_FRAME_RE.search(js.group(0)))


def tool_guesses(code: str, res: str) -> list:
    """Members the tool's own objects do not have, as its error says; not objects the code built itself."""
    out = []
    handles = None
    for m in TOOL_MEMBER_RE.finditer(res or ""):
        n = m.group(1)
        handles = tool_handles(code) if handles is None else handles
        if n.split(".")[0] in handles and n not in out:
            out.append(n)
    return out


def tool_handles(code: str) -> set:
    """Names in the inline code that stand for the tool's own objects: used but never made by the code (the tool put them
    there), or assigned from a call on such a name. Page globals, callback parameters and its own values are not."""
    made = dict(re.findall(r"(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*([^;\n]*)", code))
    made.update({k: v for k, v in re.findall(r"(?m)^\s*([A-Za-z_]\w*)\s*=\s*([^=\n][^\n]*)", code) if k not in made})
    params = set()
    for grp in re.findall(r"\(([^()]*)\)\s*=>|function\s*[\w$]*\s*\(([^()]*)\)|\b([A-Za-z_$][\w$]*)\s*=>|\bfor\s*\(\s*(?:const|let|var)\s+([^)]*?)\s+(?:of|in)\b", code):
        for part in grp:
            params.update(re.findall(r"[A-Za-z_$][\w$]*", part))
    roots = set(re.findall(r"(?<![\w$.])([a-z_$][\w$]*)\.[A-Za-z_$]", code))
    handles = {r for r in roots if r not in made and r not in params and r not in PAGE_GLOBALS}
    for _ in range(3):                                    # tab = await browser.open(...); el = tab.find(...)
        for k, v in made.items():
            mm = re.match(r"(?:await\s+)?([A-Za-z_$][\w$]*)\s*(?:\.|$|\))", v.strip())
            if mm and mm.group(1) in handles and k not in params:
                handles.add(k)
        for h, meth, arg in re.findall(r"([A-Za-z_$][\w$]*)\.([A-Za-z_$][\w$]*)\(\s*(?:async\s*)?\(?\s*\{?\s*([A-Za-z_$][\w$]*)\s*\}?\s*\)?\s*=>", code):
            if h in handles and not re.match(r"(eval|forEach|map|filter|reduce|some|every|find|flatMap|sort|then|catch|finally)", meth):
                handles.add(arg)                          # tab.run(async (page) => ...): the tool hands that object in
    return handles


def phase_of(st) -> str:
    """What the next turn is for: the opening plan, more planning, first files, fixing a failed check, or steady work."""
    if not st.stages["modify"]:
        # the plan turn is the first long think, not turn 1: a model that first reads its skills, rules or the folder plans later
        return "plan" if st.turns <= 1 or (st.saw_thinking and not st.planned and st.turns <= PLAN_BY_TURN) else "plan_more"
    if not st.checks_run:
        return "build"
    if st.last_verify_ok is False or st.guess_open:
        return "debug" if st.last_was_verify else "debug_more"
    return "steady"


FIRST_CHECK_FIRM = 8                          # edits before any check at all: the firm note starts here (soft ones were ignored, L4a)
OMP_LOOP_MARK = "thinking_loop_detected"      # omp's own notice after it cut a repeating thinking stream


def lookup_kind(name: str, args) -> str:
    """"web" (search, fetch, curl, a URL), "engine" (the installed engine or library asked about itself), or ""."""
    if not is_lookup(name, args):
        return ""
    a = args if isinstance(args, str) else json.dumps(args)
    if re.search(WEB_URL, a) or not ENGINE_LOOKUP_RE.search(a):
        return "web"
    return "engine"


def is_lookup(name: str, args) -> bool:
    """A call that looks something up: web search or fetch, curl, the engine's own class list or docs."""
    a = args
    if isinstance(a, str):
        try:
            a = json.loads(a)
        except ValueError:
            a = {}
    a = a if isinstance(a, dict) else {}
    path = str(a.get("path", ""))
    if name in ("write", "read") and path.startswith("xd://"):
        name = path[5:] or name
    low = name.lower()
    if low in ("bash", "shell", "exec", "run", "terminal", "eval"):
        return bool(LOOKUP_CMD_RE.search(str(a.get("command", a.get("cmd", a.get("code", ""))))))
    return bool(LOOKUP_TOOL_RE.search(low)) and low not in READ_TOOLS and "grep" not in low


DROUGHT_NOTE, DROUGHT_STOP = 18, 25           # turns with no check of any kind, once two checks have been run (pass 17)
DROUGHT_STOP_ON = False                       # note only by default; longest such stretch in a passing build: 16 turns (q4ukis)
STALL_STOP_ON = False                         # stall stop off: it cut a passing q4ukis cargo-boat build (pass 16 replay); note only


def is_verify_cmd(cmd: str) -> bool:
    """True when some command in the line (split on ; && || | and newlines, heredoc bodies removed) runs a check."""
    cmd = HEREDOC.sub(" ", cmd)
    cmd = re.sub(r"\"(\$\{?\w+\}?)\"", r"\1", cmd)            # "$GODOT" -> $GODOT
    cmd = QUOTED.sub("Q", cmd)                                    # git commit -m "fix; make tests pass" is not a check
    for seg in re.split(r"&&|\|\||[;|\n()]", cmd):
        seg = CMD_PREFIX.sub("", seg.strip())
        seg = PATH_PREFIX.sub("", seg)
        if seg and not seg.startswith("cd ") and VERIFY_HEAD.search(seg) and not VERSION_PROBE.search(seg):
            return True
    return False


FAIL_RE = re.compile(
    r"(Traceback \(most recent call last\)|\b(SCRIPT )?ERROR\b|\b[Ee]rror:|\bFAILED\b|\bFAIL\b|\b\d+ failed\b|"
    r"exit (code|status)[:= ]+[1-9]|exited with (code |status )?[1-9]|command not found|No such file|"
    r"Parse Error|SyntaxError|Unexpected token|is not defined|Cannot find|Unknown URI|"
    r"(?m:^\s*(\[\w+\]\s*|[a-z]\w*:\s*)?(Uncaught\s+(\(in promise\)\s+)?)?\w*(Error|Exception)(:|\s*\[)|^\s*\w*Error\s*$)|npm ERR!|\bEXIT:\s*[1-9]|\bexit=[1-9]|Validation failed for tool|"
    r"\"ok\":\s*false|\"exit\":\s*[1-9])")   # the last two: JSON from check tools such as godot_pilot_check
# A named error with its message, anywhere in a check's output: inside a JSON string, after a label, in a console dump
# ({"errors":["PAGE_ERROR ReferenceError: Can't find variable: clock"]}, R1 diorama turn 75: scored as a pass). The line-start
# forms above miss these. Only checks are read this way; file contents and search results are not.
ERROR_ANYWHERE_RE = re.compile(r"\b(?:Uncaught\s+(?:\(in promise\)\s+)?)?[A-Z][A-Za-z]*(?:Error|Exception): \S")
NOT_FAIL_RE = re.compile(r"\b(0 errors?|no errors?|0 failed|errors?: 0|failed: 0)\b", re.I)
PARSE_RE = re.compile(r"(SyntaxError|Parse Error|parse error|ParseError|Unexpected token|Unexpected end of input|"
                      r"Expected .* after|Invalid syntax)", re.I)
TESTS_PASSED_RE = re.compile(r"(\d+)\s+(?:tests?\s+)?(?:passed|passing)\b", re.I)


# ---------------------------------------------------------------- helpers
def text_of(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") in ("text", "input_text", "output_text"))
    return str(content)


def cut(text: str, head: int, tail: int) -> tuple[str, int]:
    """Text cut to its head and tail with a marker; returns (text, characters removed)."""
    if len(text) <= head + tail + 200:
        return text, 0
    gone = text[head:len(text) - tail]
    marker = f"\n[strata-guard: {gone.count(chr(10)) + 1} lines ({len(gone)} characters) cut]\n"
    return text[:head] + marker + text[len(text) - tail:], len(gone)


def set_text(msg: dict, new: str) -> None:
    c = msg.get("content")
    if isinstance(c, list):
        texts = [p for p in c if isinstance(p, dict) and p.get("type") in ("text", "input_text", "output_text")]
        if texts:
            texts[0]["text"] = new
            for p in texts[1:]:
                p["text"] = ""
            return
        c.append({"type": "text", "text": new})            # image-only content: add the text, keep the image
        return
    msg["content"] = new


def norm_args(args) -> str:
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return " ".join(args.split())
    return json.dumps(args, sort_keys=True, separators=(",", ":"))


BOILERPLATE_RE = re.compile(r"(catch the error and print e\.stack|^\s*Command exited with code \d+\s*$|^\s*exit=\d+\s*$)")


NOISE_LINE_RE = re.compile(r"(leaked at exit|Pages in use exist at exit|resources still in use at exit|ObjectDB instances leaked)", re.I)
TIMING_RE = re.compile(r"(\"(ran_)?seconds\":\s*[\d.]+|\b\d+(\.\d+)?\s*(ms|s|sec|seconds)\b)")


def denoise(text: str) -> str:
    """Leave out exit-time leak reports (Godot prints them on every run) and timings, which vary from run to run."""
    text = "\n".join(l for l in (text or "").splitlines() if not NOISE_LINE_RE.search(l))
    return TIMING_RE.sub("T", text)


def norm_error(text: str) -> str:
    """A short hash of what the error says: omp's fixed wrapper lines are left out, so different errors stay different."""
    body = [l for l in denoise(text).splitlines() if l.strip() and not BOILERPLATE_RE.search(l)]
    lines = [l for l in body if FAIL_RE.search(l)] or body[-3:]
    s = "\n".join(lines[:6])
    s = re.sub(r"0x[0-9a-f]+", "0x", s)
    s = re.sub(r"\d{2}:\d{2}:\d{2}(\.\d+)?", "T", s)          # timestamps
    s = re.sub(r"\s+", " ", s).strip()
    return hashlib.sha1(s.encode()).hexdigest()[:12]


def err_hash(text: str, sig: str) -> str:
    """norm_error, but a bare exit code with nothing else ('(no output, exit code 1)') is tied to its call,
    so different commands that fail silently are not 'the same error'."""
    body = [l for l in text.splitlines() if l.strip() and not BOILERPLATE_RE.search(l)]
    informative = re.sub(r"[\W\d_]+", " ", " ".join(body)).replace("no output", "").replace("exit code", "").strip()
    h = norm_error(text)
    return h if len(informative) >= 12 else hashlib.sha1((h + "|" + sig).encode()).hexdigest()[:12]


def out_hash(text: str) -> str:
    s = re.sub(r"\d{2}:\d{2}:\d{2}(\.\d+)?", "T", denoise(text))
    return hashlib.sha1(re.sub(r"\s+", " ", s).strip().encode()).hexdigest()[:12]


def is_fail(text: str) -> bool:
    if not text:
        return False
    if RUNTIME_LOG_RE.search(text):                       # a launched runtime's own log lines say nothing about the check:
        text = "\n".join(ln for ln in text.splitlines() if not RUNTIME_LOG_RE.search(ln))   # H4: "ERRORS NONE" scored as failed
    text = denoise(text)
    hits = [m for m in FAIL_RE.finditer(text)]
    if not hits:
        return bool(ERROR_ANYWHERE_RE.search(text))
    stripped = NOT_FAIL_RE.sub("", text)
    return bool(FAIL_RE.search(stripped))


SCRATCH_RE = re.compile(r"((^|[\s/\"'])(_[\w.-]+|probe[\w.-]*|scratch[\w.-]*|debug[\w.-]*|tmp[\w.-]*)\.(m?js|cjs|ts|py|gd|tscn|sh)\b|"
                        r"(^|[\s\"'])/tmp/)", re.I)
INFRA_RE = re.compile(          # our tools died: omp's own wording, seen in real sessions
    r"(Shared browser daemon unavailable|WebKit browser \w+ timed out after \d+\s*ms|No local omp browser relay found|"
    r"MCP error -3200[01]\b|Transport closed|[Ss]erver (disconnected|not connected|closed unexpectedly|crashed)|"
    r"Tool execution timed out|^Operation aborted\b)")
# The harness kept a tool's output back from the model ("HOL Guard withheld this structured tool output because it could
# not be validated for this destination...", cargo R1: 42 results in a row, the build ran blind for 7 minutes). Whatever
# tool it was, the model got nothing to work from: a tool problem, counted like a dead tool.
WITHHELD_RE = re.compile(r"^[^\n]{0,60}\bwithheld this [\w -]{0,30}?tool (?:output|result)\b", re.I)
MCP_GONE_RE = re.compile(r'^No MCP server has resource "xd://([\w.-]+)"')     # infra only if that tool worked before
INFRA_LINE_RE = re.compile(r"^\s*(ToolError:|relay err:|MCP error|No MCP server|Operation aborted|Error: MCP)")
# Not infrastructure (the model's own doing): "Validation failed for tool" (bad arguments), MCP -32602 (invalid params),
# unknown tools, a page's own JS errors and console lines, tab.waitFor timeouts, a tab the model closed itself.


def infra_error(text: str, tool: str, worked_before: set) -> bool:
    """True when this result says one of OUR tools died. Only the result's first line and its ToolError/MCP lines count,
    so a page log that mentions 'Connection closed' or echoed code does not."""
    if not text or "Validation failed for tool" in text[:500]:
        return False
    lines = text.strip().splitlines()
    cand = lines[:1] + [l for l in lines[1:40] if INFRA_LINE_RE.search(l)]
    for l in cand:
        m = MCP_GONE_RE.search(l.strip())
        if m:
            return m.group(1) in worked_before                 # a tool that worked and is now gone; else a typo
        line = l.strip().removeprefix("relay err: ").removeprefix("ToolError: ")
        t = re.search(r"WebKit browser \w+ timed out after (\d+)\s*ms", line)
        if t:                                                  # a slow browser often recovers on the next call: "soft"
            return "soft" if int(t.group(1)) >= 58000 else False
        if INFRA_RE.match(line):                                # at the start of the line: not text a page printed
            return True
    return False


INFRA_TOOL_RE = re.compile(r"^(mcp__|xd)|^(eval|browser|puppeteer|playwright)$", re.I)
SCRATCH_NAME_RE = re.compile(r"(^|[\s/\"'])(_[\w.-]+|probe[\w.-]*|scratch[\w.-]*|debug[\w.-]*|tmp[\w.-]*)\.(m?js|cjs|ts|py|gd|tscn|sh)\b", re.I)
TESTISH_RE = re.compile(r"(test|check|spec|verify)", re.I)
PROBE_FAIL_RE = re.compile(r"(Validation failed for tool|tab\.evaluate\(\) threw|has already been declared|ToolError:"
                           r"|TypeError: (?:tab|page|browser)\.\w+ is not a function)")   # the model's own test script misused the browser API
# omp refused the edit, so the file did not change: not a product edit (L1a kanban turns 9, 37)
# The fence refused the call before it ran ("Blocked: 8 edits with no check. Run the build or check now.", "Blocked: outside
# this project folder. ..."): nothing was edited, run or checked (L5b turns 11-13 were counted as edits 9-11)
# The gate's wording changed to "Blocked: this write was NOT applied: nothing was written or changed. 9 edits with no check:
# ..." (cargo R1: three refused writes counted as edits 9-11). Any result that opens with "Blocked:" and says the call was
# not applied, or that nothing was written, changed or run, is a refusal whatever the reason given.
FENCE_BLOCK_RE = re.compile(r"^Blocked: (\d+ edits? with no check|outside this project folder"
                            r"|[^\n]{0,200}?(\b(?:was|were) not (?:applied|run|executed|written)\b"
                            r"|\bnothing was (?:written|changed|run|executed)\b))", re.I)
# A check that only shows the project starts, loads or compiles (L5b: 7 such passes, play test 2 of 7). A capture shows frames.
# Anything else that checks (a test, a script that drives the product, a browser eval) exercises behaviour.
SMOKE_CHECK_RE = re.compile(r"(--quit(-after)?\b|--check-only\b|--import\b|py_compile|node\s+--check\b|\btsc\b|\beslint\b"
                            r"|\b(npm|yarn|pnpm|bun|cargo|go|make|dotnet|gradle|mvn)\s+(run\s+)?build\b"
                            r"|\bcargo\s+check\b|--dry-run\b|\bcurl\b|^(mcp__|xd)\S*(_check|run_project|lint|compile)\b)", re.I)
LOOK_CHECK_RE = re.compile(r"(capture|screenshot|render)", re.I)
PLAY_MIN_SMOKE = 2                            # passing start-up checks before the note (replay: 1 and 2 turns fired in 19 runs that tested anyway)
PLAY_NOTE_AFTER = 4                           # turns after the first passing start-up check with no check of behaviour


def check_kind(shown: str, args) -> str:
    """"smoke" (it starts), "look" (frames), or "behave" (it was exercised), for a call already known to be a check."""
    a = args
    if isinstance(a, str):
        try:
            a = json.loads(a)
        except ValueError:
            a = {}
    cmd = str(a.get("command", a.get("cmd", ""))) if isinstance(a, dict) else ""
    text = shown + " " + _flat_cmd(cmd)                   # the command line only: code handed to a tool is not the command
    if re.search(r"(-s|--script)\s+\S+\.gd\b|\b(pytest|unittest|jest|vitest|mocha)\b|\b(npm|yarn|pnpm)\s+(run\s+)?test\b|\btest\w*\.\w+", text):
        return "behave"
    if LOOK_CHECK_RE.search(shown):
        return "look"
    return "smoke" if SMOKE_CHECK_RE.search(text) else "behave"


EDIT_REFUSED_RE = re.compile(r"(payload line has no preceding hunk header|that \[[^\]]*\] never displayed|^Validation failed for tool"
                             r"|^Edit rejected\b|file changed between read and edit|^Tool call was not executed\b)")
# A file the model wrote to test or poke at its work: test_x.py, x.spec.ts, _sim_test.js, tests/..., and its scratch files
OWN_TEST_FILE_RE = re.compile(r"(^|/)(tests?|specs?|__tests__)/|(^|[/._-])(test|spec|check|verify)s?([._-][\w.-]*)?\.\w{1,5}$|"
                              r"(^|/)(test|spec|check|verify)[\w-]*\.\w{1,5}$", re.I)


def is_scratch(name: str, args) -> bool:
    """A call that writes or runs the model's own scratch or probe files (_vm.mjs, probe.gd, /tmp/...)."""
    a = args
    if isinstance(a, str):
        try:
            a = json.loads(a)
        except ValueError:
            return bool(SCRATCH_RE.search(a))
    if not isinstance(a, dict):
        return False
    path = " ".join(str(a.get(k, "")) for k in ("path", "file_path"))
    cmd = " ".join(str(a.get(k, "")) for k in ("command", "cmd"))
    hits = [m.group(0) for m in SCRATCH_RE.finditer(path)] + [m.group(0) for m in SCRATCH_NAME_RE.finditer(cmd)]
    # /tmp counts for files written, not commands; a file named like a test (_test.mjs, check_grid.py) is a real check
    return any(not TESTISH_RE.search(h) for h in hits)


def stage_of(name: str, args) -> tuple[str, str]:
    """(stage, display name) for one tool call. omp passes MCP tools as `write` to path xd://<device>."""
    a = args
    if isinstance(a, str):
        try:
            a = json.loads(a)
        except ValueError:
            a = {}
    a = a if isinstance(a, dict) else {}
    path = str(a.get("path", ""))
    if name in ("write", "read") and path.startswith("xd://"):
        name = path[5:] or name
    low = name.lower()
    if low.startswith("mcp__") or low.startswith("xd"):
        if VERIFY_DEVICE.search(low) or runs_code(low):
            return "verify", name
        if READ_DEVICE.search(low):
            return "read", name
        return "other", name
    if low in MODIFY_TOOLS:
        return "modify", name
    if low in READ_TOOLS:
        return "read", name
    if low in ("eval", "browser", "puppeteer", "playwright"):
        return "verify", name                       # omp's eval drives a browser to test the page
    if low in ("bash", "shell", "exec", "run", "terminal"):
        cmd = str(a.get("command", a.get("cmd", "")))
        if is_verify_cmd(cmd):
            return "verify", name
        # a tool server called from the shell (`mcp__x_execute_code @in.json`): classed by the tool's own name, like a direct call.
        # Blender runs do all their work this way; unseen, eight script files drew the firm note and thirty would end the run.
        tools = [t for t in SHELL_TOOL_RE.findall(HEREDOC.sub(" ", cmd)) if not VERSION_PROBE.search(" " + t)]
        if any(VERIFY_DEVICE.search(t) or runs_code(t) for t in tools):
            return "verify", name
        return "other", name
    return "other", name


# ---------------------------------------------------------------- files written from the shell, and its own experiments (pass 21)
# `cat > f <<EOF`, `cat <<EOF > f`, `echo ... > f`, `printf ... > f` and `... | tee f` write a file without an edit tool.
# P1 PR2: seven such writes, none counted. Heredoc bodies and quoted text are removed first, so code inside them never matches.
HEREDOC_KEEP = re.compile(r"<<-?\s*['\"]?(\w+)['\"]?([^\n]*)\n.*?\n\s*\1\b", re.S)   # drops the body, keeps the rest of the line
BASH_WRITE_RE = re.compile(r"(?:^|[;&|\n(]\s*)(?:cat|echo|printf)\b[^;&|\n]*?(?<![0-9&>])>>?\s*([^\s;&|<>()]+)"
                           r"|\btee\s+(?:-a\s+)?([^\s;&|<>()-][^\s;&|<>()]*)")
BASH_NOT_A_FILE = re.compile(r"^(/dev/|&|-$)|\.(log|out|pid|bak|tmp|txt)$", re.I)       # output captures and logs: not edits
BASH_CD_RE = re.compile(r"(?:^|[;&|\n(]\s*)cd\s+([^\s;&|<>()]+)")
OUTSIDE_RE = re.compile(r"^(/tmp/|/var/tmp/|/dev/shm/)")


def _flat_cmd(cmd: str) -> str:
    """The command with heredoc bodies gone and quoted text replaced by Q (a quoted plain path stays)."""
    flat = HEREDOC_KEEP.sub(lambda m: " <<H " + m.group(2) + " ", cmd)
    return QUOTED.sub(lambda m: m.group(0)[1:-1] if re.fullmatch(r"[\w./$~{}+-]+", m.group(0)[1:-1]) else "Q", flat)


def bash_writes(cmd: str) -> list:
    """[(path, position, literal)] for each file a shell command writes by redirect or tee; a relative path is joined to
    the last `cd`. literal: the whole new content is in the command itself (a heredoc, echo or printf with `>`), so the
    guard has seen everything the file holds; `>>`, `cat a b > c` and tee build on content it has not seen."""
    flat = _flat_cmd(cmd)
    out = []
    for m in BASH_WRITE_RE.finditer(flat):
        t = m.group(1) or m.group(2)
        if BASH_NOT_A_FILE.search(t):
            continue
        cds = [c.group(1) for c in BASH_CD_RE.finditer(flat[:m.start() + 1])]
        if not t.startswith(("/", "~", "$")):
            for c in reversed(cds):                       # `cd /tmp/x && cd sub`: walk back to the last absolute one
                t = os.path.join(c, t)
                if c.startswith(("/", "~", "$")):
                    break
        clause = m.group(0).lstrip(";&|\n( \t")
        literal = bool(m.group(1)) and ">>" not in clause and (
            clause.startswith(("echo", "printf")) or "<<H" in clause or flat[m.end():].lstrip().startswith("<<H"))
        out.append((t, m.start(), literal))
    return out


def project_root(files: list) -> str:
    """The folder the edit tools have written to (absolute paths only), or ""."""
    dirs = [os.path.dirname(f) for f in files if isinstance(f, str) and f.startswith("/")]
    if not dirs:
        return ""
    root = os.path.commonpath(dirs)
    return root if root.count("/") >= 2 else ""


def outside_project(path: str, root: str) -> bool:
    """A temp folder, or an absolute path that is not under the project the edit tools write to."""
    if not path.startswith("/"):
        return False
    path = path.rstrip("/")
    if root:
        near = os.path.dirname(root) if root.count("/") >= 3 else root    # files so far may all sit in one subfolder
        if (path + "/").startswith(near + "/") or (root + "/").startswith(path + "/"):
            return False                                  # in the project (which may itself live in /tmp), or above it
    return bool(OUTSIDE_RE.match(path + "/")) or bool(root)


# a script that drives the served page, or reads a screenshot of it, does test the product
PRODUCT_LINK_RE = re.compile(r"(https?://|file://|\blocalhost\b|127\.0\.0\.1|\.(png|jpe?g|webp)\b)", re.I)


def touches_product(text: str, files: list, shell_only) -> bool:
    """The text names a file an edit tool wrote, or a page address: it works on the product."""
    product = {os.path.basename(f) for f in files if isinstance(f, str)} - set(shell_only)
    return bool(PRODUCT_LINK_RE.search(text)) or any(len(b) >= 4 and b in text for b in product)


def own_experiment(cmd: str, files: list, shell_only: dict) -> str:
    """"script": the command runs a script that only the shell ever wrote, and nothing that wrote it (nor this command)
    names a product file or a page address. "outside": it writes files into a temp folder and runs there, the same way.
    "": a real check. Such runs ask the engine a question; they do not check the product (P1 PR2 turns 7-14).
    Before any product file exists nothing is an experiment, and a run that only reads a temp folder stays a real check."""
    if not cmd or not any(os.path.basename(f) not in shell_only for f in files if isinstance(f, str)):
        return ""
    flat = _flat_cmd(cmd)
    root = project_root(files)
    cds = [c.group(1) for c in BASH_CD_RE.finditer(flat) if c.group(1).startswith("/")]
    if cds and all(OUTSIDE_RE.match(c.rstrip("/") + "/") for c in cds) and (w := bash_writes(cmd)) and all(x[2] for x in w) \
            and not OUTSIDE_RE.match(root + "/") and not (root and root in cmd) and not PRODUCT_LINK_RE.search(cmd):
        return "outside"                                  # a file there may share a name with a product file (project.godot)
    if touches_product(cmd, files, shell_only):
        return ""
    rest = BASH_WRITE_RE.sub(" ", flat)                   # what is left once the writes are taken out: the part that runs
    ran = [b for b in shell_only if re.search(r"(?<![\w-])" + re.escape(b) + r"(?![\w-])", rest)]
    if ran and not any(shell_only[b] for b in ran):
        return "script"
    return ""


# A lookup that came back with nothing: the search tool answered, but had no results (P1 PR2: 3 of 3, engine rate-limited)
LOOKUP_EMPTY_RE = re.compile(r"(\"number_of_results\":\s*0\b|\"results\":\s*\[\s*\]|\bno results\b|too many requests|rate.?limit(ed)?\b"
                             r"|\b(HTTP|status)[ /:]*\d?\.?\d?\s*(429|5\d\d)\b|Could not resolve host|Connection (refused|timed out))", re.I)
APPLY_AFTER = 3                               # lookups that answered, since a failed check, with no product edit: say "now use it"


# ---------------------------------------------------------------- the life bar and the checks
@dataclass
class State:
    life: int = 100
    strike: int = 0             # the longest current run of identical calls or identical errors
    streak_cost: int = 0        # life the current run of identical calls has cost
    test_edits_since_check: int = 0   # edits to its own test or scratch files since the last check
    product_edits_since_check: int = 0
    test_fails: int = 0         # failed checks while only its own test files had changed (no life taken)
    call_streak: int = 0
    err_streak: int = 0
    modifies_since_verify: int = 0
    last_verify_ok: bool | None = None
    last_was_verify: bool = False
    files: list = field(default_factory=list)
    last_error: str = ""
    last_check_errors: list = field(default_factory=list)   # the cause lines of the latest failed product check, as printed
    stages: dict = field(default_factory=lambda: {"read": 0, "modify": 0, "verify": 0, "other": 0})
    history: list = field(default_factory=list)  # (event, delta) for the log
    probe_fails: int = 0
    infra_errors: dict = field(default_factory=dict)   # tool -> count of tool-infrastructure failures
    last_infra_error: str = ""
    infra_batch: list = field(default_factory=list)   # tool_call ids of broken-tool results in the latest batch
    infra_streak: int = 0                              # broken-tool results in a row
    last_sig: str = ""
    turns: int = 0                                     # assistant turns so far
    passes: int = 0                                    # passing product checks (its own probes and experiments do not count)
    turns_since_pass: int = 0
    guess_names: list = field(default_factory=list)    # made-up names the checks reported, in order of first sight
    guess_open: int = 0                                # unknown names in the latest product check (0: none, or it passed)
    guess_probe_open: int = 0                          # unknown names in its latest failed experiment (L5b: `File` in _envtest.gd)
    guess_survivors: list = field(default_factory=list)  # unknown names reported again after it looked things up
    guess_same: int = 0                                # failed checks that repeated the same unknown names
    web_since_guess: int = 0                           # web lookups that answered since unknown names were last reported
    guess_blind: bool = False                          # the latest unknown-name check came with no lookup before it
    lookups: int = 0                                   # lookup calls in the run
    lookups_web: int = 0                               # search, fetch, curl, a URL
    lookups_engine: int = 0                            # the installed engine or library asked about itself (ClassDB, --doctool)
    lookups_web_after_guess: int = 0
    lookups_engine_after_guess: int = 0
    checks_run: int = 0                                # product checks run so far (probes and lookups are not checks)
    lookups_after_guess: int = 0                       # ... since the first unknown-name error
    lookups_since_guess: int = 0                       # ... since the latest check that reported one
    turns_since_check: int = 0                         # assistant turns since the last check of any kind (pass, fail or probe)
    edits_since_check: int = 0                         # product edits since the last check of any kind (pass, fail or probe)
    saw_thinking: bool = False                         # the client sends earlier thinking back, so its length can be read
    planned: bool = False                              # a long thinking turn has happened before the first edit
    lookups_local: int = 0                             # skills, rules, notes and help it was given, read on purpose
    tool_guess_names: list = field(default_factory=list)   # members its own check code asked of a tool that does not have them
    tool_guess_open: bool = False                      # the latest such failure came with nothing looked up since the first one
    lookups_since_tool_guess: int = 0
    passes_after_change: int = 0                       # passing checks that had an edit or a failed check before them (not re-runs)
    turns_since_edit: int = 0                          # assistant turns since the last product edit
    last_check_head: str = ""                          # what the latest product check printed, first line or two
    fence_blocks: int = 0                              # calls the fence refused before they ran
    smoke_passes: int = 0                              # passing product checks that only show it starts or loads
    look_checks: int = 0                               # captures: frames it could look at
    behave_checks: int = 0                             # product checks that exercised behaviour (pass or fail)
    first_pass_turn: int = 0                           # the turn of the first passing product check
    bash_edits: int = 0                                # product files written from the shell (cat > f, tee, echo > f)
    own_probes: int = 0                                # its own experiments: shell-written scripts, throwaway projects
    lookups_empty: int = 0                             # web lookups that came back with nothing (no results, rate limit)
    lookups_since_fail: int = 0                        # lookups that answered since the last failed product check
    edits_since_fail: int = 0                          # product edits since the last failed product check


def assess(messages: list, think_cap_for_penalty: int = 4096) -> State:
    st = State()
    results = {}
    for m in messages:
        if m.get("role") == "tool":
            results[m.get("tool_call_id")] = text_of(m.get("content"))
    best_tests = 0
    prev_sig, last_err, last_life_err = None, None, None
    prev_res = None
    worked_tools: set = set()
    soft_last = None
    edits_since_err = 0
    prev_guess: list = []
    changed_since_pass = True
    own_names: set = set()                                # what the model itself defined in its edits: not guesses
    shell_only: dict = {}                                 # file name written only from the shell -> a writer of it named the product
    edited_names: set = set()                             # file names an edit tool has written

    def bump(delta, why):
        st.life = max(0, min(100, st.life + delta))
        st.history.append((why, delta))

    for m in messages:
        if m.get("role") == "user":
            st.call_streak = st.err_streak = st.infra_streak = 0   # a person spoke: streaks start over (a stop is not permanent)
            prev_sig = prev_res = last_err = None
            continue
        if m.get("role") != "assistant":
            continue
        st.infra_batch = []                               # only the latest batch of tool calls matters for a pause
        st.turns += 1
        st.turns_since_edit += 1
        st.turns_since_pass += 1
        st.turns_since_check += 1
        reasoning = m.get("reasoning_content") or m.get("reasoning") or ""
        if isinstance(reasoning, str) and reasoning:
            over = len(reasoning) / CHARS_PER_TOKEN - 1.5 * think_cap_for_penalty   # hitting our own cap is not a fault
            if over > 0:
                bump(-5 * int(over // 2048 + 1), "long thinking")
            st.saw_thinking = True
            if not st.stages["modify"] and len(reasoning) / CHARS_PER_TOKEN >= PLAN_DONE:
                st.planned = True
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function") or {}
            name, args = fn.get("name", "?"), fn.get("arguments", "")
            stage, shown = stage_of(name, args)
            st.tool_guess_open = False                    # only the latest call counts
            test_writing = False
            if FENCE_BLOCK_RE.match(results.get(tc.get("id"), "").strip()):
                st.fence_blocks += 1                      # not an edit, not a check, not a failure, not a repeat
                st.stages["other"] += 1
                continue
            st.stages[stage] += 1
            sig = name + "|" + norm_args(args)
            res = results.get(tc.get("id"), "")
            cmd_s = ""
            if shown.lower() in ("bash", "shell", "exec", "run", "terminal"):
                try:
                    a_ = json.loads(args) if isinstance(args, str) else args
                    cmd_s = str(a_.get("command", a_.get("cmd", ""))) if isinstance(a_, dict) else ""
                except ValueError:
                    cmd_s = ""
            writes = bash_writes(cmd_s) if cmd_s else []
            root = project_root(st.files)
            for wpath, _, literal in writes:              # remembered before the run test: write-and-run in one command
                wb = os.path.basename(wpath)
                if wb not in edited_names:                # True: it may hold or use product code, so running it is a real check
                    shell_only[wb] = (shell_only.get(wb, False) if literal else True) or touches_product(cmd_s, st.files, shell_only)
            own = own_experiment(cmd_s, st.files, shell_only) if cmd_s and stage == "verify" else ""
            kind_l = lookup_kind(name, args) or ("engine" if own else "")
            if not kind_l and stage in ("read", "other") and (shown.lower() in LOCAL_LOOKUP_TOOLS or (
                    shown.lower() in READ_TOOLS and LOCAL_LOOKUP_RE.search(args if isinstance(args, str) else json.dumps(args)))):
                kind_l = "local"
            empty = (kind_l == "web" and bool(LOOKUP_EMPTY_RE.search(res[:1500])) and len(res) < 1500) or (
                kind_l == "local" and (len(res) < 200 or bool(LOCAL_EMPTY_RE.search(res[:300]))))
            if empty:
                st.lookups_empty += 1                     # it asked; nothing came back. Not a lookup it can use.
            elif kind_l:
                st.lookups += 1
                st.lookups_since_tool_guess += 1
                st.lookups_after_guess += bool(st.guess_names)
                st.lookups_since_guess += 1
                if kind_l == "local":
                    st.lookups_local += 1
                elif kind_l == "web":
                    st.lookups_web += 1
                    st.web_since_guess += 1
                    st.lookups_web_after_guess += bool(st.guess_names)
                else:
                    st.lookups_engine += 1
                    st.lookups_engine_after_guess += bool(st.guess_names)
            kind = True if WITHHELD_RE.match(res.strip()) else (infra_error(res, shown, worked_tools) if INFRA_TOOL_RE.search(shown) else False)
            infra = bool(kind)
            soft_again = kind == "soft" and soft_last == shown   # the same tool timed out twice in a row
            soft_last = shown if kind == "soft" else None
            if sig == prev_sig and out_hash(res) == out_hash(prev_res or "") and not infra:
                st.call_streak += 1                      # same call, same outcome: a poll whose output changes is not a loop
                before = st.life
                bump(-10, f"repeat {shown}")
                st.streak_cost += before - st.life
            else:
                st.call_streak = 1
                st.streak_cost = 0
            prev_sig, prev_res = sig, res
            failing = stage != "read" and is_fail(res)    # file contents that mention errors are not failures
            if failing and stage == "modify" and not (res.lstrip()[:5].lower() == "error" or PARSE_RE.search(res[:400])):
                failing = False                           # an edit echo that shows code like `except Exception:`
            scratch = is_scratch(name, args)
            if kind_l and not empty and (kind_l == "web" or not failing):
                st.lookups_since_fail += 1                # a lookup that answered (a probe that itself broke did not)
            if infra:
                st.infra_errors[shown] = st.infra_errors.get(shown, 0) + 1
                st.last_infra_error = f"{shown}: {res.strip()[:160]}"
                st.infra_streak += 1
                if kind is True or soft_again:            # a hard death now, or a slow browser that did not recover
                    st.infra_batch.append(tc.get("id"))
                failing = False                           # a broken tool of ours is not the model's failure: no score
            else:
                st.infra_streak = 0
                worked_tools.add(shown)                   # it answered (pass or fail): the tool itself was alive
            st.own_probes += bool(own)
            code = inline_code(name, shown, args) if stage == "verify" else ""
            tguess = tool_guesses(code, res) if code and failing else []
            probe = stage == "verify" and (infra or scratch or bool(own) or kind_l == "engine" or (name.lower() == "eval" and failing and PROBE_FAIL_RE.search(res))
                                           or bool(tguess) or (bool(code) and failing and own_check_error(res)))
            if tguess:                                    # its check code guessed at the tool: the product was not checked
                if not st.tool_guess_names:
                    st.lookups_since_tool_guess = 0
                st.tool_guess_names += [n for n in tguess if n not in st.tool_guess_names]
                st.tool_guess_open = not st.lookups_since_tool_guess
            probe_fail = probe and failing
            if failing:
                h = err_hash(res, sig)
                st.err_streak = st.err_streak + 1 if h == last_err else 1     # loop strikes: in a row only
                # only its own test or scratch files changed since the last check: it is writing the test, the product is as it was
                test_writing = stage == "verify" and st.test_edits_since_check > 0 and not st.product_edits_since_check
                st.test_fails += test_writing
                if h == last_life_err and test_writing:
                    pass
                elif h == last_life_err:
                    if edits_since_err:
                        bump(-5, "same error after an edit")               # the fix didn't work: normal debugging, mild
                    else:
                        bump(-15, "same error again")                      # nothing changed in between: stuck
                last_err = last_life_err = h
                edits_since_err = 0
                st.last_error = res.strip()[-300:]
            else:
                st.err_streak = 0
                last_err = None
            shell_edit = [w for w, _, _ in writes if not own and not outside_project(w, root)
                          and not (SCRATCH_NAME_RE.search(" " + w) and not TESTISH_RE.search(os.path.basename(w)))
                          and not re.search(r"(^|/)(_|probe|scratch|tmp)[\w.-]*/", w)]
            edit_after_check = False
            if shell_edit:                                # a product file written from the shell is an edit like any other
                st.bash_edits += 1
                st.stages["modify"] += 1
                own_names.update(OWN_NAME_RE.findall(cmd_s))
                for w in shell_edit:
                    own_names.add(os.path.splitext(os.path.basename(w))[0])
                    if w not in st.files:
                        st.files.append(w)
                first = min(pos for w, pos, _ in writes if w in shell_edit)
                edit_after_check = stage == "verify" and is_verify_cmd(_flat_cmd(cmd_s)[:first])   # `run && echo > f`: rare
                if not edit_after_check:
                    st.product_edits_since_check += 1
                    st.modifies_since_verify += 1
                    st.edits_since_check += 1
                    st.edits_since_fail += 1
                    edits_since_err += 1
                    st.turns_since_edit = 0
                    changed_since_pass = True
            if stage == "modify" and scratch:
                st.test_edits_since_check += 1            # its own scratch/probe files: not product edits
            elif stage == "modify" and EDIT_REFUSED_RE.search(res.strip()[:400]):
                pass                                      # omp refused the edit: nothing changed
            elif stage == "modify":
                own_names.update(OWN_NAME_RE.findall(args if isinstance(args, str) else json.dumps(args)))
                own_names.update(os.path.splitext(os.path.basename(x))[0] for x in re.findall(r"[\w/.-]+\.\w{1,5}", str(args)[:300]))
                st.modifies_since_verify += 1
                st.edits_since_check += 1
                st.edits_since_fail += 1
                edits_since_err += 1
                st.turns_since_edit = 0
                changed_since_pass = True
                touched = {os.path.basename(x) for x in re.findall(r"[\w/.-]+\.\w{1,5}", str(args)[:300])}
                tpaths = edit_targets(args)
                if tpaths and all(OWN_TEST_FILE_RE.search(x) for x in tpaths):
                    st.test_edits_since_check += 1
                else:
                    st.product_edits_since_check += 1
                edited_names |= touched
                for t_ in touched:
                    shell_only.pop(t_, None)
                try:
                    p = json.loads(args).get("path") if isinstance(args, str) else (args or {}).get("path")
                except (ValueError, AttributeError):
                    p = None
                if p and p not in st.files:
                    st.files.append(p)
                if failing and PARSE_RE.search(res):
                    bump(-10, "edit does not parse")
            if stage == "verify":
                st.edits_since_check = 0
                st.turns_since_check = 0
                st.test_edits_since_check = st.product_edits_since_check = 0
                if not failing and not infra and not own and kind_l != "engine":   # an experiment or engine lookup that passes says nothing about the product (P1 PR2)
                    st.passes += 1
                    st.turns_since_pass = 0
            if probe:
                st.probe_fails += probe_fail              # its own probe (scratch script, eval harness error): no score
                pnames = guessed_names(res, own_names) if probe_fail and (own or scratch) else []
                st.guess_probe_open = len(pnames)         # an experiment written with made-up names is guessing too
                if pnames:
                    st.guess_names += [n for n in pnames if n not in st.guess_names]
                    st.web_since_guess = 0
                st.modifies_since_verify = 0              # ...but it did check something: no "edits without a check" nag
            elif stage == "verify":
                st.checks_run += 1
                ck = "look" if code and re.search(r"\.(screenshot|capture\w*)\s*\(", code) else check_kind(shown, args)
                st.last_check_head = " | ".join(x.strip() for x in res.strip().splitlines()[:2])[:200]
                st.behave_checks += ck == "behave"
                st.look_checks += ck == "look"
                if not failing:
                    st.smoke_passes += ck == "smoke"
                    st.first_pass_turn = st.first_pass_turn or st.turns
                st.last_check_errors = key_errors(res) if failing else []
                changed_since_pass = changed_since_pass or failing
                st.lookups_since_fail = st.edits_since_fail = 0
                names = guessed_names(res, own_names) if failing else []
                new_set = bool(names) and names != prev_guess
                st.guess_probe_open = 0
                st.guess_survivors = [n for n in names if n in prev_guess] if st.lookups_since_guess else []
                if names:
                    st.guess_same = st.guess_same + 1 if names == prev_guess else 0
                    st.web_since_guess = 0
                    st.guess_names += [n for n in names if n not in st.guess_names]
                    st.guess_blind = st.lookups_since_guess == 0          # nothing looked up since the last such check
                    st.lookups_since_guess = 0
                    prev_guess = names
                st.guess_open = len(names)
                if failing and new_set:                                   # a different set of unknown names: it is moving
                    if len(st.guess_names) > GUESS_NOTE_AT and not st.lookups_after_guess:
                        bump(GUESS_NO_LOOKUP, "unknown names again, nothing looked up")
                    else:
                        bump(GUESS_NEW, "new unknown name")
                    st.last_verify_ok = False
                elif failing and test_writing:
                    st.last_verify_ok = False                             # no drain: sand H2 lost 45 life this way on a working product
                elif failing:
                    if PARSE_RE.search(res):
                        bump(-10, "does not parse")                       # one drain per failed check, not two
                    elif st.modifies_since_verify:
                        bump(-5, "check failed after an edit")
                    st.last_verify_ok = False
                else:
                    st.passes_after_change += changed_since_pass   # an edit or a failed check came before it; the rest are re-runs
                    changed_since_pass = False            # (life is scored as before: replay showed no gain from changing it)
                    bump(+20, f"check passed ({shown})")
                    st.last_verify_ok = True
                    found = [int(n) for n in TESTS_PASSED_RE.findall(res)]
                    if found and max(found) > best_tests:
                        if best_tests:
                            bump(+10, "more tests pass")
                        best_tests = max(found)
                st.modifies_since_verify = 0
            if edit_after_check:
                st.modifies_since_verify += 1
                st.edits_since_check += 1
                st.edits_since_fail += 1
            st.last_was_verify = stage == "verify" and not probe and not edit_after_check
            st.last_sig = shown
    st.strike = max(st.call_streak, st.err_streak)
    return st


def tier_for(life: int, mode: str):
    if mode != "life":
        return TIERS[0]
    for t in TIERS:
        if life >= t[0]:
            return t
    return None  # out of life


def set_think_cap(cap: int, tighten: bool = True) -> None:
    """The normal tier's thinking cap; the tight and strict tiers get half and a quarter of it.
    tighten=False keeps the full cap at every tier: Ornith was trained to think its way through failing tasks."""
    global TIERS
    floor = min(2048, cap)                       # Ornith is most confused at low life: don't starve its thinking
    tight, strict = (max(cap // 2, floor), max(cap // 4, floor)) if tighten else (cap, cap)
    TIERS = [(70, "normal", cap, 3, False), (40, "tight", tight, 3, False), (15, "strict", strict, 2, True)]


def apply_sampling(body: dict, sampling: dict, override: bool = False) -> dict:
    """Setup, not a guard act (every mode, off included). Fill: when the client names no sampling at all, use the given
    set; a client that names any sampling key keeps its own choice. Override: the given set replaces the client's
    sampling keys (omp sends temperature 0, which made every Ornith run greedy)."""
    if not sampling or not isinstance(body, dict):
        return {}
    if not override and any(k in body for k in SAMPLING_KEYS):
        return {}
    body.update(sampling)
    return dict(sampling)


# ---------------------------------------------------------------- one request
@dataclass
class Decision:
    body: dict
    stop_text: str | None = None
    log: dict = field(default_factory=dict)


NOTE_EVERY = 10          # repeat a standing note at most once per this many requests (one proxy process = one run)
_req_n = 0
_note_last: dict = {}
_note_lock = threading.Lock()


def reset_notes() -> None:
    global _req_n
    _req_n = 0
    _note_last.clear()
    _paused_ids.clear()
    _runaway_last.clear()
    _runaway_row[0] = 0
    with _ctl_lock:
        _ended.clear()


def guard_request(body: dict, mode: str, ctx_tokens: int) -> Decision:
    msgs = body.get("messages")
    if mode == "off" or not isinstance(msgs, list):
        st = assess(msgs) if isinstance(msgs, list) else State()
        log = {"mode": mode, "life": st.life, "strike": st.strike, "stages": st.stages, "action": "pass",
               "infra_errors": st.infra_errors, "infra_now": list(st.infra_batch)}
        if st.last_infra_error:
            log["last_infra_error"] = st.last_infra_error
        if st.infra_streak >= 5:                  # a dead test tool ends every arm alike (an invalid run, not a guard act)
            log["action"] = "stop_infra"
            return Decision(body, f"OrnithGuard: one of the test tools keeps failing ({st.last_infra_error[:200]}). "
                                  "This run is stopped: it is a tool problem, not the model's.", log)
        return Decision(body, None, log)
    body = json.loads(json.dumps(body))          # our own copy
    msgs = body["messages"]
    st = assess(msgs, TIERS[0][2])
    tier = tier_for(st.life, mode)
    log = {"mode": mode, "life": st.life, "strike": st.strike, "stages": st.stages,
           "life_events": st.history[-6:], "notes": [], "cut_chars": 0, "cuts": 0}

    # 1. truncation (file reads are kept whole: the model may be about to edit them; logs and outputs are cut)
    tool_idx = [i for i, m in enumerate(msgs) if m.get("role") == "tool"]
    names = {}
    looked_up = set()
    for m in msgs:
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function") or {}
            names[tc.get("id")] = stage_of(fn.get("name", ""), fn.get("arguments", ""))[1].lower()
            if lookup_kind(fn.get("name", ""), fn.get("arguments", "")) == "web" or LOCAL_LOOKUP_RE.search(str(fn.get("arguments", ""))):
                looked_up.add(tc.get("id"))
    for i in tool_idx:
        if names.get(msgs[i].get("tool_call_id")) == "read":
            continue
        t = text_of(msgs[i].get("content"))
        if len(t) > (LOOKUP_KEEP if msgs[i].get("tool_call_id") in looked_up else TRUNC_LIMIT):
            new, gone = cut(t, TRUNC_HEAD, TRUNC_TAIL)
            set_text(msgs[i], new)
            log["cuts"] += 1
            log["cut_chars"] += gone
    budget = int(TOOL_SHARE * ctx_tokens * CHARS_PER_TOKEN)
    total = sum(len(text_of(msgs[i].get("content"))) for i in tool_idx)
    for i in tool_idx[:-KEEP_RECENT] if len(tool_idx) > KEEP_RECENT else []:
        if total <= budget:
            break
        t = text_of(msgs[i].get("content"))
        new, gone = cut(t, OLD_HEAD, OLD_TAIL)
        if gone:
            set_text(msgs[i], new)
            total -= gone
            log["cuts"] += 1
            log["cut_chars"] += gone
    log["tool_chars"] = total
    log["prompt_chars"] = sum(len(text_of(m.get("content"))) for m in msgs)
    seen, sup = set(), 0
    for m in reversed(msgs):                     # results whose identical call was run again later (stale context)
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function") or {}
            k = fn.get("name", "") + "|" + norm_args(fn.get("arguments", ""))
            sup += k in seen
            seen.add(k)
    log["superseded"] = sup
    log["probe_fails"] = st.probe_fails
    log["conv"] = hashlib.sha1(next((text_of(m.get("content")) for m in msgs if m.get("role") == "user"), "").encode()).hexdigest()[:10]
    log["history_reasoning_chars"] = sum(len(m.get("reasoning_content") or m.get("reasoning") or "")
                                         for m in msgs if isinstance(m.get("reasoning_content") or m.get("reasoning") or "", str))
    log["infra_errors"] = st.infra_errors
    log["infra_now"] = list(st.infra_batch)            # broken-tool results in the latest batch (any position)
    if st.last_infra_error:
        log["last_infra_error"] = st.last_infra_error

    # out of life (mode life)
    if tier is None:
        log["action"] = "stop_life"
        files = ", ".join(st.files[-8:]) or "none"
        return Decision(body, f"OrnithGuard: out of life (life {st.life}/100). This run is stopped so a person or a stronger "
                              f"model can take over.\nFiles changed: {files}\nLast error: {st.last_error or 'none'}", log)
    _, tier_name, think_cap, strike_limit, hard = tier
    # A repeat costs life, and that cost alone must not lower the limit under a streak already running: the warning comes first
    # (sand H2: the third identical edit crossed into the strict tier and was stopped at 3 with no warning).
    strike_limit = max(strike_limit, tier_for(min(100, st.life + st.streak_cost), mode)[3])
    log["phase"] = phase_of(st)
    if PHASE_CAPS_ON:
        if log["phase"] == "plan" and tier_name == "normal":
            if think_cap >= 4096:                         # the one long think of the run may pass the normal cap;
                think_cap = PHASE_CAPS["plan"]            # an operator's lower --think-cap still wins
        else:
            think_cap = min(think_cap, PHASE_CAPS[log["phase"]])
    log["tier"] = tier_name

    # 3. loops (a tool of ours that keeps dying counts too, for runs without the tool pause)
    if st.infra_streak >= 5:
        log["action"] = "stop_infra"
        return Decision(body, f"OrnithGuard: one of the test tools keeps failing ({st.last_infra_error[:200]}). "
                              "This run is stopped: it is a tool problem, not the model's.", log)
    if st.strike > strike_limit:
        log["action"] = "stop_loop"
        return Decision(body, f"OrnithGuard: loop detected ({st.last_sig} or the same error {st.strike} times in a row). "
                              f"This run is stopped.\nFiles changed: {', '.join(st.files[-8:]) or 'none'}\n"
                              f"Last error: {st.last_error or 'none'}", log)
    log.update({"guess_errors": len(st.guess_names), "guess_names": st.guess_names[-12:], "guess_open": st.guess_open,
                "lookups": st.lookups, "lookups_after_guess": st.lookups_after_guess,
                "lookups_web": st.lookups_web, "lookups_engine": st.lookups_engine, "lookups_local": st.lookups_local,
                "lookups_web_after_guess": st.lookups_web_after_guess, "lookups_engine_after_guess": st.lookups_engine_after_guess,
                "checks_run": st.checks_run, "guess_probe_open": st.guess_probe_open, "guess_same": st.guess_same, "guess_survivors": st.guess_survivors[:6], "fence_blocks": st.fence_blocks, "smoke_passes": st.smoke_passes,
                "look_checks": st.look_checks, "behave_checks": st.behave_checks, "bash_edits": st.bash_edits, "own_probes": st.own_probes,
                "passes_after_change": st.passes_after_change, "turns_since_edit": st.turns_since_edit, "last_check_head": st.last_check_head,
                "tool_guess_names": st.tool_guess_names[-8:], "test_fails": st.test_fails,
                "lookups_empty": st.lookups_empty, "lookups_since_fail": st.lookups_since_fail,
                "omp_loop_redirects": sum(OMP_LOOP_MARK in text_of(m.get("content")) for m in msgs if m.get("role") in ("user", "system", "developer"))})
    # what the client loaded (rules, skills list, AGENTS.md, tools): lets every run show which setup it ran with
    sys_text = "".join(text_of(m.get("content")) for m in msgs if m.get("role") in ("system", "developer"))
    log.update({"sys_chars": len(sys_text), "sys_sha": hashlib.sha256(sys_text.encode("utf-8", "replace")).hexdigest()[:10],
                "tools_n": len(body.get("tools") or [])})
    log.update({"turns": st.turns, "passes": st.passes, "turns_since_pass": st.turns_since_pass,
                "edits_since_check": st.edits_since_check})
    stall_armed = st.stages["verify"] >= 3          # the guard can see this run's checks (Blender and scratch-only runs: it cannot)
    log["stall_armed"] = stall_armed
    drought_armed = st.stages["verify"] >= 2        # it has run checks in this build, then stopped running them
    log["turns_since_check"] = st.turns_since_check
    if DROUGHT_STOP_ON and drought_armed and st.turns_since_check >= DROUGHT_STOP and st.edits_since_check < UNVERIFIED_STOP:
        log["action"] = "stop_no_checks"
        log["stop_trigger"] = f"{st.turns_since_check} turns with no check of any kind (limit {DROUGHT_STOP}), {st.passes} passes so far"
        return Decision(body, f"OrnithGuard: this run is not converging ({log['stop_trigger']}). It is stopped.\n"
                              f"Files changed: {', '.join(st.files[-8:]) or 'none'}\nLast error: {st.last_error or 'none'}", log)
    if st.edits_since_check >= UNVERIFIED_STOP or (STALL_STOP_ON and stall_armed and st.turns_since_pass >= STALL_STOP):
        unverified = st.edits_since_check >= UNVERIFIED_STOP
        log["action"] = "stop_unverified" if unverified else "stop_stalled"
        log["stop_trigger"] = (f"{st.edits_since_check} edits with no check (limit {UNVERIFIED_STOP})" if unverified else
                               f"{st.turns_since_pass} turns with no passing check (limit {STALL_STOP}), {st.passes} passes so far")
        return Decision(body, f"OrnithGuard: this run is not converging ({log['stop_trigger']}). It is stopped.\n"
                              f"Files changed: {', '.join(st.files[-8:]) or 'none'}\nLast error: {st.last_error or 'none'}", log)
    notes = []
    global _req_n
    first_user = next((text_of(m.get("content")) for m in msgs if m.get("role") == "user"), "")
    conv = hashlib.sha1(first_user.encode()).hexdigest()[:10]
    agentic = any(m.get("role") == "tool" for m in msgs)
    if agentic:
        with _note_lock:
            _req_n += 1

    def nag(kind, active, text):
        """A note kind is sent when it first applies, then every NOTE_EVERY requests while it still applies.
        State is per conversation (first user message); requests with no tool results leave it alone."""
        if not agentic:
            return
        key = (conv, kind)
        with _note_lock:
            if not active:
                _note_last.pop(key, None)
                return
            last = _note_last.get(key)
            if last is None or _req_n - last >= NOTE_EVERY:
                _note_last[key] = _req_n
                if len(_note_last) > 256:                 # bounded: oldest conversations go first
                    _note_last.pop(next(iter(_note_last)))
                notes.append(text)

    if st.strike == strike_limit:
        notes.append(f"You have repeated the same step ({st.last_sig}) or hit the same error {st.strike} times. "
                     "Stop and change your approach: re-read the error, inspect the relevant file, then try something different.")
    # 4. stage gates
    if st.edits_since_check >= (UNVERIFIED_FIRM if st.checks_run else FIRST_CHECK_FIRM):
        notes.append(f"You MUST verify now: {st.edits_since_check} edits with no check. Run the build, the tests or a check "
                     f"before any further edit; at {UNVERIFIED_STOP} this run is ended.")            # every request, any tier
    elif hard and st.modifies_since_verify >= 3:
        notes.append("You MUST verify now: run the build, the tests or a check before any further edit.")   # strict tier: every time
    else:
        # before the first check, writing the first files is not a missed check (pass 11, platforms L1a turn 5)
        nag("edits", st.modifies_since_verify >= 3 and (st.stages["verify"] > 0 or st.modifies_since_verify >= 5),   # first check by 5 files (pass 18; was 10)
            f"You have made {st.modifies_since_verify} edits without a check. Verify (build, test or run) before more edits.")
    quoted = " ".join(f"[{i + 1}] {e}" for i, e in enumerate(st.last_check_errors))
    nag("failed", st.last_was_verify and st.last_verify_ok is False,
        "The last check failed. " + (f"Its output is the fact to work from. Start with: {quoted} Fix only what the error lines name, "
                                     "then run the same check again. Do not re-plan, and do not rewrite files the errors do not mention. "
                                     if quoted else "") + "Do not report the task as done until a check passes.")
    # the same unknown names failing again is a new occasion: the ten-request hold does not cover it (L5a turn 37)
    nag(f"guess:{st.guess_same}", len(st.guess_names) >= GUESS_NOTE_AT and (
        (st.guess_open > 0 and st.guess_blind and not st.lookups_since_guess)
        or (st.guess_probe_open > 0 and not st.web_since_guess)),
        f"The checks have now reported {len(st.guess_names)} names that do not exist in the version of the engine or library "
        "installed here. That means you are guessing. Stop guessing: before you use a class, method, property or constant you "
        "are not certain of, look it up first. Use the skills, rules or notes you were given if one covers it; otherwise search the "
        "web for the official documentation of this exact version (you have a web search tool). Asking the engine itself only "
        "tells you a name is missing, not what to use in its place. Then write the code.")
    nag(f"tool_guess:{len(st.tool_guess_names)}", st.tool_guess_open and len(st.tool_guess_names) >= TOOL_GUESS_NOTE_AT,
        f"Your own check code has now called {len(st.tool_guess_names)} things the tool does not have ("
        + ", ".join(st.tool_guess_names[-3:]) + "). That is guessing at how the tool works, and a check that breaks tells you "
        "nothing about your work. Before the next call, read the tool's description or its help, or ask the tool what it offers. "
        "Then write the check.")
    nag(f"guess_again:{len(st.guess_names)}", st.guess_open > 0 and bool(st.guess_survivors),
        "You looked things up, and the check still reports the same unknown name" + ("s" if len(st.guess_survivors) > 1 else "")
        + ": " + ", ".join(st.guess_survivors[:3]) + ". What you found was not applied there. For each one, find in the "
        "documentation for this exact version what is used in its place, then change every line that uses it and run the check.")
    nag("apply", st.last_verify_ok is False and st.lookups_since_fail >= APPLY_AFTER and not st.edits_since_fail,
        f"You have looked things up {st.lookups_since_fail} times since the last failed check and changed nothing yet. "
        "Use what you found: change the file the errors name, then run the check.")
    nag("play", st.smoke_passes >= PLAY_MIN_SMOKE and not st.behave_checks and st.last_verify_ok is not False
        and st.turns - st.first_pass_turn >= PLAY_NOTE_AFTER,
        "The project starts without errors. That shows it loads, not that it works. Now check each requirement in the task by "
        "using it the way a user would. First see whether one of your tools can do that. If none can, write a small test of "
        "your own that performs the steps, lets it run, and prints what happened after each one. If it shows something, look "
        "at it at several moments too. Fix what does not work before you finish.")
    nag("drought", drought_armed and st.turns_since_check >= DROUGHT_NOTE,
        f"You have not run a check for {st.turns_since_check} turns. Run the main check now and work from its result."
        + (f" At {DROUGHT_STOP} turns this run is ended." if DROUGHT_STOP_ON else ""))
    nag("stall", stall_armed and STALL_NOTE <= st.turns_since_pass,
        f"No check has passed for {st.turns_since_pass} turns. Stop the current line of work: run the main check, pick the "
        f"first requirement that fails and fix only that." + (f" At {STALL_STOP} turns this run is ended." if STALL_STOP_ON else ""))
    nag("tight", mode == "life" and tier_name == "tight",
        f"strata-guard life {st.life}/100: progress has stalled; prefer a different approach over retrying.")
    if notes and msgs:
        note = "\n\n[strata-guard] " + " ".join(notes)
        last = msgs[-1]
        if last.get("role") in ("tool", "user"):
            set_text(last, text_of(last.get("content")) + note)
        else:
            msgs.append({"role": "user", "content": note.strip()})
        log["notes"] = notes

    # 1. thinking cap
    # the firm verify note was ignored: for one turn, offer no editing tools (bash, read and the check tools stay)
    firm_at = UNVERIFIED_FIRM if st.checks_run else FIRST_CHECK_FIRM
    ignored = st.edits_since_check - firm_at
    if WITHHOLD_ON and ignored >= WITHHOLD_AFTER and isinstance(body.get("tools"), list):
        kept = [t for t in body["tools"]
                if not (isinstance(t, dict) and str((t.get("function") or {}).get("name", t.get("name", ""))).lower() in MODIFY_TOOLS)]
        if kept and len(kept) < len(body["tools"]):
            log["tools_withheld"] = len(body["tools"]) - len(kept)
            body["tools"] = kept
    asked = body.get("reasoning_budget_tokens")
    if not isinstance(asked, int) or asked <= 0 or asked > think_cap:
        body["reasoning_budget_tokens"] = think_cap
    log["think_cap"] = body["reasoning_budget_tokens"]
    log["action"] = "guarded"
    return Decision(body, None, log)


def conv_id(messages) -> str:
    """One id per conversation: its first user message."""
    return hashlib.sha1(next((text_of(m.get("content")) for m in messages or []
                              if isinstance(m, dict) and m.get("role") == "user"), "").encode()).hexdigest()[:10]


# ---------------------------------------------------------------- synthetic answers
def final_json(model: str, text: str) -> bytes:
    return json.dumps({"id": "guard-" + str(int(time.time() * 1000)), "object": "chat.completion", "created": int(time.time()),
                       "model": model, "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                                                    "finish_reason": "stop"}],
                       "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}).encode()


def final_sse(model: str, text: str) -> bytes:
    base = {"id": "guard-" + str(int(time.time() * 1000)), "object": "chat.completion.chunk", "created": int(time.time()), "model": model}
    chunks = [
        {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]},
        {**base, "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]},
        {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    ]
    return b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks) + b"data: [DONE]\n\n"


# ---------------------------------------------------------------- live control (no restart, no lost run)
# A JSON file the proxy reads before every chat request. Write it with run-guard.sh (hold, resume, note, end).
#   {"hold": true}                                   requests wait (the model sees nothing) until hold is false
#   {"note": {"id": "n1", "text": "..."}}            appended once to the next agent request: an INTERVENTION
#   {"end": {"id": "e1", "reason": "..."}}           the next request gets a clean synthetic stop: an INTERVENTION
#   {"mode": "off|guard|life"}                       switch mode from the next request on: an INTERVENTION
# Every log line carries "interventions" (the count so far), so analysis can drop or flag those runs.
_ctl_lock = threading.Lock()
_ctl_applied: set = set()
try:
    GUARD_SHA = hashlib.sha256(open(__file__, "rb").read()).hexdigest()[:12]   # the exact guard code this process runs
except OSError:
    GUARD_SHA = "unknown"
# A run that was ended stays ended (H2 diorama: the client kept sending requests after the stop reply and the model worked on).
# Empty, or the first stop of this run: every later request gets the same reply and none reaches the model.
# Held in memory only: a fresh guard process (run-guard.sh start) begins clean.
_ended: dict = {}
_status = {"requests": 0, "interventions": 0, "holding": False, "last": None, "started": time.time(), "guard_sha": GUARD_SHA}


def read_control(path: str) -> dict:
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def append_note(body: dict, text: str) -> None:
    msgs = body.get("messages") or []
    if msgs and isinstance(msgs[-1], dict) and msgs[-1].get("role") in ("tool", "user"):
        set_text(msgs[-1], text_of(msgs[-1].get("content")) + "\n\n[operator] " + text)


_runaway_row = [0]                 # answers cut for repetition in a row, this run
_runaway_last: dict = {}           # conversation -> the repetition its last answer was cut for (told once, on the next request)


def runaway_note(ran: dict) -> str:
    return (f"Your last output was cut off by the guard: its {ran.get('where', 'answer')} had turned into the same "
            f"{ran.get('period', '?')} characters repeated over and over (more than {ran.get('run_chars', 0)} characters of it). "
            "Nothing from that output was run. It was not a size limit. Do that step again, and keep it short.")


_paused_ids: set = set()          # tool_call ids the tool pause already fired for
_prefix_last: dict = {}            # conversation -> per-message hashes of the last forwarded prompt


def prefix_change(msgs: list, conv) -> dict:
    """Where this prompt first differs from the last one forwarded for the same conversation. A change near the top
    (the system prompt) makes Strata re-read everything (a full prompt-cache miss); a change at the end costs little."""
    hs = [hashlib.sha1(json.dumps(m, sort_keys=True, default=str).encode()).hexdigest()[:10] for m in msgs]
    sizes = [len(json.dumps(m, default=str)) for m in msgs]
    out = {"sys_hash": hs[0] if hs else None}
    with _ctl_lock:
        prev = _prefix_last.get(conv)
        _prefix_last[conv] = hs
        if len(_prefix_last) > 64:
            _prefix_last.pop(next(iter(_prefix_last)))
    if prev:
        k = next((j for j, (a, b) in enumerate(zip(prev, hs)) if a != b), None)
        if k is not None:
            out["prefix_diff_msg"] = k                    # 0 = the system prompt changed
            out["prefix_diff_chars"] = sum(sizes[:k])     # roughly how much was still the same
    return out


# Runaway output (fp16 diorama H3: one edit call whose arguments became "+\\" and a newline, repeated for 32,768 tokens and 474 s,
# until the server's own length limit). In 5,615 recorded turns no honest answer holds a run of 400 characters that repeats
# with a period of 256 or less; the cut is at 2,000.
RUNAWAY_CHARS = 2000                          # characters of pure repetition before the answer is cut
RUNAWAY_PERIOD = 256                          # the longest repeating unit looked for
RUNAWAY_ON = True
# The client sends no max_tokens, so the server's own 32,768 applies. The largest honest answer in 5,624 recorded turns is
# 15,520 tokens (one whole page in a single write), plus a thinking budget of at most 4,096: the ceiling is only a backstop
# for what the repetition watch cannot see.
MAX_TOKENS_DEFAULT = 24576


def periodic_tail(s: str, max_p: int = RUNAWAY_PERIOD, probe: int = 192) -> tuple:
    """(length, period) of the run at the end of s that repeats with a period of at most max_p; (0, 0) if there is none."""
    n = len(s)
    if n < probe * 2:
        return (0, 0)
    for p in range(1, max_p + 1):
        if s[n - probe:] != s[n - probe - p:n - p]:
            continue
        i = n - probe - 1
        while i - p >= 0 and s[i] == s[i - p]:
            i -= 1
        return (n - 1 - i + p, p)                 # the smallest period is the unit
    return (0, 0)


# Long units (pass 29). The watch above only sees units of up to 256 characters. Koda PR #1520 (lijunzh/koda, loop_guard.rs
# ReplyRepetition, with rules taken from qwen-code) reports an Ornith reply that repeated a 459-character paragraph about 900
# times, 415K characters, and catches it with "one 50-character window seen five times at exactly the same stride, over at
# least 1,000 characters". Koda skips code and never checks tool-call arguments; this guard does check them (H3 was one), so
# the rule here is stricter: the whole unit must repeat exactly, four times over, not one window of it.
RUNAWAY_LONG_PERIOD = 3000                    # the longest unit looked for
RUNAWAY_LONG_REPEATS = 4                      # exact copies in a row, and at least RUNAWAY_CHARS of them
RUNAWAY_STOP = 3                              # cut answers in a row before the run is ended (Koda ends the turn at 5)


def long_periodic_tail(s: str, probe: int = 64) -> tuple:
    """(length, period) of the run at the end of s that repeats exactly with a unit longer than RUNAWAY_PERIOD; (0, 0) if none.
    The unit is found from the nearest earlier copy of the last characters, then checked character by character."""
    n = len(s)
    if n < 2 * RUNAWAY_PERIOD:
        return (0, 0)
    last = s[n - probe:]
    if len(set(last)) < 4:                                # a run of spaces or dashes is not a unit
        return (0, 0)
    end = n - 1
    for _ in range(12):                                   # earlier copies, nearest first: a unit may hold the same words twice
        at = s.rfind(last, 0, end)
        if at < 0:
            break
        p = n - probe - at
        if p > RUNAWAY_LONG_PERIOD:
            break
        if p > RUNAWAY_PERIOD:
            i = n - 1
            while i - p >= 0 and s[i] == s[i - p]:
                i -= 1
            if n - 1 - i >= p:                            # the whole unit before it is the same: this is the period
                return (n - 1 - i + p, p)
        end = at + probe - 1
    return (0, 0)


class RepeatWatch:
    """Watches one stream (the answer, the thinking, or one tool call's arguments) for output that has become pure repetition."""
    def __init__(self, limit: int = 0, step: int = 256):
        self.limit, self.step = limit or RUNAWAY_CHARS, step
        self.tail, self.since, self.total = "", 0, 0

    def feed(self, text: str):
        if not text:
            return None
        self.total += len(text)
        self.tail = (self.tail + text)[-(RUNAWAY_LONG_REPEATS * RUNAWAY_LONG_PERIOD + 512):]
        self.since += len(text)
        if self.since < self.step or len(self.tail) < self.limit:
            return None
        self.since = 0
        run, period = periodic_tail(self.tail[-(self.limit + RUNAWAY_PERIOD + 512):])
        if run >= self.limit and run >= 8 * period:
            return {"run_chars": run, "period": period, "unit": self.tail[-period:][:80], "at_chars": self.total}
        run, period = long_periodic_tail(self.tail)
        if run >= self.limit and run >= RUNAWAY_LONG_REPEATS * period:
            return {"run_chars": run, "period": period, "unit": self.tail[-period:][:80], "at_chars": self.total}
        return None


class Telemetry:
    """Reads the upstream answer as it is relayed: time to first byte, finish reason, usage, tool calls, sizes."""
    def __init__(self, t0, sse: bool = True):
        self.t0, self.first, self.lines, self.buf, self.sse, self.buf_len = t0, None, 0, [], sse, 0
        self.info = {"tool_calls": [], "content_chars": 0, "reasoning_chars": 0, "args_chars": 0}
        self.watch, self.runaway, self.last_id, self.last_model = {}, None, "", ""

    def _watch(self, key, text):
        if not RUNAWAY_ON or not getattr(self, "watching", True) or self.runaway or not text:
            return
        hit = self.watch.setdefault(key, RepeatWatch()).feed(text)
        if hit:
            self.runaway = dict(hit, where=key if isinstance(key, str) else "tool arguments")
            self.info["runaway"] = self.runaway

    def feed(self, line: bytes):
        if self.first is None:
            self.first = time.time()
        self.lines += 1
        if self.sse:
            if line.startswith(b"data: ") and not line.startswith(b"data: [DONE]"):
                self._chunk(json.loads(line[6:]))
        elif self.buf_len < 4_000_000:                 # a plain JSON answer: keep it (bounded) to read at the end
            self.buf.append(line)
            self.buf_len += len(line)

    def _chunk(self, c):
        if not isinstance(c, dict):
            return
        if c.get("usage"):
            self.info["usage"] = c["usage"]
        self.last_id, self.last_model = c.get("id") or self.last_id, c.get("model") or self.last_model
        for ch in c.get("choices") or []:
            if not isinstance(ch, dict):
                continue
            d = ch.get("delta") or ch.get("message") or {}
            if not isinstance(d, dict):
                continue
            self.info["content_chars"] += len(d.get("content") or "") if isinstance(d.get("content"), str) else 0
            self._watch("answer", d.get("content") if isinstance(d.get("content"), str) else "")
            rc = d.get("reasoning_content") or d.get("reasoning") or ""
            if isinstance(rc, str):
                self.info["reasoning_chars"] += len(rc)
                self._watch("thinking", rc)
                self._tail = (getattr(self, "_tail", "") + rc)[-200:]
                if self.CAP_MARK in self._tail:
                    self.info["cap_hit"] = True
            for tc in d.get("tool_calls") or []:
                fn_ = (tc.get("function") or {}) if isinstance(tc, dict) else {}
                name = fn_.get("name")
                if name:
                    self.info["tool_calls"].append(name)
                a_ = fn_.get("arguments")
                if isinstance(a_, str) and a_:
                    self.info["args_chars"] += len(a_)
                    self._watch(("args", tc.get("index", 0)), a_)
            if ch.get("finish_reason"):
                self.info["finish_reason"] = ch["finish_reason"]

    CAP_MARK = "thought about this long enough"     # what Strata appends when the thinking budget runs out

    def result(self) -> dict:
        if self.buf:                                   # a plain JSON answer
            try:
                self._chunk(json.loads(b"".join(self.buf)))
            except ValueError:
                pass
        out = dict(self.info)
        u = out.get("usage") or {}
        if isinstance(u, dict):
            det = u.get("prompt_tokens_details") if isinstance(u.get("prompt_tokens_details"), dict) else {}
            cached = det.get("cached_tokens", u.get("cache_read_tokens", u.get("cached_tokens")))
            if cached is not None:
                out["cached_prompt_tokens"] = cached
                if u.get("prompt_tokens"):
                    out["cache_miss"] = cached == 0 and u["prompt_tokens"] > 2000
        if self.first is not None:
            out["ttfb_seconds"] = round(self.first - self.t0, 2)
        return out


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "strata-guard/1"
    cfg: argparse.Namespace

    def log_message(self, format, *args):  # quiet
        pass

    def _upstream(self, method: str, body: bytes | None):
        url = self.cfg.upstream.rstrip("/") + self.path
        headers = {k: v for k, v in self.headers.items() if k.lower() in ("content-type", "authorization", "accept")}
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        return urllib.request.urlopen(req, timeout=self.cfg.timeout)

    def _tool_pause(self, rec: dict, what: str):
        """One of OUR tools just broke (MCP server, screenshot, browser eval). Hold this build before the model's next
        step, raise an alert file, and wait for the operator: fix the tool, then `run-guard.sh resume` (optionally
        `run-guard.sh note "the tool is fixed, call it again"` first: that is a logged intervention), or end the arm."""
        alert = (self.cfg.control or "/tmp/strata-guard") + ".toolbroken"
        info = {"ts": time.time(), "run": self.cfg.run, "tool_error": what}
        try:
            with open(alert, "w", encoding="utf-8") as f:
                json.dump(info, f)
            if getattr(self.cfg, "hold_file", ""):
                open(getattr(self.cfg, "hold_file"), "a").close()      # stops the build's cap clock
            d = read_control(self.cfg.control)
            d["hold"] = True
            tmp = self.cfg.control + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f)
            os.replace(tmp, self.cfg.control)
        except OSError:
            return "no_alert"                             # can't raise the alert: don't block the run
        h0 = time.time()
        outcome = "resumed"
        with _ctl_lock:
            _status["holding"] = "tool broken: " + what[:80]
        limit = getattr(self.cfg, "tool_pause_max", 300)
        while read_control(self.cfg.control).get("hold") is True:
            if time.time() - h0 >= limit:
                outcome = "expired"
                break
            if self._client_gone():
                outcome = "client_gone"
                break
            time.sleep(2)
        with _ctl_lock:
            _status["holding"] = False
        rec["held_seconds"] = round(rec.get("held_seconds", 0) + time.time() - h0, 1)
        rec["hold"] = "tool broken"
        rec["tool_error"] = what[:200]
        rec["tool_pause"] = outcome
        # leave nothing behind that would hold the next step or stop the cap clock
        try:
            d = read_control(self.cfg.control)
            if d.get("hold") is True:
                d["hold"] = False
                tmp = self.cfg.control + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(d, f)
                os.replace(tmp, self.cfg.control)
            if getattr(self.cfg, "hold_file", ""):
                try:
                    os.remove(self.cfg.hold_file)
                except OSError:
                    pass
            if outcome == "resumed":
                os.remove(alert)
            else:                                         # keep the evidence for the operator
                os.replace(alert, alert + "." + outcome)
        except OSError:
            pass
        return outcome

    def _client_gone(self) -> bool:
        """True when the client (omp) has closed its side: then nothing should be sent to Strata for it."""
        import select
        import socket
        try:
            r, _, _ = select.select([self.connection], [], [], 0)
            return bool(r) and self.connection.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True

    def _upstream_patient(self, body: bytes, rec: dict):
        """POST upstream; if the model server is unreachable (stopped or restarting), wait and resend, so the
        build is not lost. Only before any byte was sent to the client, and only for connection failures or 502/503."""
        waited, tries, dropped, t = 0.0, 0, 0, time.time()
        while True:
            if self._client_gone():
                raise ConnectionAbortedError("client closed the connection before the request was sent")
            try:
                return self._upstream("POST", body)
            except urllib.error.HTTPError as e:
                if e.code not in (502, 503) or waited >= self.cfg.retry_max:
                    raise
                err = f"HTTP {e.code}"
            except (urllib.error.URLError, ConnectionError, http.client.HTTPException) as e:
                reason = getattr(e, "reason", e)
                if isinstance(reason, TimeoutError) or waited >= self.cfg.retry_max:
                    raise
                if not isinstance(reason, ConnectionRefusedError):
                    dropped += 1                          # Strata took the request and died: it may be this request
                    if dropped > 3:
                        raise
                err = f"{type(e).__name__}: {e}"[:120]
            tries += 1
            rec["upstream_retries"], rec["upstream_last_error"] = tries, err
            with _ctl_lock:
                _status["holding"] = "upstream down"
            time.sleep(5)
            waited = time.time() - t
            rec["held_seconds"] = round(rec.get("held_seconds", 0) + 5, 1)
            with _ctl_lock:
                _status["holding"] = False

    def _relay(self, resp, tele: Telemetry | None = None):
        self._sent = True
        self.send_response(resp.status)
        for k, v in resp.headers.items():
            if k.lower() in ("content-type", "cache-control"):
                self.send_header(k, v)
        self.send_header("Connection", "close")
        self.end_headers()
        while True:
            line = resp.readline()
            if not line:
                break
            if tele is not None:
                try:
                    tele.feed(line)
                except Exception:  # noqa: BLE001  telemetry must never touch the stream
                    tele = None
            if tele is not None and tele.runaway and tele.sse:
                # Pure repetition: stop reading (closing the connection is how the server is told to stop generating) and end
                # the stream the way a length stop ends, which every client already handles as "cut off, not run".
                end = {"id": tele.last_id or "guard-cut", "object": "chat.completion.chunk", "created": int(time.time()),
                       "model": tele.last_model, "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]}
                tele.info["finish_reason"] = "length"
                tele.info["cut_by_guard"] = True
                try:
                    resp.close()
                except Exception:  # noqa: BLE001
                    pass
                self.wfile.write(b"\n" + b"data: " + json.dumps(end).encode() + b"\n\ndata: [DONE]\n\n")
                self.wfile.flush()
                break
            self.wfile.write(line)
            self.wfile.flush()

    def _error(self, e):
        if getattr(self, "_sent", False):        # a response already started (mid-stream failure): just close
            self.close_connection = True
            return
        self._sent = True
        if isinstance(e, urllib.error.HTTPError):
            data = e.read()
            self.send_response(e.code)
            self.send_header("Content-Type", e.headers.get("Content-Type", "application/json"))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            data = json.dumps({"error": {"message": f"OrnithGuard: upstream unreachable: {e}"}}).encode()
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    def _json(self, code: int, obj: dict):
        data = json.dumps(obj, default=str).encode()
        self._sent = True
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.rstrip("/") == "/guard/status":
            with _ctl_lock:
                st = dict(_status)
            if _writer is not None:
                st.update({"log_dropped": _writer.dropped, "log_errors": _writer.errors, "log_last_error": _writer.last_error,
                           "log_queue": _writer.q.qsize()})
            if _capture is not None:
                st.update({"capture_saved": _capture.saved, "capture_skipped": _capture.skipped, "capture_errors": _capture.errors,
                           "capture_last_error": _capture.last_error, "capture_dir": _capture.dir})
            else:
                st["capture_dir"] = None
            with _ctl_lock:
                st["ended"] = ({"action": _ended["action"], "since": _ended["since"], "stopped_after": _ended["count"]}
                               if _ended else None)
            st.update({"mode": self.cfg.mode, "run": self.cfg.run, "control": self.cfg.control,
                       "control_now": read_control(self.cfg.control), "uptime_seconds": round(time.time() - st["started"])})
            return self._json(200, st)
        try:
            with self._upstream("GET", None) as r:
                self._relay(r)
        except Exception as e:  # noqa: BLE001
            self._error(e)

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if not self.path.rstrip("/").endswith("/chat/completions"):
            try:
                with self._upstream("POST", raw) as r:
                    self._relay(r)
            except Exception as e:  # noqa: BLE001
                self._error(e)
            return
        t0 = time.time()
        self._sent = False
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = None
        rec = {"ts": round(t0, 3), "run": self.headers.get("X-Guard-Run") or self.cfg.run, "path": self.path,
               "guard_sha": GUARD_SHA}
        try:
            with _ctl_lock:                               # an ended run stays ended: before any hold, so it never waits
                ended = None
                if _ended and isinstance(body, dict):
                    _ended["count"] += 1
                    ended = dict(_ended)
            # live control: hold first (the model sees nothing), then one-off interventions
            ctl = read_control(self.cfg.control)
            if ctl.get("hold") is True and not ended:
                h0 = time.time()
                with _ctl_lock:
                    _status["holding"] = "operator hold"
                while read_control(self.cfg.control).get("hold") is True and time.time() - h0 < self.cfg.retry_max:
                    if self._client_gone():
                        break
                    time.sleep(2)
                with _ctl_lock:
                    _status["holding"] = False
                rec["held_seconds"] = round(time.time() - h0, 1)
                rec["hold"] = "operator"
                ctl = read_control(self.cfg.control)
            mode = self.cfg.mode
            iv = []
            with _ctl_lock:
                if ctl.get("mode") in ("off", "guard", "life") and ctl["mode"] != self.cfg.mode:
                    self.cfg.mode = ctl["mode"]           # the file states the mode to be in; each change is one intervention
                    iv.append(f"mode->{ctl['mode']}")
                mode = self.cfg.mode
                agentic = isinstance(body, dict) and any(isinstance(m, dict) and m.get("role") == "tool"
                                                         for m in body.get("messages") or [])
                if self._client_gone() or ended:
                    agentic = False                       # it will not be answered (or the run is over): don't use up a note or an end
                note = ctl.get("note") if isinstance(ctl.get("note"), dict) else None
                take_note = bool(note and agentic and note.get("text") and ("note", note.get("id")) not in _ctl_applied)
                if take_note:
                    _ctl_applied.add(("note", note.get("id")))
                    iv.append(f"note:{note.get('id')}")
                end = ctl.get("end") if isinstance(ctl.get("end"), dict) else None
                take_end = bool(end and agentic and ("end", end.get("id")) not in _ctl_applied)
                if take_end:
                    _ctl_applied.add(("end", end.get("id")))
                    iv.append(f"end:{end.get('id')}")
                _status["interventions"] += len(iv)
                _status["requests"] += 1
                rec["interventions"] = _status["interventions"]
            if iv:
                rec["intervention"] = iv
            rec["mode"] = mode

            if not isinstance(body, dict):
                dec, out = None, raw
            elif ended:                                   # no upstream call, no scoring: the same reply as when it was ended
                dec, out = Decision(body, ended["text"], {}), raw
                rec.update({"action": "stopped_after_end", "ended_by": ended["action"], "stopped_count": ended["count"],
                            "conv": conv_id(body.get("messages")), "messages": len(body.get("messages") or [])})
            else:
                client = {k: body[k] for k in SAMPLING_KEYS if k in body}
                added = apply_sampling(body, getattr(self.cfg, "sampling", None) or {},
                                       override=getattr(self.cfg, "sampling_override", False))
                if added:
                    rec["sampling_client"] = client
                    rec["sampling_added"] = added
                try:
                    dec = guard_request(body, mode, self.cfg.ctx)
                    rec.update(dec.log)
                    rec["mode"] = mode
                except Exception as e:  # noqa: BLE001  a guard bug must never block the run: pass the request through
                    dec = Decision(json.loads(json.dumps(body)), None, {})
                    rec["action"], rec["guard_error"] = "pass_guard_error", f"{type(e).__name__}: {e}"[:200]
                fresh = [i for i in dec.log.get("infra_now") or [] if i not in _paused_ids]
                if fresh and getattr(self.cfg, "pause_on_tool_error", False):
                    _paused_ids.update(fresh)             # pause once per broken result, not again on a resend
                    outcome = self._tool_pause(rec, dec.log.get("last_infra_error", ""))
                    if outcome == "expired":
                        dec = Decision(dec.body, "OrnithGuard: a test tool broke and nobody resumed the run in time. "
                                                 f"This run is ended as a tool problem, not the model's ({dec.log.get('last_infra_error', '')[:160]}).",
                                       dict(dec.log, action="stop_infra"))
                        rec["action"] = "stop_infra"
                    ctl = read_control(self.cfg.control)  # a note or an end may have been queued during the pause
                    end = ctl.get("end") if isinstance(ctl.get("end"), dict) else None
                    with _ctl_lock:
                        if not take_end and end and ("end", end.get("id")) not in _ctl_applied:
                            _ctl_applied.add(("end", end.get("id")))
                            take_end = True
                            _status["interventions"] += 1
                            rec["interventions"] = _status["interventions"]
                            rec.setdefault("intervention", []).append(f"end:{end.get('id')}")
                    note = ctl.get("note") if isinstance(ctl.get("note"), dict) else None
                    with _ctl_lock:
                        if not take_note and note and note.get("text") and ("note", note.get("id")) not in _ctl_applied:
                            _ctl_applied.add(("note", note.get("id")))
                            take_note = True
                            _status["interventions"] += 1
                            rec["interventions"] = _status["interventions"]
                            rec.setdefault("intervention", []).append(f"note:{note.get('id')}")
                if take_note:
                    append_note(dec.body, note["text"])
                if take_end:
                    dec = Decision(dec.body, f"OrnithGuard: run ended by the operator ({end.get('reason') or 'no reason given'}).",
                                   dict(dec.log, action="stop_operator"))
                    rec["action"] = "stop_operator"
                b = dec.body
                conv = hashlib.sha1(next((text_of(m.get("content")) for m in b.get("messages") or []
                                          if isinstance(m, dict) and m.get("role") == "user"), "").encode()).hexdigest()[:10]
                rec["conv"] = conv                        # every mode, so side requests never look like a prompt change
                rec.update(prefix_change(b.get("messages") or [], conv))
                rec.update({"messages": len(b.get("messages") or []), "stream": bool(b.get("stream")),
                            "max_tokens": b.get("max_tokens"), "budget_sent": b.get("reasoning_budget_tokens"),
                            "sampling_sent": {k: b[k] for k in SAMPLING_KEYS if k in b}})
                msgs_ = b.get("messages") or []
                if (mode != "off" and agentic and msgs_ and isinstance(msgs_[-1], dict) and msgs_[-1].get("role") in ("tool", "user")):
                    with _ctl_lock:                       # kept until a request of the run itself can carry it (not a title request)
                        ran = _runaway_last.pop(conv, None)
                    if ran:                               # the fact, once: the client only says "output limit", which is not the cause
                        set_text(msgs_[-1], text_of(msgs_[-1].get("content")) + "\n\n[strata-guard] " + runaway_note(ran))
                        rec["notes"] = (rec.get("notes") or []) + [runaway_note(ran)]
                cap_out = getattr(self.cfg, "max_tokens", MAX_TOKENS_DEFAULT)
                if cap_out and mode != "off":             # a ceiling, not a default: omp sends max_completion_tokens 32768 itself
                    keys = [k for k in ("max_tokens", "max_completion_tokens") if isinstance(b.get(k), int) and b[k] > 0]
                    if not keys:
                        b["max_tokens"] = cap_out
                        rec["max_tokens_added"] = cap_out
                    for k in keys:
                        if b[k] > cap_out:
                            rec["max_tokens_lowered"] = {"key": k, "from": b[k], "to": cap_out}
                            b[k] = cap_out
                    rec["max_tokens"] = min([b[k] for k in keys] or [cap_out])
                out = json.dumps(b).encode()
                if _capture is not None:                      # a copy for offline probes; never waits, never raises
                    why = _capture.reason(b, rec)
                    if why:
                        rec["captured"] = why
                        _capture.offer(why, out, rec, self.headers)

            if dec is not None and dec.stop_text:
                if str(rec.get("action", "")).startswith("stop_"):
                    with _ctl_lock:
                        if not _ended:
                            _ended.update(text=dec.stop_text, action=rec["action"], since=round(time.time(), 3), count=0)
                model = body.get("model", "")
                data = final_sse(model, dec.stop_text) if body.get("stream") else final_json(model, dec.stop_text)
                self._sent = True
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream" if body.get("stream") else "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                with self._upstream_patient(out, rec) as r:
                    rec["upstream_status"] = r.status
                    tele = Telemetry(time.time(), "event-stream" in (r.headers.get("Content-Type") or ""))
                    tele.watching = mode != "off"         # off is a baseline arm: nothing is cut, added or said
                    self._relay(r, tele)
                rec["response"] = tele.result()
                if tele.info.get("cut_by_guard") and rec.get("conv"):   # only an answer that really was cut is spoken of
                    with _ctl_lock:
                        _runaway_last[rec["conv"]] = dict(tele.runaway)
                        _runaway_row[0] += 1
                        rec["runaway_in_a_row"] = _runaway_row[0]
                        if _runaway_row[0] >= RUNAWAY_STOP and not _ended:   # it cannot get out of it: end the run (sticky)
                            _ended.update(text=f"OrnithGuard: the last {_runaway_row[0]} answers in a row turned into "
                                               "repetition and were cut. This run is stopped so a person or a stronger model can take over.",
                                          action="stop_runaway", since=round(time.time(), 3), count=0)
                            rec["action"] = "stop_runaway"
                elif agentic and tele.info.get("finish_reason") in ("stop", "tool_calls"):
                    with _ctl_lock:
                        _runaway_row[0] = 0               # an answer of the run itself came through whole
        except Exception as e:  # noqa: BLE001
            rec["error"] = f"{type(e).__name__}: {e}"[:200]
            try:
                self._error(e)
            except Exception:  # noqa: BLE001  the client went away
                pass
        finally:
            rec["seconds"] = round(time.time() - t0, 2)
            with _ctl_lock:
                _status["last"] = {k: rec.get(k) for k in ("ts", "life", "tier", "action", "seconds", "error")}
            if self.cfg.log:
                log_line(self.cfg.log, rec)              # never blocks the model's request (see LogWriter)


_log_lock = threading.Lock()
SAMPLING_KEYS = ("temperature", "top_p", "top_k", "min_p", "presence_penalty", "frequency_penalty",
                 "repetition_penalty", "repeat_penalty", "seed")   # what the client asked for; {} means Strata's card defaults


class LogWriter:
    """Telemetry must never slow or break the run. Lines go into a bounded queue; one background thread writes them.
    If the disk is slow, full or gone, the request path does not wait: lines past the queue limit are dropped and
    counted, write errors are counted, and the proxy keeps serving."""
    def __init__(self, limit: int = 5000):
        import queue
        self.q = queue.Queue(maxsize=limit)
        self.dropped = self.errors = 0
        self.last_error = ""
        threading.Thread(target=self._run, daemon=True).start()

    def put(self, path: str, rec: dict):
        try:
            self.q.put_nowait((path, json.dumps(rec, default=str) + "\n"))
        except Exception:  # noqa: BLE001  queue full (disk stuck) or an odd record: drop it, never wait
            self.dropped += 1

    def _run(self):
        while True:
            path, line = self.q.get()
            try:
                with open(path, "a", encoding="utf-8") as f:
                    f.write(line)
            except Exception as e:  # noqa: BLE001
                self.errors += 1
                self.last_error = f"{type(e).__name__}: {e}"[:200]
            finally:
                self.q.task_done()

    def flush(self, timeout: float = 5.0):
        t = time.time()
        while self.q.unfinished_tasks and time.time() - t < timeout:
            time.sleep(0.02)


CAPTURE_FILES, CAPTURE_BYTES, CAPTURE_FIRST = 30, 50 * 1024 * 1024, 3
SECRET_HEADERS = ("authorization", "proxy-authorization", "x-api-key", "api-key", "cookie")


class BodyCapture:
    """Saves some forwarded request bodies for offline probes (--capture-dir): the first agent requests and each request a note
    was added to. Like the log it must never slow or break a request: a small queue, one background thread, hard limits on
    files and bytes for the run, every error swallowed and counted. Authorization and similar headers are never written."""
    def __init__(self, directory: str, files: int = CAPTURE_FILES, max_bytes: int = CAPTURE_BYTES):
        import queue
        self.dir, self.files_max, self.files_left, self.bytes_left = directory, files, files, max_bytes
        self.q = queue.Queue(maxsize=8)
        self.saved = self.skipped = self.errors = self.agent_seen = 0
        self.last_error = ""
        self.lock = threading.Lock()
        threading.Thread(target=self._run, daemon=True).start()

    def reason(self, body, rec: dict) -> str:
        """Why this request is worth keeping, or "" (called on the request thread: cheap, no I/O)."""
        try:
            if not isinstance(body, dict):
                return ""
            agent = bool(body.get("tools")) or any(isinstance(m, dict) and m.get("role") == "tool" for m in body.get("messages") or [])
            if not agent:
                return ""
            with self.lock:
                self.agent_seen += 1
                first = self.agent_seen <= CAPTURE_FIRST
            if rec.get("tools_withheld"):
                return "withheld"
            if rec.get("notes") or rec.get("intervention"):
                return "note"
            return "first" if first else ""
        except Exception:  # noqa: BLE001
            return ""

    def offer(self, why: str, out: bytes, rec: dict, headers) -> None:
        try:
            with self.lock:
                if self.files_left <= 0 or len(out) > self.bytes_left:
                    self.skipped += 1
                    return
                self.files_left -= 1
                self.bytes_left -= len(out)
                seq = self.files_max - self.files_left
            hdrs = {k: ("[redacted]" if k.lower() in SECRET_HEADERS else v) for k, v in (headers.items() if headers else [])}
            meta = {k: rec.get(k) for k in ("ts", "run", "guard_sha", "mode", "conv", "phase", "tier", "life", "messages", "notes",
                                            "intervention", "tools_withheld", "budget_sent", "edits_since_check", "checks_run",
                                            "guess_errors")}
            meta.update({"why": why, "seq": seq, "headers": hdrs})
            name = f"{re.sub(r'[^A-Za-z0-9_.-]', '_', str(rec.get('run') or 'run'))[:60]}-{seq:02d}-{why}.json"
            self.q.put_nowait((os.path.join(self.dir, name), meta, out))
        except Exception:  # noqa: BLE001  queue full, odd record: skip it, never wait
            self.skipped += 1

    def _run(self):
        while True:
            path, meta, out = self.q.get()
            try:
                os.makedirs(self.dir, exist_ok=True)
                with open(path, "wb") as f:                  # {"captured": {...}, "body": <the bytes sent to Strata>}
                    f.write(b'{"captured": ' + json.dumps(meta, default=str).encode() + b', "body": ' + out + b"}\n")
                self.saved += 1
            except Exception as e:  # noqa: BLE001
                self.errors += 1
                self.last_error = f"{type(e).__name__}: {e}"[:200]
            finally:
                self.q.task_done()

    def flush(self, timeout: float = 5.0):
        t = time.time()
        while self.q.unfinished_tasks and time.time() - t < timeout:
            time.sleep(0.02)


_capture = None
_writer = None


def log_line(path: str, rec: dict):
    global _writer
    if _writer is None:
        with _log_lock:
            if _writer is None:
                _writer = LogWriter()
    if _writer.dropped or _writer.errors:
        rec["log_dropped"], rec["log_errors"] = _writer.dropped, _writer.errors
    _writer.put(path, rec)


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main(argv=None):
    ap = argparse.ArgumentParser(description="OrnithGuard: a guard proxy in front of a local model server (see the README)")
    ap.add_argument("--mode", choices=["off", "guard", "life"], default=os.environ.get("STRATA_GUARD_MODE", "life"))
    ap.add_argument("--port", type=int, default=8161)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--upstream", default="http://127.0.0.1:8160")
    ap.add_argument("--ctx", type=int, default=262144, help="the model's context in tokens (for the tool-text budget)")
    ap.add_argument("--log", default="", help="JSONL file, one line per chat request")
    ap.add_argument("--run", default="", help="a run label for the log (or the X-Guard-Run header)")
    ap.add_argument("--capture-dir", default="",
                    help=f"save some forwarded request bodies here for offline probes: the first {CAPTURE_FIRST} agent requests and each "
                         f"one a note was added to (at most {CAPTURE_FILES} files / {CAPTURE_BYTES >> 20} MB per run; secrets in headers left out)")
    ap.add_argument("--no-tighten", action="store_true", help="keep the full thinking cap at every life tier")
    ap.add_argument("--no-phase-caps", action="store_true", help="one thinking cap for the whole run (as before pass 20)")
    ap.add_argument("--withhold-edits", action="store_true",
                    help=f"after {WITHHOLD_AFTER} ignored firm verify notes, send one request without the editing tools")
    ap.add_argument("--sampling", default="", help='JSON sampling for requests that name none, e.g. '
                    '\'{"temperature":0.6,"top_p":0.95,"top_k":20}\' (Ornith model card); default: leave it to the server')
    ap.add_argument("--sampling-override", action="store_true",
                    help="--sampling replaces the client's own sampling keys instead of filling only when none are sent")
    ap.add_argument("--timeout", type=float, default=900,
                    help="seconds to wait on a silent model server before a clean 502 (longest real r1 request: 201 s)")
    ap.add_argument("--control", default="",
                    help="live control file (hold, note, end, mode); run-guard.sh passes its own; none by default")
    ap.add_argument("--pause-on-tool-error", action="store_true",
                    help="hold the build when one of our tools breaks (needs --control); writes CONTROL.toolbroken")
    ap.add_argument("--tool-pause-max", type=float, default=300,
                    help="seconds a tool pause waits for the operator before ending the arm as a tool problem (default 300)")
    ap.add_argument("--hold-file", default="", help="a file that exists while the build is held (stops the cap clock)")
    ap.add_argument("--retry-max", type=float, default=1800,
                    help="seconds to keep resending while the model server is unreachable, and the longest operator hold")
    ap.add_argument("--max-tokens", type=int, default=MAX_TOKENS_DEFAULT,
                    help="output ceiling: added when the client sends none, and a higher client value is lowered to it (0: leave the request as it is)")
    ap.add_argument("--no-runaway-cut", action="store_true", help="do not cut an answer that has become pure repetition")
    ap.add_argument("--think-cap", type=int, default=4096,
                    help="thinking cap of the normal tier in tokens (tight = half, strict = a quarter); default 4096")
    cfg = ap.parse_args(argv)
    if cfg.no_runaway_cut:
        global RUNAWAY_ON
        RUNAWAY_ON = False
    if cfg.pause_on_tool_error and not cfg.control:
        ap.error("--pause-on-tool-error needs --control")
    set_think_cap(cfg.think_cap, tighten=not cfg.no_tighten)
    global PHASE_CAPS_ON, WITHHOLD_ON
    PHASE_CAPS_ON, WITHHOLD_ON = not cfg.no_phase_caps, cfg.withhold_edits
    cfg.sampling = json.loads(cfg.sampling) if cfg.sampling else {}
    if not isinstance(cfg.sampling, dict) or any(k not in SAMPLING_KEYS for k in cfg.sampling):
        sys.exit(f"OrnithGuard: --sampling must be a JSON object using only {', '.join(SAMPLING_KEYS)}")
    global _capture
    _capture = BodyCapture(cfg.capture_dir) if cfg.capture_dir else None
    Handler.cfg = cfg
    srv = Server((cfg.host, cfg.port), Handler)
    print(f"OrnithGuard {cfg.mode} on http://{cfg.host}:{cfg.port} -> {cfg.upstream} (log: {cfg.log or 'none'}, "
          f"guard {GUARD_SHA})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
