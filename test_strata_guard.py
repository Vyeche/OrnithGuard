"""Offline checks for strata-guard (Gate B, my half). Run: python3 -m unittest test_strata_guard -v"""
import http.server
import json
import re
import os
import socketserver
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

import strata_guard as g


def call(i, name, args):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": f"c{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


def result(i, text):
    return {"role": "tool", "tool_call_id": f"c{i}", "content": text}


def convo(steps):
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "build it"}]
    for i, (name, args, out) in enumerate(steps):
        msgs += [call(i, name, args), result(i, out)]
    return msgs


EDIT = ("edit", {"path": "main.gd", "input": "x"}, "ok")
CHECK_OK = ("bash", {"command": "godot --headless --check-only"}, "All good. 5 tests passed")
CHECK_FAIL = ("bash", {"command": "npm test"}, "FAILED: expected 3 got 2\nError: assertion at line 10")


class Truncation(unittest.TestCase):
    def test_long_result_keeps_head_and_tail(self):
        big = "HEAD-LINE\n" + ("filler line\n" * 2000) + "Error: the real cause\n"
        d = g.guard_request({"messages": convo([("bash", {"command": "make"}, big)])}, "guard", 262144)
        t = d.body["messages"][-1]["content"]
        self.assertTrue(t.startswith("HEAD-LINE"))
        self.assertIn("Error: the real cause", t)
        self.assertIn("[strata-guard:", t)
        self.assertLessEqual(len(t), g.TRUNC_HEAD + g.TRUNC_TAIL + 700)   # the failed-check note now quotes the error line
        self.assertEqual(d.log["cuts"], 1)

    def test_file_reads_are_kept_whole(self):
        d = g.guard_request({"messages": convo([("read", {"path": "a"}, "y" * 20000)])}, "guard", 262144)
        self.assertEqual(len(d.body["messages"][-1]["content"]), 20000)

    def test_short_result_untouched(self):
        d = g.guard_request({"messages": convo([("read", {"path": "a"}, "short")])}, "guard", 262144)
        self.assertEqual(d.body["messages"][-1]["content"], "short")

    def test_total_budget_cuts_older_results_first(self):
        steps = [("read", {"path": f"f{i}"}, "x" * 7000) for i in range(10)]
        d = g.guard_request({"messages": convo(steps)}, "guard", ctx_tokens=20000)   # budget 28,000 chars
        tools = [m for m in d.body["messages"] if m["role"] == "tool"]
        self.assertLess(len(tools[0]["content"]), 2000)          # oldest cut hard
        self.assertEqual(len(tools[-1]["content"]), 7000)        # newest kept

    def test_input_not_mutated(self):
        msgs = convo([("bash", {"command": "make"}, "y" * 20000)])
        g.guard_request({"messages": msgs}, "guard", 262144)
        self.assertEqual(len(msgs[-1]["content"]), 20000)


class Loops(unittest.TestCase):
    def setUp(self):
        g.reset_notes()

    def test_third_identical_call_gets_a_note_fourth_stops(self):
        same = ("bash", {"command": "ls"}, "a b c")
        d3 = g.guard_request({"messages": convo([same] * 3)}, "guard", 262144)
        self.assertIsNone(d3.stop_text)
        self.assertTrue(any("repeated the same step" in n for n in d3.log["notes"]))
        d4 = g.guard_request({"messages": convo([same] * 4)}, "guard", 262144)
        self.assertIn("loop detected", d4.stop_text)
        self.assertEqual(d4.log["action"], "stop_loop")

    def test_two_identical_calls_are_fine(self):
        d = g.guard_request({"messages": convo([("bash", {"command": "ls"}, "a")] * 2)}, "guard", 262144)
        self.assertEqual(d.log["notes"], [])

    def test_same_error_three_times_with_different_calls(self):
        steps = [("bash", {"command": f"npm test -- --run {i}"}, "Error: boom at 12:00:0" + str(i)) for i in range(3)]
        d = g.guard_request({"messages": convo(steps)}, "guard", 262144)
        self.assertEqual(d.log["strike"], 3)

    def test_xd_device_name_used(self):
        st, name = g.stage_of("write", json.dumps({"path": "xd://mcp__godot_pilot_check", "content": "{}"}))
        self.assertEqual((st, name), ("verify", "mcp__godot_pilot_check"))


class Stages(unittest.TestCase):
    def setUp(self):
        g.reset_notes()

    def test_three_edits_without_check_soft_note(self):
        d = g.guard_request({"messages": convo([CHECK_OK, EDIT, ("edit", {"path": "b"}, "ok"), ("write", {"path": "c"}, "ok")])}, "guard", 262144)
        self.assertTrue(any("edits without a check" in n for n in d.log["notes"]))

    def test_failed_check_says_not_done(self):
        d = g.guard_request({"messages": convo([EDIT, CHECK_FAIL])}, "guard", 262144)
        self.assertTrue(any("last check failed" in n.lower() for n in d.log["notes"]))
        self.assertIn("[strata-guard]", d.body["messages"][-1]["content"])

    def test_zero_errors_is_not_a_failure(self):
        self.assertFalse(g.is_fail("Build finished: 0 errors, 2 warnings"))
        self.assertTrue(g.is_fail("main.gd:3 - Parse Error: Expected ')'"))


class LifeBar(unittest.TestCase):
    def setUp(self):
        g.reset_notes()

    def test_drains_on_wrong_path(self):
        st = g.assess(convo([CHECK_FAIL] * 4))              # the same failing check, nothing changed in between
        self.assertLess(st.life, 50)

    def test_normal_debugging_drains_slowly(self):
        st = g.assess(convo([EDIT, CHECK_FAIL] * 4))        # edit, still failing: the fix didn't work yet
        self.assertGreaterEqual(st.life, 60)
        st8 = g.assess(convo([EDIT, CHECK_FAIL] * 8))       # but it adds up
        self.assertLess(st8.life, 40)

    def test_refills_on_passing_checks(self):
        low = g.assess(convo([EDIT, CHECK_FAIL] * 3)).life
        up = g.assess(convo([EDIT, CHECK_FAIL] * 3 + [EDIT, CHECK_OK])).life
        self.assertEqual(up, min(100, low + 20))

    def test_tiers_tighten_thinking_cap(self):
        g.PHASE_CAPS_ON = False                              # these check the single run-wide cap
        self.addCleanup(setattr, g, "PHASE_CAPS_ON", True)
        healthy = g.guard_request({"messages": convo([EDIT, CHECK_OK])}, "life", 262144)
        self.assertEqual(healthy.body["reasoning_budget_tokens"], 4096)
        sick_steps = [CHECK_FAIL] * 3
        sick = g.guard_request({"messages": convo(sick_steps)}, "life", 262144)
        self.assertLess(sick.log["life"], 70)
        self.assertLess(sick.body["reasoning_budget_tokens"], 4096)

    def test_out_of_life_stops_with_summary(self):
        steps = []
        for i in range(11):                                 # a parse failure after each edit drains 10: out after 10
            steps += [("edit", {"path": f"f{i}.gd"}, "ok"), ("bash", {"command": f"godot --headless run{i}"}, f"SCRIPT ERROR: Parse Error at {i}")]
        d = g.guard_request({"messages": convo(steps)}, "life", 262144)
        self.assertEqual(d.log["action"], "stop_life")
        self.assertIn("out of life", d.stop_text)
        self.assertIn("f10.gd", d.stop_text)

    def test_retry_after_refusal_is_not_a_repeat(self):
        refused = ("edit", {"path": "Main.gd", "input": "PUT 283"}, "This edit anchors to lines 283 that never displayed")
        ok = ("edit", {"path": "Main.gd", "input": "PUT 283"}, "Successfully edited Main.gd")
        self.assertEqual(g.assess(convo([refused, ok])).life, 100)
        self.assertLess(g.assess(convo([ok, ok])).life, 100)

    def test_parse_failure_drains_once(self):
        st = g.assess(convo([EDIT, ("bash", {"command": "godot --headless"}, "SCRIPT ERROR: Parse Error: Identifier x")]))
        self.assertEqual(st.life, 90)

    def test_plain_chat_gets_the_cap_and_think_cap_option(self):
        g.PHASE_CAPS_ON = False                              # these check the single run-wide cap
        self.addCleanup(setattr, g, "PHASE_CAPS_ON", True)
        body = {"messages": [{"role": "user", "content": "What is 17*23?"}], "reasoning_effort": "high", "max_tokens": 9000}
        d = g.guard_request(body, "guard", 262144)
        self.assertEqual(d.body["reasoning_budget_tokens"], 4096)
        self.assertEqual((d.body["reasoning_effort"], d.body["max_tokens"]), ("high", 9000))
        try:
            g.set_think_cap(8192)
            self.assertEqual(g.guard_request(body, "guard", 262144).body["reasoning_budget_tokens"], 8192)
        finally:
            g.set_think_cap(4096)

    def test_guard_mode_never_stops_for_life(self):
        steps = []
        for i in range(8):
            steps += [("edit", {"path": f"f{i}"}, "ok"), ("bash", {"command": f"godot --headless r{i}"}, f"SCRIPT ERROR {i}")]
        d = g.guard_request({"messages": convo(steps)}, "guard", 262144)
        self.assertIsNone(d.stop_text)
        self.assertEqual(d.body["reasoning_budget_tokens"], 4096)

    def test_off_mode_passes_through_but_logs_life(self):
        body = {"messages": convo([("read", {"path": "a"}, "z" * 20000)])}
        d = g.guard_request(body, "off", 262144)
        self.assertIs(d.body, body)
        self.assertIn("life", d.log)


class FakeStrata(http.server.BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeStrata.seen.append(body)
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for part in ("Hel", "lo"):
                self.wfile.write(b'data: {"choices":[{"delta":{"content":"' + part.encode() + b'"}}]}\n\n')
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
        else:
            data = json.dumps({"choices": [{"message": {"content": "Hello"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    def do_GET(self):
        data = b'{"data":[{"id":"fake"}]}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class EndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.up = socketserver.TCPServer(("127.0.0.1", 0), FakeStrata)
        threading.Thread(target=cls.up.serve_forever, daemon=True).start()
        cls.log = tempfile.mktemp(suffix=".jsonl")
        import argparse
        g.Handler.cfg = argparse.Namespace(mode="life", upstream=f"http://127.0.0.1:{cls.up.server_address[1]}",
                                           ctx=262144, log=cls.log, run="test", timeout=30,
                                           control=cls.log + ".ctl", retry_max=0)
        cls.px = g.Server(("127.0.0.1", 0), g.Handler)
        threading.Thread(target=cls.px.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.px.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.px.shutdown(); cls.up.shutdown()

    def post(self, body):
        r = urllib.request.Request(self.base + "/v1/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json"})
        with urllib.request.urlopen(r, timeout=30) as f:
            return f.read().decode()

    def setUp(self):
        g.reset_notes()

    def test_models_pass_through(self):
        with urllib.request.urlopen(self.base + "/v1/models", timeout=10) as f:
            self.assertIn("fake", f.read().decode())

    def test_stream_relayed_and_cap_set(self):
        g.PHASE_CAPS_ON = False                              # these check the single run-wide cap
        self.addCleanup(setattr, g, "PHASE_CAPS_ON", True)
        out = self.post({"model": "m", "stream": True, "messages": convo([EDIT, CHECK_OK])})
        self.assertIn("Hel", out); self.assertIn("[DONE]", out)
        self.assertEqual(FakeStrata.seen[-1]["reasoning_budget_tokens"], 4096)

    def test_loop_stop_is_answered_by_the_proxy_in_sse(self):
        n = len(FakeStrata.seen)
        out = self.post({"model": "m", "stream": True, "messages": convo([("bash", {"command": "ls"}, "a")] * 4)})
        self.assertIn("loop detected", out); self.assertIn("[DONE]", out)
        self.assertEqual(len(FakeStrata.seen), n)       # never reached Strata

    def test_jsonl_written(self):
        self.post({"model": "m", "messages": convo([EDIT])})
        g._writer.flush()
        with open(self.log) as f:
            rows = [json.loads(l) for l in f]
        self.assertTrue(rows)
        self.assertIn("life", rows[-1]); self.assertEqual(rows[-1]["run"], "test")


class Tuning2(unittest.TestCase):
    def setUp(self):
        g.reset_notes()

    def test_running_a_local_script_is_a_check(self):
        for cmd in ["node _vm.mjs", "node scripts/sim.js 2>&1 | head", "python3 check_grid.py", "deno run main.ts", "bun run x.ts"]:
            self.assertEqual(g.stage_of("bash", json.dumps({"command": cmd}))[0], "verify", cmd)
        for cmd in ["cat > _vm.mjs <<EOF", "node -e 'x'", "ls *.py"]:
            self.assertNotEqual(g.stage_of("bash", json.dumps({"command": cmd}))[0], "verify", cmd)

    def test_standing_note_is_not_sent_every_request(self):
        steps = [CHECK_OK, EDIT, ("edit", {"path": "b"}, "ok"), ("write", {"path": "c"}, "ok")]
        sent = 0
        for _ in range(12):
            d = g.guard_request({"messages": convo(steps)}, "guard", 262144)
            sent += any("edits without a check" in n for n in d.log["notes"])
        self.assertEqual(sent, 2)            # request 1, then request 11

    def test_note_comes_back_when_the_condition_returns(self):
        three = [EDIT, ("edit", {"path": "b"}, "ok"), ("write", {"path": "c"}, "ok")]
        g.guard_request({"messages": convo(three)}, "guard", 262144)
        g.guard_request({"messages": convo(three + [CHECK_OK])}, "guard", 262144)
        d = g.guard_request({"messages": convo(three + [CHECK_OK] + three)}, "guard", 262144)
        self.assertTrue(any("edits without a check" in n for n in d.log["notes"]))



class ReviewFindings(unittest.TestCase):
    """Cases from the independent review (2026-12-22)."""
    def setUp(self):
        g.reset_notes()

    def test_silent_failures_of_different_commands_are_not_a_loop(self):
        steps = [("bash", {"command": f"grep -rn pat{i} src/"}, "(no output, exit code 1)") for i in range(4)]
        d = g.guard_request({"messages": convo(steps)}, "guard", 262144)
        self.assertIsNone(d.stop_text)
        self.assertGreaterEqual(g.assess(convo(steps)).life, 95)

    def test_reading_a_file_that_mentions_errors_is_not_a_failure(self):
        steps = [("read", {"path": "log.py", "offset": i * 50}, "def f():\n    raise ValueError('Error: bad')") for i in range(4)]
        self.assertIsNone(g.guard_request({"messages": convo(steps)}, "guard", 262144).stop_text)
        self.assertEqual(g.assess(convo(steps)).life, 100)

    def test_polling_with_changing_output_is_not_a_loop(self):
        steps = [("bash", {"command": "sleep 5; curl -s localhost:3000/status"}, f"progress {i}%") for i in range(5)]
        d = g.guard_request({"messages": convo(steps)}, "guard", 262144)
        self.assertIsNone(d.stop_text)

    def test_a_stop_is_not_permanent(self):
        msgs = convo([("bash", {"command": "ls"}, "a")] * 4)
        self.assertIsNotNone(g.guard_request({"messages": msgs}, "guard", 262144).stop_text)
        msgs += [{"role": "assistant", "content": "strata-guard: loop detected"}, {"role": "user", "content": "try another way"}]
        self.assertIsNone(g.guard_request({"messages": msgs}, "guard", 262144).stop_text)

    def test_godot_pilot_json_failure_is_a_failed_check(self):
        bad = ("write", {"path": "xd://mcp__godot_pilot_check", "content": "{}"}, '{"exit":1,"seconds":0.5,"errors":[],"ok":false}')
        st = g.assess(convo([EDIT, bad]))
        self.assertFalse(st.last_verify_ok)
        ok = ("write", {"path": "xd://mcp__godot_pilot_check", "content": "{}"}, '{"exit":0,"errors":[],"warnings":[],"ok":true}')
        self.assertTrue(g.assess(convo([EDIT, ok])).last_verify_ok)

    def test_directory_names_and_installs_are_not_checks(self):
        for cmd in ["cd /x/godot_cargo_boat; grep -n foo a.gd", "ls godot_cargo_boat/", "pip install pytest",
                    "npm install eslint", "grep -rn headless .", "git status --check",
                    "cat > t.sh <<'EOF'\npytest -q\nEOF", 'git commit -m "fix; make tests pass"']:
            self.assertNotEqual(g.stage_of("bash", json.dumps({"command": cmd}))[0], "verify", cmd)
        for cmd in ["cd /x/game && timeout 12 flatpak run org.godotengine.Godot --headless --quit",
                    "cd app; npm test 2>&1 | tail -20", "timeout 60 godot4 --headless -s t.gd", "python3 -m pytest -q",
                    "xvfb-run -a node test/run.mjs", "FOO=1 python3 sim.py | head",
                    "/x/tools/bin/godot --headless -s probe.gd", "for i in 1 2 3; do node test-sim.mjs; done",
                    "chromium --headless --screenshot=a.png http://x", '"$GODOT" --headless --quit',
                    "timeout -k 5 60 godot --headless", "bash run_tests.sh", "node --test"]:
            self.assertEqual(g.stage_of("bash", json.dumps({"command": cmd}))[0], "verify", cmd)

    def test_failures_behind_a_pipe_are_seen(self):
        for out in ["Traceback...\nTypeError: x is undefined", "AssertionError", "ModuleNotFoundError: No module named y",
                    "npm ERR! code 1", "EXIT: 1", "exit=2", 'Validation failed for tool "eval"']:
            self.assertTrue(g.is_fail(out), out)
        for out in ["window.onError = handler;", "no errors found", "class MyError extends Base {}", "errors: 0",
                    "✓ rejects bad input with TypeError\nTests: 3 passed", "12:    except Exception:", "class ValidationError",
                    "ERROR: 1 RID allocations of type 'P11GodotBody3D' were leaked at exit."]:
            self.assertFalse(g.is_fail(out), out)

    def test_thinking_penalty_uses_the_think_cap(self):
        try:
            g.set_think_cap(8192)
            msgs = convo([EDIT, CHECK_OK])
            for m in msgs:
                if m["role"] == "assistant":
                    m["reasoning_content"] = "x" * int(6000 * g.CHARS_PER_TOKEN)
            self.assertEqual(g.guard_request({"messages": msgs}, "life", 262144).log["life"], 100)
        finally:
            g.set_think_cap(4096)

    def test_note_keeps_an_image(self):
        msgs = convo([CHECK_OK, EDIT, ("edit", {"path": "b"}, "ok"), ("write", {"path": "c"}, "ok")])
        msgs[-1]["content"] = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}]
        d = g.guard_request({"messages": msgs}, "guard", 262144)
        parts = d.body["messages"][-1]["content"]
        self.assertEqual(parts[0]["type"], "image_url")
        self.assertIn("[strata-guard]", parts[-1]["text"])

    def test_side_requests_do_not_reset_notes(self):
        three = convo([CHECK_OK, EDIT, ("edit", {"path": "b"}, "ok"), ("write", {"path": "c"}, "ok")])
        side = {"messages": [{"role": "user", "content": "title for this chat?"}]}
        sent = 0
        for _ in range(6):
            sent += bool(g.guard_request({"messages": three}, "guard", 262144).log["notes"])
            g.guard_request(side, "guard", 262144)
        self.assertEqual(sent, 1)



class OrnithStyle(unittest.TestCase):
    """Second review pass: how Ornith works (probes, scratch files, Godot noise)."""
    def setUp(self):
        g.reset_notes()

    def test_repeated_failing_pilot_check_is_still_a_loop(self):
        steps = [("write", {"path": "xd://mcp__godot_pilot_check", "content": "{}"},
                  '{"exit":1,"seconds":%.1f,"errors":[{"message":"Parse Error: x"}],"ok":false}' % (1.6 + i / 10)) for i in range(4)]
        self.assertGreaterEqual(g.assess(convo(steps)).strike, 4)

    def test_scratch_edits_and_probe_runs_do_not_score(self):
        steps = [("write", {"path": "_vm.mjs", "content": "x"}, "ok"), ("write", {"path": "_vm.mjs", "content": "y"}, "ok"),
                 ("write", {"path": "_vm.mjs", "content": "z"}, "ok"),
                 ("bash", {"command": "node _vm.mjs"}, "TypeError: boom")]
        st = g.assess(convo(steps))
        self.assertEqual((st.life, st.modifies_since_verify, st.files), (100, 0, []))

    def test_broken_eval_probe_is_not_a_failed_check(self):
        bad = ("eval", {"code": "x"}, "ToolError: tab.evaluate() threw a JavaScript exception: Identifier 'moon' has already been declared")
        st = g.assess(convo([EDIT, bad]))
        self.assertEqual(st.life, 100)
        self.assertIsNot(st.last_verify_ok, False)

    def test_strict_tier_keeps_2048_thinking(self):
        g.set_think_cap(4096)
        self.assertEqual([t[2] for t in g.TIERS], [4096, 2048, 2048])

    def test_log_has_context_fields(self):
        d = g.guard_request({"messages": convo([("bash", {"command": "ls"}, "a"), EDIT, ("bash", {"command": "ls"}, "b")])}, "guard", 262144)
        self.assertEqual(d.log["superseded"], 1)
        self.assertIn("prompt_chars", d.log)


class LiveControl(unittest.TestCase):
    """Hold, note, end, mode switch, retry while Strata is down, and the status endpoint."""
    @classmethod
    def setUpClass(cls):
        cls.up = socketserver.TCPServer(("127.0.0.1", 0), FakeStrata)
        threading.Thread(target=cls.up.serve_forever, daemon=True).start()
        cls.up_port = cls.up.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.up.shutdown()

    def setUp(self):
        import argparse
        g.reset_notes()
        g._ctl_applied.clear()
        g._status.update(requests=0, interventions=0)
        self.log = tempfile.mktemp(suffix=".jsonl")
        self.ctl = self.log + ".ctl"
        g.Handler.cfg = argparse.Namespace(mode="life", upstream=f"http://127.0.0.1:{self.up_port}", ctx=262144,
                                           log=self.log, run="lc", timeout=30, control=self.ctl, retry_max=20)
        self.px = g.Server(("127.0.0.1", 0), g.Handler)
        threading.Thread(target=self.px.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.px.server_address[1]}"

    def tearDown(self):
        self.px.shutdown()

    def write_ctl(self, d):
        with open(self.ctl + ".tmp", "w") as f:
            json.dump(d, f)
        os.replace(self.ctl + ".tmp", self.ctl)

    def post(self, msgs=None):
        body = {"model": "m", "messages": msgs or convo([EDIT])}
        r = urllib.request.Request(self.base + "/v1/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json"})
        with urllib.request.urlopen(r, timeout=60) as f:
            return f.read().decode()

    def last_row(self):
        import time
        if g._writer:
            g._writer.flush()
        for _ in range(50):
            if os.path.exists(self.log) and os.path.getsize(self.log):
                break
            time.sleep(0.05)
        with open(self.log) as f:
            return [json.loads(l) for l in f][-1]

    def test_hold_then_resume(self):
        import time
        self.write_ctl({"hold": True})
        threading.Timer(2.5, lambda: self.write_ctl({"hold": False})).start()
        t = time.time(); self.post()
        self.assertGreaterEqual(time.time() - t, 2)
        row = self.last_row()
        self.assertEqual(row["hold"], "operator"); self.assertEqual(row.get("interventions"), 0)

    def test_client_that_gave_up_during_a_hold_is_not_sent_upstream(self):
        import time
        self.write_ctl({"hold": True})
        n = len(FakeStrata.seen)
        body = {"model": "m", "messages": convo([EDIT])}
        r = urllib.request.Request(self.base + "/v1/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json"})
        with self.assertRaises(Exception):
            urllib.request.urlopen(r, timeout=1)
        self.write_ctl({"hold": False})
        time.sleep(4)
        self.assertEqual(len(FakeStrata.seen), n)

    def test_mode_switches_back_and_forth(self):
        for m in ("guard", "life", "guard"):
            self.write_ctl({"mode": m}); self.post()
        self.assertEqual(g.Handler.cfg.mode, "guard")
        self.assertEqual(self.last_row()["interventions"], 3)

    def test_broken_tool_pauses_the_build_until_resume(self):
        import time
        g.Handler.cfg.pause_on_tool_error = True
        g.Handler.cfg.hold_file = self.ctl + ".hold"
        bad = ("write", {"path": "xd://mcp__godot_pilot_capture", "content": "{}"}, "MCP error -32000: server disconnected")
        n = len(FakeStrata.seen)
        def fix_and_resume():
            for _ in range(40):
                if os.path.exists(self.ctl + ".toolbroken"):
                    break
                time.sleep(0.25)
            self.assertTrue(os.path.exists(self.ctl + ".hold"))
            self.write_ctl({"hold": False, "note": {"id": "fix1", "text": "the screenshot tool is fixed, call it again"}})
        threading.Thread(target=fix_and_resume).start()
        self.post(convo([EDIT, bad]))
        self.assertEqual(len(FakeStrata.seen), n + 1)
        self.assertIn("[operator] the screenshot tool is fixed", FakeStrata.seen[-1]["messages"][-1]["content"])
        row = self.last_row()
        self.assertEqual(row["hold"], "tool broken"); self.assertEqual(row["interventions"], 1)
        self.assertFalse(os.path.exists(self.ctl + ".toolbroken"))
        g.Handler.cfg.pause_on_tool_error = False

    def test_tool_pause_expires_cleanly_and_ends_the_arm(self):
        g.Handler.cfg.pause_on_tool_error = True
        g.Handler.cfg.hold_file = self.ctl + ".hold"
        g.Handler.cfg.tool_pause_max = 3
        bad = ("eval", {"code": "x"}, "ToolError: Shared browser daemon unavailable: Chrome exited with code 21")
        try:
            out = self.post(convo([EDIT, bad]))
            self.assertIn("tool problem", out)
            self.assertFalse(g.read_control(self.ctl).get("hold"))
            self.assertFalse(os.path.exists(self.ctl + ".hold"))
            self.assertTrue(os.path.exists(self.ctl + ".toolbroken.expired"))
            import time
            t0 = time.time()
            self.assertIn("tool problem", self.post(convo([EDIT, bad, EDIT])))   # the arm stays ended (pass 24b), and is not held again
            self.assertLess(time.time() - t0, 2)
            self.assertEqual(self.last_row()["action"], "stopped_after_end")
        finally:
            g.Handler.cfg.pause_on_tool_error = False
            g.Handler.cfg.tool_pause_max = 300

    def test_note_applied_once_and_counted(self):
        self.write_ctl({"note": {"id": "n1", "text": "use Godot 4 names"}})
        self.post()
        self.assertIn("[operator] use Godot 4 names", FakeStrata.seen[-1]["messages"][-1]["content"])
        self.post()
        self.assertNotIn("[operator]", FakeStrata.seen[-1]["messages"][-1]["content"])
        self.assertEqual(self.last_row()["interventions"], 1)

    def test_end_run(self):
        self.write_ctl({"end": {"id": "e1", "reason": "test"}})
        n = len(FakeStrata.seen)
        self.assertIn("ended by the operator", self.post())
        self.assertEqual(len(FakeStrata.seen), n)
        self.assertEqual(self.last_row()["action"], "stop_operator")

    def test_operator_end_is_sticky_for_every_later_request(self):
        """H2 diorama: after the end, omp sent nine more requests and each one reached the model."""
        self.write_ctl({"end": {"id": "e1", "reason": "time is up"}})
        first = self.post()
        n = len(FakeStrata.seen)
        for i in (1, 2, 3):
            other = convo([EDIT, CHECK_OK]) if i == 2 else None                  # the same or another conversation, any content
            if other:
                other[1]["content"] = "a title request"
            self.assertEqual(json.loads(self.post(other))["choices"][0]["message"]["content"],
                             json.loads(first)["choices"][0]["message"]["content"])
            row = self.last_row()
            self.assertEqual((row["action"], row["ended_by"], row["stopped_count"]), ("stopped_after_end", "stop_operator", i))
        self.assertEqual(len(FakeStrata.seen), n)                                # nothing reached the model
        with urllib.request.urlopen(self.base + "/guard/status", timeout=10) as f:
            ended = json.load(f)["ended"]
        self.assertEqual((ended["action"], ended["stopped_after"]), ("stop_operator", 3))

    def test_note_queued_after_the_end_is_not_used_up(self):
        self.write_ctl({"end": {"id": "e1", "reason": "x"}})
        self.post()
        self.write_ctl({"end": {"id": "e1", "reason": "x"}, "note": {"id": "n9", "text": "hello"}})
        self.post()
        self.assertNotIn(("note", "n9"), g._ctl_applied)
        self.assertEqual(self.last_row().get("interventions"), 1)

    def test_guard_stop_is_sticky_for_the_whole_run(self):
        loop = convo([("bash", {"command": "ls"}, "same")] * 12)
        self.assertIn("This run is stopped", self.post(loop))
        stop = self.last_row()["action"]
        self.assertTrue(stop.startswith("stop_"), stop)
        n = len(FakeStrata.seen)
        nudged = loop + [{"role": "user", "content": "continue"}, call(99, "read", {"path": "a"}), result(99, "x")]
        self.assertIn("This run is stopped", self.post(nudged))                  # a client "continue" does not restart it
        row = self.last_row()
        self.assertEqual((row["action"], row["ended_by"], row["stopped_count"]), ("stopped_after_end", stop, 1))
        self.assertEqual(len(FakeStrata.seen), n)
        other = convo([EDIT])
        other[1]["content"] = "a different task"
        self.assertIn("This run is stopped", self.post(other))                   # one process is one run: a new first message
        self.assertEqual(len(FakeStrata.seen), n)                                # (a reminder turn, a compaction) is stopped too
        self.assertEqual(self.last_row()["stopped_count"], 2)

    def test_an_ended_run_does_not_wait_on_a_hold(self):
        import time
        self.write_ctl({"end": {"id": "e1", "reason": "x"}})
        self.post()
        self.write_ctl({"hold": True})
        t0 = time.time()
        self.assertIn("ended by the operator", self.post())
        self.assertLess(time.time() - t0, 1.5)

    def test_status_shows_no_end_on_a_live_run(self):
        self.post()
        with urllib.request.urlopen(self.base + "/guard/status", timeout=10) as f:
            self.assertIsNone(json.load(f)["ended"])

    def test_a_fresh_guard_starts_clean(self):
        self.write_ctl({"end": {"id": "e1", "reason": "x"}})
        self.post()
        g.reset_notes()                                                          # what a new process has: nothing ended
        g._ctl_applied.add(("end", "e1"))                                        # ...and the old end id is not applied twice
        n = len(FakeStrata.seen)
        self.post()
        self.assertEqual(len(FakeStrata.seen), n + 1)

    def test_streaming_client_gets_the_stop_as_a_stream(self):
        self.write_ctl({"end": {"id": "e1", "reason": "x"}})
        self.post()
        body = {"model": "m", "stream": True, "messages": convo([EDIT])}
        r = urllib.request.Request(self.base + "/v1/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json"})
        with urllib.request.urlopen(r, timeout=60) as f:
            self.assertIn("text/event-stream", f.headers.get("Content-Type"))
            text = f.read().decode()
        self.assertIn("ended by the operator", text)
        self.assertIn("[DONE]", text)

    def test_response_telemetry_logged(self):
        self.post()
        resp = self.last_row().get("response") or {}
        self.assertIn("ttfb_seconds", resp)
        self.assertGreater(resp.get("content_chars", 0), 0)

    def test_retry_until_strata_returns(self):
        import socket, time
        s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
        g.Handler.cfg.upstream = f"http://127.0.0.1:{port}"
        def come_back():
            srv = socketserver.TCPServer(("127.0.0.1", port), FakeStrata)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.addCleanup(srv.shutdown)
        threading.Timer(6, come_back).start()
        self.assertIn("Hello", self.post())
        row = self.last_row()
        self.assertGreaterEqual(row["upstream_retries"], 1); self.assertGreater(row["held_seconds"], 0)

    def test_status_endpoint(self):
        self.post()
        with urllib.request.urlopen(self.base + "/guard/status", timeout=10) as f:
            st = json.loads(f.read())
        self.assertEqual(st["run"], "lc"); self.assertGreaterEqual(st["requests"], 1)


class ThirdPass(unittest.TestCase):
    def setUp(self):
        g.reset_notes()

    def test_tmp_check_of_the_product_is_a_real_check(self):
        bad = ("bash", {"command": "awk 'NR>3' index.html > /tmp/dc.js && node --check /tmp/dc.js"}, "SyntaxError: Unexpected token")
        st = g.assess(convo([EDIT, bad]))
        self.assertLess(st.life, 100); self.assertFalse(st.last_verify_ok)

    def test_scratch_pass_gives_no_refill_and_resets_nag(self):
        steps = [EDIT, ("edit", {"path": "b"}, "ok"), ("edit", {"path": "c"}, "ok"), ("bash", {"command": "node _vm.mjs"}, "all PASS")]
        st = g.assess(convo([CHECK_FAIL] * 2 + steps))
        low = g.assess(convo([CHECK_FAIL] * 2)).life
        self.assertEqual(st.life, low); self.assertEqual(st.modifies_since_verify, 0)

    def test_prefixed_console_errors_fail(self):
        for out in ["[error] ReferenceError: Can't find variable: EMBER_COUNT", "pageerror: RangeError: bad length"]:
            self.assertTrue(g.is_fail(out), out)

    def test_telemetry_survives_odd_lines(self):
        t = g.Telemetry(0.0, True)
        for line in [b"data: null\n", b"data: [1]\n", b'data: {"choices": [null, {"delta": "x"}]}\n', b"data: {bad\n"]:
            try:
                t.feed(line)
            except ValueError:
                pass
        self.assertIn("content_chars", t.result())

    def test_telemetry_is_linear(self):
        import time
        t = g.Telemetry(0.0, True)
        line = b'data: {"choices":[{"delta":{"content":"x"}}]}\n'
        t0 = time.time()
        for _ in range(40000):
            t.feed(line); t.feed(b"\n")
        self.assertLess(time.time() - t0, 2.0)


class ToolInfra(unittest.TestCase):
    def setUp(self):
        g.reset_notes()

    def test_broken_screenshot_tool_is_logged_not_scored(self):
        bad = ("write", {"path": "xd://mcp__godot_pilot_capture", "content": "{}"}, "MCP error -32000: Connection closed: server disconnected")
        st = g.assess(convo([EDIT, bad, bad, bad]))
        self.assertEqual(st.life, 100)
        self.assertEqual(st.infra_errors, {"mcp__godot_pilot_capture": 3})
        d = g.guard_request({"messages": convo([EDIT, bad])}, "life", 262144)
        self.assertEqual(d.log["infra_errors"], {"mcp__godot_pilot_capture": 1})

    def test_models_own_tool_mistakes_are_not_infra(self):
        for out in ['Validation failed for tool "eval": code is required', "MCP error -32602: Invalid params",
                    "ToolError: tab.waitFor(...) timed out after 29000ms", "Unknown tool: browser_zoom",
                    "ToolError: WebKit browser dom timed out after 29000ms"]:
            st = g.assess(convo([EDIT, ("eval", {"code": "x"}, out)]))
            self.assertFalse(st.infra_errors, out)

    def test_products_own_refused_connection_is_still_a_failure(self):
        bad = ("bash", {"command": "curl -s localhost:3000/api"}, "curl: (7) Failed to connect: Connection refused\nexit code 7")
        self.assertFalse(g.assess(convo([EDIT, bad])).infra_errors)


class FourthPass(unittest.TestCase):
    def setUp(self):
        g.reset_notes()

    def test_test_harness_is_a_check_whatever_its_name(self):
        for cmd in ["node _test.mjs", "cd /tmp && node sand_test.js", "python3 _check_grid.py"]:
            self.assertFalse(g.is_scratch("bash", json.dumps({"command": cmd})), cmd)
        for cmd in ["node _vm.mjs", "node probe.mjs", "python3 debug_dump.py"]:
            self.assertTrue(g.is_scratch("bash", json.dumps({"command": cmd})), cmd)

    def test_reaching_the_cap_does_not_drain(self):
        msgs = convo([EDIT, CHECK_OK])
        for m in msgs:
            if m["role"] == "assistant":
                m["reasoning_content"] = "x" * int(4113 * g.CHARS_PER_TOKEN)
        self.assertEqual(g.assess(msgs, 4096).life, 100)

    def test_uncaught_in_promise(self):
        self.assertTrue(g.is_fail("console: Uncaught (in promise) TypeError: x is null"))

    def test_cap_hit_and_cache_telemetry(self):
        t = g.Telemetry(0.0, True)
        t.feed(b'data: {"choices":[{"delta":{"reasoning_content":"...I have thought about this long "}}]}\n')
        t.feed(b'data: {"choices":[{"delta":{"reasoning_content":"enough; time to give my answer."}}]}\n')
        t.feed(b'data: {"choices":[],"usage":{"prompt_tokens":60000,"prompt_tokens_details":{"cached_tokens":0}}}\n')
        r = t.result()
        self.assertTrue(r["cap_hit"]); self.assertTrue(r["cache_miss"])


class PrefixTelemetry(unittest.TestCase):
    def test_reports_where_the_prompt_changed(self):
        a = [{"role": "system", "content": "sys v1"}, {"role": "user", "content": "go"}]
        g._prefix_last.clear()
        self.assertNotIn("prefix_diff_msg", g.prefix_change(a, "c1"))
        self.assertNotIn("prefix_diff_msg", g.prefix_change(a + [{"role": "assistant", "content": "x"}], "c1"))
        b = [{"role": "system", "content": "sys v2"}, {"role": "user", "content": "go"}, {"role": "assistant", "content": "x"}]
        self.assertEqual(g.prefix_change(b, "c1")["prefix_diff_msg"], 0)


class RealToolDeaths(unittest.TestCase):
    """Wording from real sessions."""
    def setUp(self):
        g.reset_notes()

    def test_real_omp_wording_is_detected(self):
        for out in ["ToolError: Shared browser daemon unavailable: Chrome (/snap/bin/chromium) exited with code 21 before it was ready",
                    "ToolError: WebKit browser dom timed out after 178999ms",
                    "relay err: ToolError: No local omp browser relay found"]:
            self.assertTrue(g.assess(convo([EDIT, ("eval", {"code": "x"}, out)])).infra_errors, out)

    def test_mcp_server_gone_only_counts_if_the_tool_worked_before(self):
        ok = ("write", {"path": "xd://mcp__godot_pilot_check", "content": "{}"}, '{"exit":0,"errors":[],"ok":true}')
        gone = ("write", {"path": "xd://mcp__godot_pilot_check", "content": "{}"}, 'No MCP server has resource "xd://mcp__godot_pilot_check".')
        self.assertTrue(g.assess(convo([ok, EDIT, gone])).infra_errors)
        self.assertFalse(g.assess(convo([EDIT, gone])).infra_errors)

    def test_page_logs_and_own_mistakes_are_not_tool_deaths(self):
        for out in ['LOGS: ["ws: Connection closed, retrying"]\nScreenshot 1365x768',
                    'Validation failed for tool "eval": code\n// Browser closed on purpose',
                    "Target page, context or browser has been closed"]:
            self.assertFalse(g.assess(convo([EDIT, ("eval", {"code": "x"}, out)])).infra_errors, out)

    def test_death_in_a_parallel_batch_is_seen(self):
        msgs = convo([EDIT])
        msgs.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": "p1", "type": "function", "function": {"name": "eval", "arguments": "{}"}},
            {"id": "p2", "type": "function", "function": {"name": "bash", "arguments": json.dumps({"command": "ls"})}}]})
        msgs += [{"role": "tool", "tool_call_id": "p1", "content": "ToolError: Shared browser daemon unavailable: exited with code 21"},
                 {"role": "tool", "tool_call_id": "p2", "content": "a b"}]
        self.assertEqual(g.guard_request({"messages": msgs}, "guard", 262144).log["infra_now"], ["p1"])

    def test_dead_tool_forever_is_stopped_as_a_tool_problem(self):
        dead = ("eval", {"code": "x"}, "ToolError: Shared browser daemon unavailable: exited with code 21")
        d = g.guard_request({"messages": convo([EDIT] + [dead] * 5)}, "guard", 262144)
        self.assertEqual(d.log["action"], "stop_infra")


class FifthPass(unittest.TestCase):
    def setUp(self):
        g.reset_notes()

    def test_infra_stop_is_not_permanent(self):
        dead = ("eval", {"code": "x"}, "ToolError: Shared browser daemon unavailable: exited with code 21")
        msgs = convo([EDIT] + [dead] * 5)
        self.assertIsNotNone(g.guard_request({"messages": msgs}, "guard", 262144).stop_text)
        msgs += [{"role": "assistant", "content": "stopped"}, {"role": "user", "content": "tool fixed, go on"}]
        self.assertIsNone(g.guard_request({"messages": msgs}, "guard", 262144).stop_text)

    def test_58_second_browser_hang_counts_but_pauses_only_if_repeated(self):
        slow = ("eval", {"code": "x"}, "ToolError: WebKit browser dom timed out after 58999ms")
        st = g.assess(convo([EDIT, slow]))
        self.assertTrue(st.infra_errors); self.assertEqual(st.infra_batch, [])
        self.assertEqual(len(g.assess(convo([EDIT, slow, slow])).infra_batch), 1)
        ok = ("eval", {"code": "x"}, "Screenshot 1365x768")
        self.assertEqual(g.assess(convo([EDIT, slow, ok, slow])).infra_batch, [])

    def test_off_mode_stops_a_dead_tool_like_the_other_arms(self):
        dead = ("eval", {"code": "x"}, "ToolError: Shared browser daemon unavailable: exited with code 21")
        d = g.guard_request({"messages": convo([EDIT] + [dead] * 5)}, "off", 262144)
        self.assertEqual(d.log["action"], "stop_infra")
        d = g.guard_request({"messages": convo([EDIT, dead])}, "off", 262144)
        self.assertTrue(d.log["infra_now"]); self.assertIsNone(d.stop_text)

    def test_failing_tool_that_then_vanishes_counts(self):
        bad = ("write", {"path": "xd://mcp__godot_pilot_check", "content": "{}"}, '{"exit":1,"errors":[{"message":"Parse Error"}],"ok":false}')
        gone = ("write", {"path": "xd://mcp__godot_pilot_check", "content": "{}"}, 'No MCP server has resource "xd://mcp__godot_pilot_check".')
        self.assertTrue(g.assess(convo([bad, EDIT, gone])).infra_errors)

    def test_page_printed_tool_error_is_not_a_death(self):
        self.assertFalse(g.assess(convo([EDIT, ("eval", {"code": "x"}, "console: ToolError: Transport closed")])).infra_errors)


class LoggingNeverBlocks(unittest.TestCase):
    def test_unwritable_log_does_not_break_requests(self):
        import argparse
        g.reset_notes()
        up = socketserver.TCPServer(("127.0.0.1", 0), FakeStrata)
        threading.Thread(target=up.serve_forever, daemon=True).start()
        g.Handler.cfg = argparse.Namespace(mode="life", upstream=f"http://127.0.0.1:{up.server_address[1]}", ctx=262144,
                                           log="/proc/strata-guard-cannot-write-here.jsonl", run="t", timeout=10,
                                           control="", retry_max=0)
        px = g.Server(("127.0.0.1", 0), g.Handler)
        threading.Thread(target=px.serve_forever, daemon=True).start()
        try:
            for _ in range(3):
                r = urllib.request.Request(f"http://127.0.0.1:{px.server_address[1]}/v1/chat/completions",
                                           json.dumps({"model": "m", "messages": convo([EDIT])}).encode(),
                                           {"Content-Type": "application/json"})
                with urllib.request.urlopen(r, timeout=10) as f:
                    self.assertIn("Hello", f.read().decode())
            g._writer.flush()
            self.assertGreaterEqual(g._writer.errors, 3)
        finally:
            px.shutdown(); up.shutdown()

    def test_stuck_disk_drops_lines_instead_of_waiting(self):
        import time
        w = g.LogWriter(limit=5)
        block = threading.Event()
        real_open = open
        def slow_open(*a, **k):
            block.wait(5)
            return real_open(*a, **k)
        import builtins
        builtins.open, saved = slow_open, builtins.open
        try:
            t = time.time()
            for i in range(50):
                w.put(os.path.join(tempfile.gettempdir(), "lw-test.jsonl"), {"i": i})
            self.assertLess(time.time() - t, 0.5)
            self.assertGreater(w.dropped, 0)
        finally:
            builtins.open = saved
            block.set()


class MakersSettings(unittest.TestCase):
    def tearDown(self):
        g.set_think_cap(4096)

    def test_no_tighten_keeps_full_cap(self):
        g.set_think_cap(16384, tighten=False)
        self.assertEqual([t[2] for t in g.TIERS], [16384, 16384, 16384])
        g.set_think_cap(16384)
        self.assertEqual([t[2] for t in g.TIERS], [16384, 8192, 4096])

    def test_sampling_only_when_client_names_none(self):
        card = {"temperature": 0.6, "top_p": 0.95, "top_k": 20}
        b = {"messages": []}
        self.assertEqual(g.apply_sampling(b, card), card); self.assertEqual(b["temperature"], 0.6)
        b = {"messages": [], "temperature": 0}
        self.assertEqual(g.apply_sampling(b, card), {}); self.assertEqual(b["temperature"], 0); self.assertNotIn("top_k", b)
        self.assertEqual(g.apply_sampling({"messages": []}, {}), {})

    def test_override_replaces_omp_temperature_zero(self):
        card = {"temperature": 0.6, "top_p": 0.95, "top_k": 20, "presence_penalty": 0.0}
        b = {"messages": [], "temperature": 0}
        self.assertEqual(g.apply_sampling(b, card, override=True), card)
        self.assertEqual((b["temperature"], b["top_k"], b["presence_penalty"]), (0.6, 20, 0.0))


class L1aFalsePositives(unittest.TestCase):
    """Real lines from L1a kanban (makers' sampling), which passed unaided: none of these should nag."""
    def setUp(self):
        g.reset_notes()

    def test_refused_edits_are_not_edits(self):
        ref1 = ("edit", {"path": "index.html", "content": "x"},
                'line 1: payload line has no preceding hunk header. Use `PUT N.=M:`, `CUT N.=M`, or `PUT <N:`/`PUT >N:` above the body. Got "PUT 400,403:\\\\".')
        ref2 = ("edit", {"path": "index.html", "content": "x"},
                "This edit anchors to lines 501, 554, 603 of index.html that [index.html#BB10] never displayed (it showed a partial range, a search hit, or a folded summary).")
        st = g.assess(convo([EDIT, ref1, ref1, ref2, ref2]))
        self.assertEqual(st.modifies_since_verify, 1)

    def test_test_script_api_errors_are_probe_failures(self):
        for line in ("TypeError: tab.waitForTimeout is not a function. (In 'tab.waitForTimeout(500)', 'tab.waitForTimeout' is undefined)\n    at <anonymous> (js-cell-96d5.js:8:25)",
                     "TypeError: page.setViewport is not a function. (In 'page.setViewport({ width: 400 })', 'page.setViewport' is undefined)",
                     'Opened tab "kanban" on omp\'s headless WebKit browser, titled "Kanban Board"\nTypeError: tab.waitForElementByCss is not a function.'):
            self.assertTrue(g.PROBE_FAIL_RE.search(line), line)
        self.assertFalse(g.PROBE_FAIL_RE.search("TypeError: board.render is not a function"))

class PlatformsL1aFalsePositives(unittest.TestCase):
    """Pass 11: writing the first project files, before any check exists, is not a missed check."""
    def setUp(self):
        g.reset_notes()

    def test_first_files_before_any_check_do_not_nag(self):
        w = ("write", {"path": "scripts/MovingPlatform.gd", "content": "x"}, "Successfully wrote 2149 bytes to scripts/MovingPlatform.gd")
        d = g.guard_request({"messages": convo([w, w, w])}, "guard", 262144)
        self.assertFalse(any("edits without a check" in n for n in d.log["notes"]))

    def test_five_files_with_no_check_ever_nag(self):
        ws = [("write", {"path": f"g{i}.gd", "content": "x"}, f"Successfully wrote 10 bytes to g{i}.gd") for i in range(5)]
        d = g.guard_request({"messages": convo(ws)}, "guard", 262144)
        self.assertTrue(any("edits without a check" in n for n in d.log["notes"]))
        d4 = g.guard_request({"messages": convo(ws[:4])}, "guard", 262144)
        self.assertFalse(any("edits without a check" in n for n in d4.log["notes"]))

    def test_ten_edits_with_no_check_ever_still_nag(self):
        ws = [("write", {"path": f"f{i}.gd", "content": "x"}, f"Successfully wrote 10 bytes to f{i}.gd") for i in range(10)]
        d = g.guard_request({"messages": convo(ws)}, "guard", 262144)
        self.assertTrue(any("10 edits with no check" in n for n in d.log["notes"]))   # pass 19: firm from 8 before any check


class HandlerFailures(unittest.TestCase):
    """A guard bug or a dead upstream must not hang the client, and the request is still logged."""
    def setUp(self):
        import argparse
        self.log = tempfile.mktemp(suffix=".jsonl")
        g.Handler.cfg = argparse.Namespace(mode="life", upstream="http://127.0.0.1:9", ctx=262144, log=self.log,
                                           run="t", timeout=5, control=self.log + ".ctl", retry_max=0)
        self.px = g.Server(("127.0.0.1", 0), g.Handler)
        threading.Thread(target=self.px.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.px.server_address[1]}"

    def tearDown(self):
        self.px.shutdown()

    def post(self, body):
        r = urllib.request.Request(self.base + "/v1/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(r, timeout=10) as f:
                return f.status
        except urllib.error.HTTPError as e:
            return e.code

    def rows(self):
        import time
        if g._writer:
            g._writer.flush()
        for _ in range(50):                       # the log line is written after the response is sent
            if os.path.exists(self.log) and os.path.getsize(self.log):
                break
            time.sleep(0.05)
        with open(self.log) as f:
            return [json.loads(l) for l in f]

    def test_dead_upstream_gives_502_and_a_log_line(self):
        self.assertEqual(self.post({"model": "m", "messages": convo([EDIT])}), 502)
        self.assertIn("error", self.rows()[-1])

    def test_guard_exception_passes_the_request_through(self):
        real = g.guard_request
        g.guard_request = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            self.assertEqual(self.post({"model": "m", "messages": convo([EDIT])}), 502)   # reached the (dead) upstream
        finally:
            g.guard_request = real
        self.assertEqual(self.rows()[-1]["action"], "pass_guard_error")



class Pass16NotConverging(unittest.TestCase):
    """Platforms L2a (2026-12-21): 27 edits in 15 minutes, the only 'check' a version look; the edits note was ignored."""
    VERSION = 'ls -la && echo "---GODOT VERSION---" && flatpak run org.godotengine.Godot --version 2>&1 | head -5'
    CHECK_FAIL = '{"exit":0,"seconds":1.6,"errors":[{"message":"Parse Error: Could not find type \\"MovingPla"}],"ok":false}'
    CHECK_OK = '{"exit":0,"seconds":1.6,"errors":[],"warnings":[],"ok":true,"ran_seconds":3.0}'

    def setUp(self):
        if hasattr(g, "reset_notes"):
            g.reset_notes()
        self.msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "build the platforms game"}]
        self.n = 0

    def call(self, name, args, result):
        self.n += 1
        self.msgs.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": f"c{self.n}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]})
        self.msgs.append({"role": "tool", "tool_call_id": f"c{self.n}", "content": result})

    def write(self, i):
        self.call("write", {"path": f"scripts/F{i}.gd", "content": f"extends Node\n# {i}"}, f"Successfully wrote 20 bytes to scripts/F{i}.gd")

    def run_guard(self, mode="life"):
        return g.guard_request({"messages": json.loads(json.dumps(self.msgs))}, mode, 262144)

    def test_version_look_is_not_a_check(self):
        self.assertEqual(g.stage_of("bash", {"command": self.VERSION})[0], "other")
        self.assertEqual(g.stage_of("bash", {"command": "which godot; godot --version 2>/dev/null"})[0], "other")
        self.assertEqual(g.stage_of("bash", {"command": "node -v"})[0], "other")
        self.assertEqual(g.stage_of("bash", {"command": "godot --headless --path . --quit 2>&1 | tail -5"})[0], "verify")
        self.assertEqual(g.stage_of("bash", {"command": "python -m pytest -v"})[0], "verify")
        self.assertEqual(g.stage_of("mcp__godot_pilot_status", {})[0], "read")

    def test_firm_note_at_15_and_stop_at_30(self):
        self.call("bash", {"command": self.VERSION}, "total 20\n4.7.2.stable")
        self.call("mcp__godot_pilot_check", {"project": "."}, self.CHECK_OK)      # one real check: the limit is 15 from then on
        for i in range(14):
            self.write(i)
        d = self.run_guard()
        self.assertFalse(any(n.startswith("You MUST verify now") for n in d.log["notes"]))
        self.write(14)
        d = self.run_guard()
        self.assertTrue(any(n.startswith("You MUST verify now: 15 edits") for n in d.log["notes"]), d.log["notes"])
        self.write(15)
        self.assertTrue(any(n.startswith("You MUST verify now: 16 edits") for n in self.run_guard().log["notes"]))   # every request
        for i in range(16, 29):
            self.write(i)
        self.assertIsNone(self.run_guard().stop_text)
        self.write(29)
        for mode in ("guard", "life"):
            d = self.run_guard(mode)
            self.assertEqual(d.log["action"], "stop_unverified")
            self.assertIn("30 edits with no check", d.log["stop_trigger"])
            self.assertIn("not converging", d.stop_text)

    def test_a_failed_check_still_resets_the_edit_count(self):
        for i in range(20):
            self.write(i)
        self.call("mcp__godot_pilot_check", {"project": "."}, self.CHECK_FAIL)
        d = self.run_guard()
        self.assertEqual(d.log["edits_since_check"], 0)
        self.assertFalse(any(n.startswith("You MUST verify now") for n in d.log["notes"]))

    def test_stall_note_then_stop_when_checks_are_visible(self):
        for i in range(3):
            self.call("mcp__godot_pilot_check", {"project": "."}, self.CHECK_FAIL)
        for i in range(21):
            self.call("read", {"path": f"scripts/Main.gd:{i * 10 + 1}-{i * 10 + 9}"}, f"{i}: line")
        self.assertFalse(any(n.startswith("No check has passed") for n in self.run_guard().log["notes"]))
        self.call("read", {"path": "scripts/Main.gd:300-309"}, "x")
        d = self.run_guard()
        self.assertTrue(any(n.startswith("No check has passed for 25 turns") for n in d.log["notes"]), d.log["notes"])
        for i in range(14):
            self.call("read", {"path": f"scripts/Player.gd:{i * 10 + 1}-{i * 10 + 9}"}, f"{i}: p")
        self.assertIsNone(self.run_guard().stop_text)
        self.call("read", {"path": "scripts/Player.gd:400-409"}, "y")
        d = self.run_guard()
        if g.STALL_STOP_ON:
            self.assertEqual(d.log["action"], "stop_stalled")
            self.assertIn("40 turns with no passing check", d.log["stop_trigger"])
        else:                                     # stall stop off (it cut a passing q4ukis build): note only, no stop
            self.assertIsNone(d.stop_text)

    def test_a_passing_check_restarts_the_stall_count(self):
        for i in range(3):
            self.call("mcp__godot_pilot_check", {"project": "."}, self.CHECK_FAIL)
        for i in range(36):
            self.call("read", {"path": f"a.gd:{i + 1}-{i + 5}"}, f"{i}")
        self.call("mcp__godot_pilot_check", {"project": "."}, self.CHECK_OK)
        for i in range(10):
            self.call("read", {"path": f"b.gd:{i + 1}-{i + 5}"}, f"{i}")
        d = self.run_guard()
        self.assertIsNone(d.stop_text)
        self.assertEqual(d.log["turns_since_pass"], 10)

    def test_no_stall_stop_when_the_guard_cannot_see_checks(self):
        for i in range(60):                                    # e.g. Blender builds: their check tools are not known to the guard
            self.call("mcp__blender_do", {"n": i}, "done")
        d = self.run_guard()
        self.assertIsNone(d.stop_text)
        self.assertFalse(d.log["stall_armed"])


class Pass17CheckDrought(unittest.TestCase):
    """q4ukis cargo boat passed after 47 turns without a passing check: it ran a check at least every 16 turns,
    each failing on a new error. Platforms L1b (failed) ran none for 32 turns after its first two."""
    FAIL1 = 'Godot Engine v4.7.2.stable.flathub.ed1daf0bf - https://godotengine.org\n\nSCRIPT ERROR: Invalid call. Nonexistent function \'apply_central_force\' in base \'RigidBody3D\'.'
    FAIL2 = 'Godot Engine v4.7.2.stable.flathub.ed1daf0bf - https://godotengine.org\n\nSCRIPT ERROR: Invalid assignment of property or key \'sky_top_color\' with value of type \'Color\'.'
    RUN = "flatpak run org.godotengine.Godot --headless --path . --quit 2>&1 | tail -20"

    def setUp(self):
        if hasattr(g, "reset_notes"):
            g.reset_notes()
        self.msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "build the cargo boat"}]
        self.n = 0

    def call(self, name, args, result):
        self.n += 1
        self.msgs.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": f"c{self.n}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]})
        self.msgs.append({"role": "tool", "tool_call_id": f"c{self.n}", "content": result})

    def looks(self, n, tag):
        for i in range(n):
            self.call("bash", {"command": f"curl -s https://raw.githubusercontent.com/godotengine/godot/4.7-stable/doc/{tag}{i}.xml | grep -n method"},
                      f"{i}: <method name=\"apply_force\">")

    def run_guard(self, mode="life"):
        return g.guard_request({"messages": json.loads(json.dumps(self.msgs))}, mode, 262144)

    def test_failing_checks_on_new_errors_every_16_turns_are_not_stopped(self):
        self.call("bash", {"command": self.RUN}, self.FAIL1)
        for k in range(4):                                     # 4 x (16 looks + 1 failing check): 68 turns, no pass
            self.looks(16, f"a{k}")
            self.call("bash", {"command": self.RUN}, self.FAIL2 if k % 2 else self.FAIL1.replace("central_force", f"force{k}"))
            d = self.run_guard()
            self.assertIsNone(d.stop_text, d.log.get("stop_trigger"))
        self.assertEqual(d.log["passes"], 0)

    def test_note_at_18_and_stop_at_25_turns_without_any_check(self):
        self.call("bash", {"command": self.RUN}, self.FAIL1)
        self.call("bash", {"command": self.RUN}, self.FAIL2)
        self.looks(17, "b")
        self.assertFalse(any(n.startswith("You have not run a check") for n in self.run_guard().log["notes"]))
        self.looks(1, "c")
        self.assertTrue(any(n.startswith("You have not run a check for 18 turns") for n in self.run_guard().log["notes"]))
        self.looks(6, "d")
        self.assertIsNone(self.run_guard().stop_text)
        self.looks(1, "e")
        self.assertIsNone(self.run_guard().stop_text)          # the stop is off by default: note only
        g.DROUGHT_STOP_ON = True
        self.addCleanup(setattr, g, "DROUGHT_STOP_ON", False)
        for mode in ("guard", "life"):
            d = self.run_guard(mode)
            self.assertEqual(d.log["action"], "stop_no_checks")
            self.assertIn("25 turns with no check of any kind", d.log["stop_trigger"])

    def test_not_armed_before_two_checks(self):
        self.call("bash", {"command": self.RUN}, self.FAIL1)   # one early look at the engine, then a long first build
        self.looks(40, "f")
        d = self.run_guard()
        self.assertIsNone(d.stop_text)
        self.assertFalse(any(n.startswith("You have not run a check") for n in d.log["notes"]))

    def test_a_failed_check_restarts_the_count(self):
        self.call("bash", {"command": self.RUN}, self.FAIL1)
        self.call("bash", {"command": self.RUN}, self.FAIL2)
        self.looks(24, "h")
        self.call("bash", {"command": self.RUN}, self.FAIL1)
        self.looks(10, "i")
        d = self.run_guard()
        self.assertIsNone(d.stop_text)
        self.assertEqual(d.log["turns_since_check"], 10)


class Pass18Guessing(unittest.TestCase):
    """Platforms L3a (2026-12-21): each GodotPilot check failed on another made-up Godot 4 name; nothing was looked up."""
    C1 = ('{"exit":1,"seconds":0.4,"errors":[{"message":"Parse Error: Invalid cast. Cannot convert from \\"Node\\" to \\"Environment\\".",'
          '"at":"GDScript::reload (res://scripts/Main.gd:88)","times":1},{"message":"Parse Error: Could not find type \\"SpaceMaterial\\" in the current scope.",'
          '"at":"GDScript::reload (res://scripts/Main.gd:90)","times":1},{"message":"Parse Error: Identifier \\"SpaceMaterial\\" not declared in the current scope."}],"ok":false}')
    C2 = ('{"exit":1,"seconds":0.4,"errors":[{"message":"Parse Error: Could not find type \\"SpaceMaterial\\" in the current scope."},'
          '{"message":"Parse Error: Identifier \\"ConeMesh\\" not declared in the current scope.","at":"GDScript::reload (res://scripts/Main.gd:176)"}],"ok":false}')
    C3 = ('{"exit":0,"seconds":1.6,"errors":[{"message":"Parse Error: Cannot find member \\"AMBIENT_LIGHT\\" in base \\"Environment\\"."},'
          '{"message":"Parse Error: Identifier \\"ConeMesh\\" not declared in the current scope."}],"ok":false}')
    C4 = '{"exit":0,"seconds":1.7,"errors":[{"message":"Parse Error: Identifier \\"ConeMesh\\" not declared in the current scope."}],"ok":false}'
    OK = '{"exit":0,"seconds":1.6,"errors":[],"warnings":[],"ok":true,"ran_seconds":3.0}'
    NOT_A_GUESS = '{"exit":0,"errors":[{"message":"Condition \\"!is_inside_tree()\\" is true. Returning: Transform3D()"}],"ok":false}'

    def setUp(self):
        if hasattr(g, "reset_notes"):
            g.reset_notes()
        self.msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "build the platforms game"}]
        self.n = 0

    def call(self, name, args, result):
        self.n += 1
        self.msgs.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": f"c{self.n}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]})
        self.msgs.append({"role": "tool", "tool_call_id": f"c{self.n}", "content": result})

    def edit(self):
        self.call("edit", {"input": f"[scripts/Main.gd#AB{self.n:02d}]\nPUT 9{self.n}.=9{self.n}:\n+\tpass"}, f"[scripts/Main.gd#CD{self.n:02d}]\n90:\tpass")

    def check(self, res):
        self.call("mcp__godot_pilot_check", {"project": "."}, res)

    def run_guard(self, mode="life"):
        return g.guard_request({"messages": json.loads(json.dumps(self.msgs))}, mode, 262144)

    def guess_note(self, d):
        return [n for n in d.log["notes"] if "names that do not exist" in n]

    def test_names_are_read_from_real_lines(self):
        self.assertEqual(g.guessed_names(self.C1), ["SpaceMaterial"])
        self.assertEqual(g.guessed_names(self.C3), ["AMBIENT_LIGHT", "ConeMesh"])
        self.assertEqual(g.guessed_names("SCRIPT ERROR: Invalid call. Nonexistent function 'get_over_bodies' in base 'Area3D'."), ["get_over_bodies"])
        self.assertEqual(g.guessed_names("Invalid assignment of property or key 'light_intensity' with value of type 'float' on a base object of type 'DirectionalLight3D'."), ["light_intensity"])
        self.assertEqual(g.guessed_names('Parse Error: Function "get_floor()" not found in base self.'), ["get_floor"])
        self.assertEqual(g.guessed_names("AttributeError: module 'bpy' has no attribute 'foo'"), ["foo"])
        self.assertEqual(g.guessed_names(self.NOT_A_GUESS), [])
        self.assertEqual(g.guessed_names("9 TEST(S) FAILED"), [])
        self.assertEqual(g.guessed_names(self.OK), [])

    def test_its_own_names_and_variables_are_not_guesses(self):
        own = {"MovingPlatform", "respawn_point"}
        res = ('Parse Error: Identifier "MovingPlatform" not declared in the current scope. | Parse Error: Identifier "_vel" not declared in the '
               'current scope. | Parse Error: Identifier "heading" not declared in the current scope. | Parse Error: Identifier "ConeMesh" not declared')
        self.assertEqual(g.guessed_names(res, own), ["ConeMesh"])
        self.assertEqual(g.guessed_names("ReferenceError: rooms is not defined"), [])
        self.assertEqual(g.guessed_names("ReferenceError: document is not defined"), [])
        self.assertEqual(g.guessed_names("TypeError: window.addEventListener is not a function"), [])
        self.assertEqual(g.guessed_names("TypeError: THREE.CapsuleGeometry is not a constructor"), ["THREE.CapsuleGeometry"])
        self.call("write", {"path": "scripts/MovingPlatform.gd", "content": "extends StaticBody3D\nclass_name MovingPlatform\nvar speed := 2.0\nfunc move_player(p):\n\tpass"},
                  "Successfully wrote 80 bytes to scripts/MovingPlatform.gd")
        self.check('{"errors":[{"message":"Parse Error: Could not find type \\"MovingPlatform\\" in the current scope."},'
                   '{"message":"Invalid call. Nonexistent function \'move_player\' in base \'StaticBody3D\'."}],"ok":false}')
        self.assertEqual(self.run_guard().log["guess_errors"], 0)

    def test_one_unknown_name_no_note_two_a_note_without_names(self):
        self.edit(); self.check(self.C1)
        d = self.run_guard()
        self.assertEqual(d.log["guess_errors"], 1)
        self.assertFalse(self.guess_note(d))
        self.edit(); self.check(self.C2)
        d = self.run_guard()
        self.assertEqual(d.log["guess_names"], ["SpaceMaterial", "ConeMesh"])
        note = self.guess_note(d)
        self.assertEqual(len(note), 1)
        for name in ("SpaceMaterial", "ConeMesh", "Environment", "CylinderMesh"):      # no names, no fixes, ever
            self.assertNotIn(name, note[0])
        self.assertIn("look it up", note[0])
        sent = g.text_of(d.body["messages"][-1]["content"])
        self.assertIn("[strata-guard]", sent)

    def test_a_lookup_after_the_error_holds_the_note_and_is_logged(self):
        self.edit(); self.check(self.C1); self.edit(); self.check(self.C2)
        self.call("mcp__sear_xng_server_search", {"query": "godot 4.7 cone mesh class"}, "1. PrimitiveMesh - Godot docs")
        d = self.run_guard()
        self.assertFalse(self.guess_note(d))
        self.assertEqual((d.log["lookups"], d.log["lookups_after_guess"]), (1, 1))
        self.call("bash", {"command": "curl -s https://raw.githubusercontent.com/godotengine/godot/4.7-stable/doc/classes/Environment.xml | grep -n member"}, "12: <member")
        self.assertEqual(self.run_guard().log["lookups_after_guess"], 2)
        self.assertFalse(g.is_lookup("read", {"path": "scripts/Main.gd:1-40"}))
        self.assertFalse(g.is_lookup("bash", {"command": "ls -la scripts"}))
        self.assertFalse(g.is_lookup("mcp__godot_pilot_check", {"project": "."}))

    def test_no_note_for_a_model_that_looks_things_up_between_checks(self):
        self.edit(); self.check(self.C1)                       # q4ukis cargo boat: curl of the engine docs between failing checks
        for res in (self.C2, self.C3, self.C4):
            self.call("bash", {"command": "curl -s https://raw.githubusercontent.com/godotengine/godot/4.7-stable/doc/classes/Environment.xml | grep -n member"}, "12: <member")
            self.edit(); self.check(res)
            self.assertFalse(self.guess_note(self.run_guard()))

    def test_no_note_once_the_check_has_no_unknown_names(self):
        self.edit(); self.check(self.C1); self.edit(); self.check(self.C2); self.edit(); self.check(self.OK)
        d = self.run_guard()
        self.assertEqual(d.log["guess_open"], 0)
        self.assertFalse(self.guess_note(d))

    def test_a_chain_of_new_unknown_names_costs_less_life(self):
        for res in (self.C1, self.C2, self.C3, self.C4):
            self.edit(); self.check(res)
        st = g.assess(self.msgs)
        self.assertEqual([e for e in st.history if e[1] < 0],
                         [("new unknown name", -2), ("new unknown name", -2),
                          ("unknown names again, nothing looked up", -5), ("unknown names again, nothing looked up", -5)])
        self.assertEqual(st.life, 86)                          # was 60 before pass 18 (four "does not parse", -10 each)

    def test_with_a_lookup_every_new_name_stays_cheap(self):
        self.edit(); self.check(self.C1)
        self.call("mcp__sear_xng_server_fetch_content", {"url": "https://docs.godotengine.org/en/4.7/classes/class_environment.html"}, "Environment ...")
        for res in (self.C2, self.C3, self.C4):
            self.edit(); self.check(res)
        self.assertEqual([e[1] for e in g.assess(self.msgs).history if e[1] < 0], [-2, -2, -2, -2])

    def test_the_same_unknown_names_again_keep_the_old_cost(self):
        self.edit(); self.check(self.C4); self.edit(); self.check(self.C4)
        drains = [e for e in g.assess(self.msgs).history if e[1] < 0]
        self.assertEqual(drains[0], ("new unknown name", -2))
        self.assertIn(("same error after an edit", -5), drains)

    def test_a_failure_that_is_not_a_made_up_name_scores_as_before(self):
        self.edit(); self.check(self.NOT_A_GUESS)
        self.assertEqual([e for e in g.assess(self.msgs).history if e[1] < 0], [("check failed after an edit", -5)])


class Pass19L4a(unittest.TestCase):
    """Platforms L4a (2026-12-21): soft edit notes ignored, first check at 11 min; after the guess note it asked the engine
    (ClassDB via _apicheck.gd) and never the web; omp cut a repeating thinking stream and sent its own notice."""
    APICHECK = 'flatpak run org.godotengine.Godot --headless -s _apicheck.gd 2>&1 | grep -E "exists:|: (true|false)"'
    APIRES = "class ConeMesh exists: false\nclass CylinderMesh exists: true\nclass BoxMesh exists: true"
    FAIL = '{"exit":0,"errors":[{"message":"Parse Error: Identifier \\"ConeMesh\\" not declared in the current scope."},{"message":"Parse Error: Could not find type \\"SpaceMaterial\\" in the current scope."}],"ok":false}'
    OK = '{"exit":0,"seconds":1.6,"errors":[],"warnings":[],"ok":true,"ran_seconds":3.0}'

    def setUp(self):
        if hasattr(g, "reset_notes"):
            g.reset_notes()
        self.msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "build the platforms game"}]
        self.n = 0

    def call(self, name, args, result):
        self.n += 1
        self.msgs.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": f"c{self.n}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]})
        self.msgs.append({"role": "tool", "tool_call_id": f"c{self.n}", "content": result})

    def write(self, i):
        self.call("write", {"path": f"scripts/f{i}.gd", "content": f"extends Node\n# {i}"}, f"Successfully wrote 20 bytes to scripts/f{i}.gd")

    def run_guard(self, mode="life"):
        return g.guard_request({"messages": json.loads(json.dumps(self.msgs))}, mode, 262144)

    def firm(self, d):
        return [n for n in d.log["notes"] if n.startswith("You MUST verify now")]

    def test_firm_note_from_8_edits_before_any_check_then_every_request(self):
        for i in range(7):
            self.write(i)
        self.assertFalse(self.firm(self.run_guard()))
        self.write(7)
        self.assertTrue(self.firm(self.run_guard()))
        self.write(8)
        self.assertIn("9 edits", self.firm(self.run_guard())[0])

    def test_after_the_first_check_the_firm_note_waits_for_15(self):
        self.write(0)
        self.call("mcp__godot_pilot_check", {"project": "."}, self.OK)
        for i in range(1, 15):
            self.write(i)
        d = self.run_guard()
        self.assertEqual(d.log["checks_run"], 1)
        self.assertFalse(self.firm(d))
        self.write(15)
        self.assertTrue(self.firm(self.run_guard()))

    def test_an_engine_query_is_a_lookup_but_not_a_passed_check(self):
        self.write(0)
        self.call("mcp__godot_pilot_check", {"project": "."}, self.FAIL)
        life_before = g.assess(self.msgs).life
        self.call("bash", {"command": self.APICHECK}, self.APIRES)
        d = self.run_guard()
        self.assertEqual(g.lookup_kind("bash", {"command": self.APICHECK}), "engine")
        self.assertEqual((d.log["lookups_engine_after_guess"], d.log["lookups_web_after_guess"], d.log["lookups_after_guess"]), (1, 0, 1))
        self.assertEqual(d.log["life"], life_before)           # L4a: this run was scored "check passed", life back to 100
        self.assertEqual(d.log["checks_run"], 1)
        self.assertFalse([n for n in d.log["notes"] if "names that do not exist" in n])   # it did look something up

    def test_web_lookups_are_counted_apart(self):
        self.write(0)
        self.call("mcp__godot_pilot_check", {"project": "."}, self.FAIL)
        self.call("mcp__sear_xng_server_search", {"query": "godot 4.7 primitive mesh classes"}, "1. PrimitiveMesh")
        self.call("bash", {"command": "curl -s https://docs.godotengine.org/en/4.7/classes/class_primitivemesh.html | head -50"}, "<html>")
        d = self.run_guard()
        self.assertEqual((d.log["lookups_web"], d.log["lookups_engine"], d.log["lookups_web_after_guess"]), (2, 0, 2))

    def test_the_guess_note_names_web_search_and_no_answer(self):
        self.write(0)
        self.call("mcp__godot_pilot_check", {"project": "."}, self.FAIL)
        note = [n for n in self.run_guard().log["notes"] if "names that do not exist" in n]
        self.assertEqual(len(note), 1)
        self.assertIn("search the web", note[0])
        for name in ("ConeMesh", "SpaceMaterial", "CylinderMesh", "ClassDB"):
            self.assertNotIn(name, note[0])

    def test_omp_loop_notice_is_counted(self):
        self.write(0)
        self.msgs.append({"role": "user", "content": '<system-interrupt reason="thinking_loop_detected">\nLoop guard interrupted prior turn: '
                                                     'near-identical reasoning or response repeated without progress.'})
        self.write(1)
        self.assertEqual(self.run_guard().log["omp_loop_redirects"], 1)


class Pass20PhaseCapsAndWithhold(unittest.TestCase):
    """Godot runs L2a-L4c: turns that hit the 4096 cap were 42-72% of the wall time (kanban: 0%), mostly while planning or
    writing the first files. L4b ignored the firm verify note about nine times."""
    FAIL = '{"exit":0,"errors":[{"message":"Parse Error: Identifier \\"ConeMesh\\" not declared in the current scope."}],"ok":false}'
    OK = '{"exit":0,"seconds":1.6,"errors":[],"warnings":[],"ok":true,"ran_seconds":3.0}'
    TOOLS = [{"type": "function", "function": {"name": n, "parameters": {"type": "object"}}}
             for n in ("bash", "read", "write", "edit", "todo", "mcp__godot_pilot_check", "mcp__sear_xng_server_search")]

    def setUp(self):
        if hasattr(g, "reset_notes"):
            g.reset_notes()
        self.msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "build the platforms game"}]
        self.n = 0

    def call(self, name, args, result):
        self.n += 1
        self.msgs.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": f"c{self.n}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]})
        self.msgs.append({"role": "tool", "tool_call_id": f"c{self.n}", "content": result})

    def write(self, i):
        self.call("write", {"path": f"scripts/f{i}.gd", "content": f"extends Node\n# {i}"}, f"Successfully wrote 20 bytes to scripts/f{i}.gd")

    def run_guard(self, mode="life", tools=True):
        body = {"messages": json.loads(json.dumps(self.msgs))}
        if tools:
            body["tools"] = json.loads(json.dumps(self.TOOLS))
        return g.guard_request(body, mode, 262144)

    def cap(self, d):
        return (d.log["phase"], d.body["reasoning_budget_tokens"])

    def test_cap_follows_the_phase(self):
        self.assertEqual(self.cap(self.run_guard()), ("plan", 8192))                 # the opening plan
        self.call("bash", {"command": "ls -la"}, "total 0")
        self.assertEqual(self.cap(self.run_guard()), ("plan", 8192))
        self.call("todo", {"op": "init", "list": []}, "ok")
        self.assertEqual(self.cap(self.run_guard()), ("plan_more", 1024))            # L2b, L4c: a second capped planning turn
        self.write(0)
        self.assertEqual(self.cap(self.run_guard()), ("build", 1024))                # L4a rows 12-13: 150 s each while writing files
        self.call("mcp__godot_pilot_check", {"project": "."}, self.FAIL)
        self.assertEqual(self.cap(self.run_guard()), ("debug", 4096))                # a failed check: room to think
        self.write(1)
        self.call("mcp__godot_pilot_check", {"project": "."}, self.OK)
        self.assertEqual(self.cap(self.run_guard()), ("steady", 2048))

    def test_a_lower_client_budget_and_the_life_tier_still_win(self):
        body = {"messages": json.loads(json.dumps(self.msgs)), "reasoning_budget_tokens": 512}
        self.assertEqual(g.guard_request(body, "life", 262144).body["reasoning_budget_tokens"], 512)
        g.set_think_cap(1000)
        self.addCleanup(g.set_think_cap, 4096)
        self.assertEqual(self.run_guard().body["reasoning_budget_tokens"], 1000)     # --think-cap below the phase cap

    def test_off_mode_and_the_switch_leave_the_cap_alone(self):
        self.assertNotIn("reasoning_budget_tokens", self.run_guard("off").body)
        g.PHASE_CAPS_ON = False
        self.addCleanup(setattr, g, "PHASE_CAPS_ON", True)
        self.write(0)
        self.assertEqual(self.run_guard().body["reasoning_budget_tokens"], 4096)

    def test_edit_tools_are_withheld_after_three_ignored_firm_notes_only_when_switched_on(self):
        for i in range(11):                                    # firm from 8 (no check yet); 8, 9, 10 ignored -> withhold at 11
            self.write(i)
        d = self.run_guard()
        self.assertEqual(len(d.body["tools"]), len(self.TOOLS))                      # off by default
        self.assertNotIn("tools_withheld", d.log)
        g.WITHHOLD_ON = True
        self.addCleanup(setattr, g, "WITHHOLD_ON", False)
        d = self.run_guard()
        names = [t["function"]["name"] for t in d.body["tools"]]
        self.assertEqual(names, ["bash", "read", "todo", "mcp__godot_pilot_check", "mcp__sear_xng_server_search"])
        self.assertEqual(d.log["tools_withheld"], 2)
        self.assertIsNone(d.stop_text)
        self.assertEqual(len(self.run_guard(tools=False).body.get("tools", [])), 0)  # no tools list: nothing to do, no crash
        self.msgs = self.msgs[:2]; self.n = 0
        for i in range(10):
            self.write(i)
        self.assertEqual(len(self.run_guard().body["tools"]), len(self.TOOLS))       # two ignored: not yet

    def test_tools_come_back_once_a_check_has_run(self):
        g.WITHHOLD_ON = True
        self.addCleanup(setattr, g, "WITHHOLD_ON", False)
        for i in range(12):
            self.write(i)
        self.assertIn("tools_withheld", self.run_guard().log)
        self.call("mcp__godot_pilot_check", {"project": "."}, self.FAIL)
        d = self.run_guard()
        self.assertNotIn("tools_withheld", d.log)
        self.assertEqual(len(d.body["tools"]), len(self.TOOLS))


class Pass20bBodyCapture(unittest.TestCase):
    """--capture-dir: real forwarded bodies for offline probes. It must never slow or fail a request."""
    TOOLS = [{"type": "function", "function": {"name": "bash", "parameters": {"type": "object"}}}]

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(setattr, g, "_capture", None)

    def files(self, cap):
        cap.flush()
        return sorted(os.listdir(self.dir)) if os.path.isdir(self.dir) else []

    def test_reason_first_three_agent_requests_then_only_notes(self):
        cap = g.BodyCapture(self.dir)
        agent = {"messages": [{"role": "user", "content": "x"}], "tools": self.TOOLS}
        self.assertEqual(cap.reason({"messages": [{"role": "user", "content": "title?"}]}, {}), "")   # a side request: no tools
        self.assertEqual([cap.reason(agent, {}) for _ in range(4)], ["first", "first", "first", ""])
        self.assertEqual(cap.reason(agent, {"notes": ["You MUST verify now: 9 edits"]}), "note")
        self.assertEqual(cap.reason(agent, {"notes": ["n"], "tools_withheld": 2}), "withheld")
        self.assertEqual(cap.reason(agent, {"intervention": ["note:1"]}), "note")
        self.assertEqual(cap.reason(None, {}), "")
        self.assertEqual(cap.reason("raw bytes", {}), "")

    def test_file_holds_the_exact_body_and_no_secrets(self):
        cap = g.BodyCapture(self.dir)
        out = json.dumps({"model": "m", "messages": [{"role": "user", "content": "héllo"}], "tools": self.TOOLS}).encode()
        cap.offer("first", out, {"ts": 1.0, "run": "r/1 x", "phase": "plan", "notes": []},
                  {"Authorization": "Bearer sk-not-a-real-key", "X-Api-Key": "k", "Cookie": "c", "Content-Type": "application/json"})
        names = self.files(cap)
        self.assertEqual(names, ["r_1_x-01-first.json"])
        raw = open(os.path.join(self.dir, names[0]), "rb").read()
        self.assertNotIn(b"sk-not-a-real-key", raw)
        d = json.loads(raw)
        self.assertEqual(json.dumps(d["body"]).encode(), out)                      # replayable as it was sent
        self.assertEqual(d["captured"]["headers"]["Authorization"], "[redacted]")
        self.assertEqual(d["captured"]["headers"]["X-Api-Key"], "[redacted]")
        self.assertEqual(d["captured"]["headers"]["Cookie"], "[redacted]")
        self.assertEqual(d["captured"]["headers"]["Content-Type"], "application/json")
        self.assertEqual((d["captured"]["why"], d["captured"]["phase"], d["captured"]["seq"]), ("first", "plan", 1))

    def test_limits_on_files_and_bytes(self):
        cap = g.BodyCapture(self.dir, files=3, max_bytes=250)
        for i in range(3):
            cap.offer("note", b'{"n": %d, "pad": "%s"}' % (i, b"x" * 80), {"run": "r"}, {})
            self.files(cap)                                    # let the writer drain: the queue is small on purpose
        self.assertEqual(len(self.files(cap)), 2)              # the third would pass 250 bytes
        self.assertEqual(cap.skipped, 1)
        cap2 = g.BodyCapture(self.dir + "-b", files=2)
        for i in range(5):
            cap2.offer("note", b"{}", {"run": "q"}, {})
            cap2.flush()
        self.assertEqual((cap2.saved, cap2.skipped), (2, 3))

    def test_a_dead_folder_or_a_full_queue_never_raises_or_waits(self):
        blocker = os.path.join(self.dir, "afile")
        open(blocker, "w").close()
        cap = g.BodyCapture(os.path.join(blocker, "sub"))      # a folder that cannot be made
        t = time.time()
        for i in range(30):
            cap.offer("note", b"{}", {"run": "r"}, {})
        self.assertLess(time.time() - t, 0.5)
        cap.flush()
        self.assertGreater(cap.errors, 0)
        self.assertEqual(cap.saved, 0)
        self.assertEqual(cap.errors + cap.skipped, 30)
        cap.offer("note", b"{}", {"run": object()}, None)      # odd inputs
        cap.offer("note", None, {}, {})

    def test_through_the_proxy_the_request_is_answered_and_saved(self):
        up = socketserver.TCPServer(("127.0.0.1", 0), FakeStrata)
        threading.Thread(target=up.serve_forever, daemon=True).start()
        import argparse
        old = getattr(g.Handler, "cfg", None)
        g.Handler.cfg = argparse.Namespace(mode="life", upstream=f"http://127.0.0.1:{up.server_address[1]}", ctx=262144, log="",
                                           run="cap", timeout=30, control="", retry_max=0)
        px = g.Server(("127.0.0.1", 0), g.Handler)
        threading.Thread(target=px.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (px.shutdown(), up.shutdown(), setattr(g.Handler, "cfg", old)))
        g._capture = g.BodyCapture(self.dir)
        body = {"model": "m", "stream": True, "messages": convo([EDIT, CHECK_OK]), "tools": self.TOOLS}
        r = urllib.request.Request(f"http://127.0.0.1:{px.server_address[1]}/v1/chat/completions", json.dumps(body).encode(),
                                   {"Content-Type": "application/json", "Authorization": "Bearer sk-not-a-real-key"})
        with urllib.request.urlopen(r, timeout=30) as f:
            self.assertIn("[DONE]", f.read().decode())
        names = self.files(g._capture)
        self.assertEqual(len(names), 1)
        raw = open(os.path.join(self.dir, names[0]), "rb").read()
        self.assertNotIn(b"sk-not-a-real-key", raw)
        d = json.loads(raw)
        self.assertEqual(d["body"], FakeStrata.seen[-1])       # exactly what Strata was sent
        self.assertEqual(d["captured"]["why"], "first")


class Pass20cEvidenceNote(unittest.TestCase):
    """Platforms L4c (2026-12-21): three failed checks, each starting with the same line ("Resource file not found:
    res:/scripts/Game.gd"), never fixed; after the first one, two capped thinking turns (195 s) before the next edit."""
    L4C1 = ('{"exit":0,"seconds":1.6,"errors":[{"message":"Resource file not found: [\\"res:/scripts/Game.gd\\"] (expected type: unknown)",'
            '"at":"_load (core/io/resource_loader.cpp:325)","times":1},{"message":"Failed to instantiate an autoload, can\'t load from path: '
            '[\\"res:/scripts/Game.gd\\"].","at":"start (main/main.cpp:4533)","times":1},{"message":"Parse Error: Invalid operands \\"Vector2\\" '
            'and \\"Vector3\\" for \\"!=\\" operator.","at":"GDScript::reload (res://scripts/Player.gd:36)","times":1},{"message":"Parse Error: '
            'Function \\"get_floor()\\" not found in base self.","at":"GDScript::reload (res://scripts/Player.gd:61)","times":1},{"message":'
            '"Parse Error: Cannot infer the type of \\"floor_info\\" variable because the value doesn\'t have a set type.",'
            '"at":"GDScript::reload (res://scripts/Player.gd:61)","times":1}],"ok":false}')
    L4C2 = ('{"exit":0,"errors":[{"message":"Parse Error: Cannot infer the type of \\"s\\" variable because the value doesn\'t have a set type.",'
            '"at":"GDScript::reload (res://scripts/MovingPlatform.gd:40)"},{"message":"Compile Error: Failed to compile depended scripts.",'
            '"at":"GDScript::reload (res://scripts/Player.gd:0)"},{"message":"Failed to load script \\"res://scripts/Player.gd\\" with error '
            '\\"Compilation failed\\".","at":"load (modules/gdscript/gdscript_resource_format.cpp:46)"}],"ok":false}')
    TXT = ('Godot Engine v4.7.2.stable.flathub.ed1daf0bf - https://godotengine.org\n\nWARNING: 2 ObjectDB instances were leaked at exit '
           '(run with `--verbose` for details).\nERROR: Condition "!is_inside_tree()" is true. Returning: Transform3D()\n   at: get_global_transform '
           "(scene/3d/node_3d.cpp:649)\nSCRIPT ERROR: Invalid call. Nonexistent function 'get_over_bodies' in base 'Area3D'.\n"
           "          at: _debug (res://scripts/Player.gd:99)\n")

    def setUp(self):
        if hasattr(g, "reset_notes"):
            g.reset_notes()

    def test_cause_lines_are_quoted_and_knock_on_lines_passed_over(self):
        e = g.key_errors(self.L4C1)
        self.assertEqual(len(e), 2)
        self.assertTrue(e[0].startswith('Resource file not found: ["res:/scripts/Game.gd"]'))
        self.assertNotIn("resource_loader.cpp", e[0])                      # engine source is not the model's file
        self.assertIn("Invalid operands", e[1]); self.assertIn("res://scripts/Player.gd:36", e[1])
        self.assertFalse(any("autoload" in x or "Cannot infer" in x for x in g.key_errors(self.L4C1, 9)))

    def test_cannot_infer_is_kept_when_it_is_the_first_error_at_its_line(self):
        e = g.key_errors(self.L4C2)
        self.assertEqual(len(e), 1)
        self.assertIn('Cannot infer the type of "s"', e[0]); self.assertIn("MovingPlatform.gd:40", e[0])

    def test_plain_text_output_warnings_skipped(self):
        e = g.key_errors(self.TXT)
        self.assertTrue(e[0].startswith('ERROR: Condition "!is_inside_tree()"'))
        self.assertNotIn("node_3d.cpp", e[0])
        self.assertIn("get_over_bodies", e[1]); self.assertIn("res://scripts/Player.gd:99", e[1])
        self.assertEqual(g.key_errors("FAIL  acid dissolves wall\n7 TEST(S) FAILED\n\nCommand exited with code 1")[0], "FAIL  acid dissolves wall")
        self.assertEqual(g.key_errors('{"ok":true,"errors":[]}'), [])
        self.assertEqual(g.key_errors(""), [])
        self.assertLessEqual(max(len(x) for x in g.key_errors("ERROR: " + "x" * 900)), g.EVIDENCE_CHARS)

    def test_the_note_quotes_the_output_and_gives_one_next_action(self):
        d = g.guard_request({"messages": convo([("write", {"path": "scripts/Player.gd", "content": "extends Node"}, "Successfully wrote 12 bytes"),
                                                ("mcp__godot_pilot_check", {"project": "."}, self.L4C1)])}, "life", 262144)
        note = [n for n in d.log["notes"] if n.startswith("The last check failed.")]
        self.assertEqual(len(note), 1)
        self.assertIn('[1] Resource file not found: ["res:/scripts/Game.gd"]', note[0])
        self.assertIn("then run the same check again", note[0])
        self.assertIn("Do not report the task as done until a check passes.", note[0])
        quoted = note[0].split("Start with:")[1].split("Fix only")[0]
        for part in quoted.replace("[1]", "").split("[2]"):                 # every quoted word comes from the check output itself
            self.assertIn(part.strip().split(" (at ")[0][:60], self.L4C1.replace('\\"', '"'))

    def test_no_error_lines_found_keeps_the_short_note(self):
        d = g.guard_request({"messages": convo([("write", {"path": "a.js", "content": "x"}, "ok"),
                                                ("bash", {"command": "node test.mjs"}, "Command exited with code 1")])}, "life", 262144)
        note = [n for n in d.log["notes"] if n.startswith("The last check failed.")]
        self.assertEqual(note, ["The last check failed. Do not report the task as done until a check passes."])

class Pass21ShellWritesAndExperiments(unittest.TestCase):
    """P1 PR2: after a failed check and three empty web searches the model asked the engine with seven shell-written
    scripts. The guard scored them as product checks (3 "passes", a note quoting the experiment's own error)."""
    PROJ = "/home/u/work/abc123"
    FAIL = ('Godot Engine v4.7.2\n\nSCRIPT ERROR: Parse Error: Identifier "ConeMesh" not declared in the current scope.\n'
            '          at: GDScript::reload (res://scripts/spawn.gd:8)\nSCRIPT ERROR: Parse Error: Identifier "SkyMaterial" not '
            'declared in the current scope.\n          at: GDScript::reload (res://scripts/spawn.gd:20)\n'
            'ERROR: Failed to load script "res://scripts/spawn.gd" with error "Parse error".\nEXIT=1\n')
    EMPTY = '{\n  "query": "Godot 4.7 ConeMesh",\n  "number_of_results": 0,\n  "results": [],\n  "unresponsive_engines": [["brave", "too many requests"]]\n}'
    RUN = "timeout 60 flatpak run org.godotengine.Godot --headless --path . -s scripts/%s 2>&1; echo \"EXIT=$?\""

    def setUp(self):
        g.reset_notes() if hasattr(g, "reset_notes") else g._note_last.clear()
        self.steps = [("write", {"path": self.PROJ + "/project.godot", "content": "config_version=5"}, "Successfully wrote 20 bytes"),
                      ("write", {"path": self.PROJ + "/scripts/spawn.gd", "content": "extends SceneTree\nvar c := ConeMesh.new()"}, "Successfully wrote 40 bytes"),
                      ("bash", {"command": f"cd {self.PROJ} && " + self.RUN % "spawn.gd"}, self.FAIL)]

    def probe(self, body, out, where="scripts/test_classes.gd"):
        run = self.RUN % "test_classes.gd" if where.startswith("scripts/") else self.RUN.replace("scripts/%s", where)
        return ("bash", {"command": f"cd {self.PROJ} && cat > {where} <<'EOF'\nextends SceneTree\nfunc _init() -> void:\n\t{body}\n\tquit()\nEOF\n{run}"}, out)

    # ---- 1. files written from the shell
    def test_bash_writes_finds_each_form(self):
        w = lambda c: [x[0] for x in g.bash_writes(c)]
        self.assertEqual(w("cat > src/a.gd <<'EOF'\nvar x := 1 > 0\nEOF"), ["src/a.gd"])
        self.assertEqual(w("cat <<EOF > b.py\nprint('a > b')\nEOF\npython b.py"), ["b.py"])
        self.assertEqual(w("echo 'x' > c.txt; echo y >> notes.md"), ["notes.md"])            # .txt: an output capture, not an edit
        self.assertEqual(w("printf 'a\\n' > d.cfg && echo ok"), ["d.cfg"])
        self.assertEqual(w("echo hi | tee e.json"), ["e.json"])
        self.assertEqual(w("cd /proj && cat > \"main.js\" <<EOF\nlet a = 1;\nEOF"), ["/proj/main.js"])

    def test_bash_writes_ignores_output_captures_and_code_in_bodies(self):
        w = lambda c: [x[0] for x in g.bash_writes(c)]
        self.assertEqual(w("godot --headless --path . 2>&1 | tee out.log"), [])
        self.assertEqual(w("npm test > /dev/null 2>&1; echo \"EXIT=$?\""), [])
        self.assertEqual(w("node -e \"if (a > b) console.log(1)\""), [])
        self.assertEqual(w("python3 - <<'PY'\nopen('x.py','w').write('a > b')\nprint('cat > y.py')\nPY"), [])
        self.assertEqual(w("godot --check-only > result.txt"), [])                            # not cat/echo/printf: a capture
        self.assertEqual(w("git commit -m 'echo > file'"), [])

    def test_literal_flag_tells_whole_content_from_built_on_content(self):
        lit = lambda c: [x[2] for x in g.bash_writes(c)]
        self.assertEqual(lit("cat > a.gd <<EOF\nx\nEOF"), [True])
        self.assertEqual(lit("printf 'x' > a.gd"), [True])
        self.assertEqual(lit("cat >> a.gd <<EOF\nx\nEOF"), [False])
        self.assertEqual(lit("cat stubs.js sim.js > all.js"), [False])
        self.assertEqual(lit("echo x | tee a.gd"), [False])

    def test_product_file_written_from_the_shell_counts_as_an_edit(self):
        self.steps.append(("bash", {"command": f"cd {self.PROJ} && cat > scripts/spawn.gd <<'EOF'\nextends SceneTree\nEOF"}, "(no output, exit code 0)"))
        st = g.assess(convo(self.steps))
        self.assertEqual((st.bash_edits, st.edits_since_check, st.modifies_since_verify, st.edits_since_fail), (1, 1, 1, 1))
        self.assertEqual(st.stages["modify"], 3)

    def test_thirty_shell_writes_with_no_check_reach_the_stop(self):
        steps = [("write", {"path": self.PROJ + "/a.py", "content": "x"}, "ok")]
        steps += [("bash", {"command": f"cd {self.PROJ} && cat > f{i}.py <<EOF\nx = {i}\nEOF"}, "") for i in range(30)]
        d = g.guard_request({"messages": convo(steps)}, "life", 262144)
        self.assertEqual(d.log["action"], "stop_unverified")

    def test_write_then_run_in_one_command_is_edit_then_check(self):
        steps = self.steps + [("bash", {"command": f"cd {self.PROJ} && cat > scripts/spawn.gd <<'EOF'\nextends SceneTree\nEOF\n" + self.RUN % "spawn.gd"},
                               "Godot Engine v4.7.2\nSPAWN OK\nEXIT=0\n")]
        st = g.assess(convo(steps))
        self.assertEqual((st.bash_edits, st.edits_since_check, st.checks_run, st.passes, st.own_probes), (1, 0, 2, 1, 0))
        self.assertIs(st.last_verify_ok, True)

    def test_run_then_write_leaves_the_edit_unchecked(self):
        steps = self.steps + [("bash", {"command": f"cd {self.PROJ} && " + self.RUN % "spawn.gd" + " ; printf 'extends SceneTree\\n' > scripts/spawn.gd"}, self.FAIL)]
        st = g.assess(convo(steps))
        self.assertEqual((st.bash_edits, st.edits_since_check), (1, 1))

    def test_scratch_and_temp_targets_are_not_edits(self):
        for target in ("/tmp/x.gd", "_probe.gd", "probe2.gd", "_probe/project.godot"):
            steps = self.steps + [("bash", {"command": f"cd {self.PROJ} && cat > {target} <<EOF\nx\nEOF"}, "")]
            self.assertEqual(g.assess(convo(steps)).bash_edits, 0, target)

    # ---- 2. its own experiments are not product checks
    def test_p1_experiments_do_not_count_as_checks_or_passes(self):
        steps = self.steps + [
            self.probe("var c := ConeMesh.new()", "Godot Engine v4.7.2\n\nERROR: Attempt to open script '/tmp/test_classes.gd' resulted in error 'File not found'.\nEXIT=1\n", "/tmp/test_classes.gd"),
            self.probe("var c := ConeMesh.new()", self.FAIL.replace("spawn.gd", "test_classes.gd")),
            self.probe('print("ConeMesh exists:", Engine.has_singleton("x"))', "Godot Engine v4.7.2\n\nstart\nConeMesh exists:false\nSPAWN OK\nEXIT=0\n"),
            self.probe("var s := Sky.new()\n\tprint(s)", "Godot Engine v4.7.2\n\n<Sky#-9223372>\nSPAWN OK\nEXIT=0\n")]
        st = g.assess(convo(steps))
        self.assertEqual((st.checks_run, st.passes, st.own_probes, st.bash_edits), (1, 0, 4, 0))
        self.assertIs(st.last_verify_ok, False)                       # the product check is still the failed one
        self.assertIn("spawn.gd", " ".join(st.last_check_errors))     # and its errors are still the ones quoted
        self.assertNotIn("test_classes", " ".join(st.last_check_errors))
        self.assertEqual(st.lookups_engine, 4)

    def test_experiment_error_is_never_quoted_as_the_failed_check(self):
        steps = self.steps + [self.probe("var c := ConeMesh.new()", "ERROR: Attempt to open script '/tmp/test_classes.gd' resulted in error 'File not found'.\nEXIT=1\n", "/tmp/test_classes.gd")]
        d = g.guard_request({"messages": convo(steps)}, "life", 262144)
        self.assertNotIn("test_classes", " ".join(d.log.get("notes") or []))

    def test_shell_written_test_that_names_the_product_is_a_real_check(self):
        steps = self.steps + [("bash", {"command": f"cd {self.PROJ} && cat > scripts/test_spawn.gd <<'EOF'\nextends SceneTree\nfunc _init():\n\tvar s = load(\"res://scripts/spawn.gd\")\n\tquit()\nEOF\n" + self.RUN % "test_spawn.gd"},
                               "Godot Engine v4.7.2\nSPAWN OK\nEXIT=0\n")]
        st = g.assess(convo(steps))
        self.assertEqual((st.own_probes, st.checks_run, st.passes), (0, 2, 1))

    def test_script_that_drives_the_page_or_reads_a_screenshot_is_a_real_check(self):
        base = [("write", {"path": "/home/u/proj/index.html", "content": "<html>"}, "ok")]
        for body, run in (("await page.goto('http://localhost:8000/')", "node /tmp/cdp.mjs"),
                          ("const png = fs.readFileSync(process.argv[2])", "node /tmp/pngcheck.mjs shot.png")):
            name = run.split()[1]
            steps = base + [("bash", {"command": f"cd /home/u/proj && cat > {name} <<'EOF'\n{body}\nEOF\n{run}"}, "ok 3 checks passed")]
            st = g.assess(convo(steps))
            self.assertEqual((st.own_probes, st.checks_run, st.passes), (0, 1, 1), run)

    def test_script_built_from_unseen_content_is_a_real_check(self):
        steps = [("write", {"path": "/home/u/proj/index.html", "content": "<html>"}, "ok"),
                 ("bash", {"command": "cd /tmp\ncat sand_stubs.js sand.js sand_tests.js > sand_combined.js\nnode sand_combined.js"}, "12 passed")]
        st = g.assess(convo(steps))
        self.assertEqual((st.own_probes, st.checks_run, st.passes), (0, 1, 1))

    def test_run_in_temp_folder_without_writing_stays_a_real_check(self):
        steps = [("write", {"path": "/home/u/proj/index.html", "content": "<html>"}, "ok"),
                 ("bash", {"command": "cd /tmp && node sand_test.js"}, "12 passed")]
        self.assertEqual(g.assess(convo(steps)).own_probes, 0)

    def test_throwaway_project_in_temp_folder_is_an_experiment(self):
        steps = self.steps + [("bash", {"command": "mkdir -p /tmp/minimal && cd /tmp/minimal && cat > project.godot <<EOF\nconfig_version=5\nEOF\ncat > main.gd <<EOF\nextends Node\nEOF\ngodot --headless --path . --quit 2>&1 | head"}, "Godot Engine v4.7.2\n")]
        st = g.assess(convo(steps))
        self.assertEqual((st.own_probes, st.passes, st.bash_edits, st.checks_run), (1, 0, 0, 1))

    def test_nothing_is_an_experiment_before_a_product_file_exists(self):
        steps = [("bash", {"command": "cat > main.py <<EOF\nprint('hi')\nEOF\npython3 -m pytest main.py"}, "1 passed")]
        st = g.assess(convo(steps))
        self.assertEqual((st.own_probes, st.bash_edits, st.passes), (0, 1, 1))

    def test_file_later_written_by_an_edit_tool_is_product(self):
        steps = self.steps + [self.probe("print(1)", "1\nEXIT=0\n"),
                              ("write", {"path": self.PROJ + "/scripts/test_classes.gd", "content": "extends SceneTree"}, "Successfully wrote"),
                              ("bash", {"command": f"cd {self.PROJ} && " + self.RUN % "test_classes.gd"}, "Godot Engine\nEXIT=0\n")]
        st = g.assess(convo(steps))
        self.assertEqual((st.own_probes, st.passes), (1, 1))

    def test_engine_lookup_that_passes_is_not_a_pass(self):
        steps = self.steps + [("bash", {"command": f"cd {self.PROJ} && godot --headless --doctool /tmp/doc && grep -r ConeMesh /tmp/doc | head"}, "CylinderMesh.xml: ...")]
        st = g.assess(convo(steps))
        self.assertEqual(st.passes, 0)

    # ---- empty lookups and the "use what you found" note
    def test_empty_search_is_not_a_lookup(self):
        steps = self.steps + [("mcp__sear_xng_server_search", {"query": "Godot 4.7 ConeMesh"}, self.EMPTY)] * 1
        steps += [("mcp__sear_xng_server_search", {"query": "site:docs.godotengine.org ConeMesh"}, self.EMPTY)]
        d = g.guard_request({"messages": convo(steps)}, "life", 262144)
        self.assertEqual((d.log["lookups_empty"], d.log["lookups_web"], d.log["lookups"], d.log["lookups_since_fail"]), (2, 0, 0, 0))

    def test_search_with_results_still_counts(self):
        steps = self.steps + [("mcp__sear_xng_server_search", {"query": "Godot 4.7 CylinderMesh"},
                               '{"query": "q", "number_of_results": 3, "results": [{"title": "CylinderMesh", "url": "https://docs.godotengine.org/x"}]}')]
        st = g.assess(convo(steps))
        self.assertEqual((st.lookups_empty, st.lookups_web, st.lookups_since_fail), (0, 1, 1))

    def apply_notes(self, steps):
        d = g.guard_request({"messages": convo(steps)}, "life", 262144)
        return [n for n in d.log.get("notes") or [] if n.startswith("You have looked things up")]

    def test_apply_note_after_three_answered_lookups_and_no_edit(self):
        ok = "Godot Engine v4.7.2\n\nCylinderMesh\nProceduralSkyMaterial\nSPAWN OK\nEXIT=0\n"
        steps = self.steps + [self.probe("print(ClassDB.class_exists(\"ConeMesh\"))", ok), self.probe("print(ClassDB.get_class_list())", ok)]
        self.assertEqual(self.apply_notes(steps), [])
        steps.append(self.probe("print(ClassDB.class_get_property_list(\"Sky\"))", ok))
        notes = self.apply_notes(steps)
        self.assertEqual(len(notes), 1)
        self.assertIn("3 times", notes[0])
        for word in ("CylinderMesh", "ProceduralSkyMaterial", "spawn.gd", "ConeMesh"):    # the note carries no answer and no file name
            self.assertNotIn(word, notes[0])

    def test_apply_note_not_for_empty_or_broken_lookups(self):
        steps = self.steps + [("mcp__sear_xng_server_search", {"query": f"q{i}"}, self.EMPTY) for i in range(3)]
        steps += [self.probe("var c := ConeMesh.new()", self.FAIL.replace("spawn.gd", "test_classes.gd"))] * 2
        self.assertEqual(self.apply_notes(steps), [])

    def test_apply_note_stops_once_a_product_file_is_edited(self):
        ok = "Godot Engine v4.7.2\n\nCylinderMesh\nSPAWN OK\nEXIT=0\n"
        steps = self.steps + [self.probe(f"print(ClassDB.class_exists(\"C{i}\"))", ok) for i in range(4)]
        steps.append(("edit", {"path": self.PROJ + "/scripts/spawn.gd", "input": "PUT 2.=2:\n+var c := CylinderMesh.new()"}, "ok"))
        self.assertEqual(self.apply_notes(steps), [])

    def test_apply_note_not_while_the_check_passes(self):
        ok = "Godot Engine v4.7.2\n\nCylinderMesh\nSPAWN OK\nEXIT=0\n"
        steps = self.steps[:2] + [("bash", {"command": f"cd {self.PROJ} && " + self.RUN % "spawn.gd"}, "Godot Engine\nSPAWN OK\nEXIT=0\n")]
        steps += [self.probe(f"print(ClassDB.class_exists(\"C{i}\"))", ok) for i in range(4)]
        self.assertEqual(self.apply_notes(steps), [])

    # ---- 4. the debug cap
    def test_debug_cap_full_right_after_the_failed_check_then_lower(self):
        d = g.guard_request({"messages": convo(self.steps)}, "life", 262144)
        self.assertEqual((d.log["phase"], d.log["think_cap"]), ("debug", 4096))
        steps = self.steps + [("read", {"path": self.PROJ + "/scripts/spawn.gd"}, "extends SceneTree")]
        d = g.guard_request({"messages": convo(steps)}, "life", 262144)
        self.assertEqual((d.log["phase"], d.log["think_cap"]), ("debug_more", 2048))
        steps.append(("bash", {"command": f"cd {self.PROJ} && " + self.RUN % "spawn.gd"}, self.FAIL))
        d = g.guard_request({"messages": convo(steps)}, "life", 262144)
        self.assertEqual((d.log["phase"], d.log["think_cap"]), ("debug", 4096))

    # ---- 3. status
    def test_status_reports_the_capture_folder(self):
        import inspect
        src = inspect.getsource(g.Handler)
        self.assertIn('"capture_dir": _capture.dir', src)
        self.assertIn('st["capture_dir"] = None', src)


class Pass22FenceBlocks(unittest.TestCase):
    """L5b: the fence refused three writes at 8 edits; the guard counted them as edits 9-11 and said so in its note."""
    GATE = "Blocked: 8 edits with no check. Run the build or check now."
    OUT = "Blocked: outside this project folder. Work only inside the current project folder."

    def setUp(self):
        g._note_last.clear()
        self.steps = [("write", {"path": f"/p/scripts/f{i}.gd", "content": "extends Node"}, "Successfully wrote 12 bytes") for i in range(8)]

    def test_blocked_writes_are_not_edits(self):
        steps = self.steps + [("write", {"path": f"/p/scripts/g{i}.gd", "content": "extends Node"}, self.GATE) for i in range(3)]
        st = g.assess(convo(steps))
        self.assertEqual((st.edits_since_check, st.modifies_since_verify, st.stages["modify"], st.fence_blocks), (8, 8, 8, 3))
        self.assertEqual(len(st.files), 8)
        d = g.guard_request({"messages": convo(steps)}, "life", 262144)
        self.assertIn("8 edits with no check", " ".join(d.log["notes"]))
        self.assertEqual(d.log["fence_blocks"], 3)

    def test_blocked_calls_are_not_a_loop_or_a_failure(self):
        same = ("write", {"path": "/p/scripts/g.gd", "content": "extends Node"}, self.GATE)
        st = g.assess(convo(self.steps + [same] * 6))
        self.assertEqual((st.life, st.strike), (100, 1))

    def test_blocked_check_is_not_a_check(self):
        steps = self.steps + [("bash", {"command": "cd /p && godot --headless --path . --quit > ~/out.txt"}, self.OUT)]
        st = g.assess(convo(steps))
        self.assertEqual((st.checks_run, st.edits_since_check, st.stages["verify"], st.fence_blocks), (0, 8, 0, 1))
        self.assertIsNone(st.last_verify_ok)

    def test_blocked_shell_write_is_not_an_edit(self):
        steps = self.steps + [("bash", {"command": "cd /p && cat > scripts/h.gd <<EOF\nextends Node\nEOF"}, self.GATE)]
        self.assertEqual(g.assess(convo(steps)).bash_edits, 0)

    def test_text_that_only_mentions_blocked_still_counts(self):
        steps = self.steps + [("write", {"path": "/p/scripts/g.gd", "content": "x"}, "Successfully wrote 1 bytes"),
                              ("bash", {"command": "cd /p && npm test"}, "FAIL\nError: Blocked: 8 edits with no check was printed by the app")]
        st = g.assess(convo(steps))
        self.assertEqual((st.stages["modify"], st.checks_run, st.fence_blocks), (9, 1, 0))


class Pass22LoadIsNotPlay(unittest.TestCase):
    """L5b: 7 passing checks, all "it loads"; the play test scored 2 of 7. The model never exercised the requirements."""
    LOAD = ("bash", {"command": "cd /p && timeout 60 flatpak run org.godotengine.Godot --headless --path . --quit 2>&1 | head -50"}, "Godot Engine v4.7.2\n")
    PILOT = ("mcp__godot_pilot_check", {"project": ".", "seconds": 4}, '{"exit":0,"errors":[],"warnings":[],"ok":true}')
    CAPTURE = ("mcp__godot_pilot_capture", {"project": ".", "at_seconds": [0.5, 2]}, '{"exit":0,"errors":[],"ok":true,"frames":2}')
    READ = ("read", {"path": "/p/scenes/Main.tscn"}, "[gd_scene]")

    def setUp(self):
        g._note_last.clear()
        self.base = [("write", {"path": "/p/scripts/Player.gd", "content": "extends CharacterBody3D"}, "Successfully wrote 20 bytes")]

    def play(self, steps):
        d = g.guard_request({"messages": convo(steps)}, "life", 262144)
        return [n for n in d.log.get("notes") or [] if n.startswith("The project starts without errors")], d.log

    def test_check_kinds(self):
        self.assertEqual(g.check_kind("bash", self.LOAD[1]), "smoke")
        self.assertEqual(g.check_kind("mcp__godot_pilot_check", {}), "smoke")
        self.assertEqual(g.check_kind("mcp__godot_pilot_capture", {}), "look")
        self.assertEqual(g.check_kind("bash", {"command": "godot --headless --path . -s scripts/TestRun.gd"}), "behave")
        self.assertEqual(g.check_kind("bash", {"command": "npm test"}), "behave")
        self.assertEqual(g.check_kind("bash", {"command": "node test-sim.mjs"}), "behave")
        self.assertEqual(g.check_kind("eval", {"code": "await tab.click('#add')"}), "behave")
        self.assertEqual(g.check_kind("bash", {"command": "curl -s localhost:8000 | head"}), "smoke")

    def test_note_after_two_passing_load_checks_and_four_turns(self):
        self.assertEqual(self.play(self.base + [self.LOAD, self.READ, self.READ, self.READ, self.READ])[0], [])    # one pass only
        self.assertEqual(self.play(self.base + [self.LOAD, self.LOAD, self.READ])[0], [])                          # too soon
        notes, log = self.play(self.base + [self.LOAD, self.READ, self.LOAD, self.READ, self.READ])
        self.assertEqual(len(notes), 1)
        self.assertEqual((log["smoke_passes"], log["behave_checks"]), (2, 0))
        for word in ("key", "door", "platform", "Input", ".gd"):          # no answer, no file, nothing from the task
            self.assertNotIn(word, notes[0])

    def test_frames_alone_do_not_count_as_exercising_it(self):
        notes, log = self.play(self.base + [self.LOAD, self.CAPTURE, self.PILOT, self.CAPTURE, self.READ])
        self.assertEqual((len(notes), log["look_checks"], log["smoke_passes"]), (1, 2, 2))

    def test_no_note_once_a_behaviour_check_was_run(self):
        test = ("bash", {"command": "cd /p && godot --headless --path . -s scripts/TestRun.gd"}, "keys collected: 3\nPASS")
        self.assertEqual(self.play(self.base + [self.LOAD, self.LOAD, test, self.READ, self.READ, self.READ])[0], [])

    def test_no_note_while_the_check_fails_or_before_any_pass(self):
        bad = (self.LOAD[0], self.LOAD[1], "SCRIPT ERROR: Parse Error: Identifier \"X\" not declared\nERROR: Failed to load script")
        self.assertEqual(self.play(self.base + [bad, self.READ, self.READ])[0], [])
        self.assertEqual(self.play(self.base + [self.LOAD, self.LOAD, self.READ, self.READ, bad])[0], [])

    def test_no_note_for_a_run_that_tests_from_the_start(self):
        steps = [("write", {"path": "/p/app.js", "content": "x"}, "ok"), ("bash", {"command": "cd /p && npm test"}, "5 tests passed"), self.READ, self.READ]
        self.assertEqual(self.play(steps)[0], [])


class Pass23OtherTaskTypes(unittest.TestCase):
    """The rules were tuned on one Godot task. These pin the same behaviour for web/JS, TypeScript, Python, Blender and others."""

    def setUp(self):
        g._note_last.clear()

    # ---- the error quote
    def test_quote_takes_the_cause_not_the_line_that_announces_it(self):
        out = "ToolError: tab.evaluate() threw a JavaScript exception:\nSyntaxError: Unexpected token ';'.\n    at browser.call (js-cell-60.js)\n"
        self.assertEqual(g.key_errors(out), ["SyntaxError: Unexpected token ';'."])

    def test_quote_python_traceback_with_its_innermost_place(self):
        out = ('Traceback (most recent call last):\n  File "/p/run.py", line 3, in <module>\n    step()\n  File "/p/sim.py", line 42, in step\n'
               "    grid[y][x] = cell.kind\nAttributeError: 'Cell' object has no attribute 'kind'\n")
        self.assertEqual(g.key_errors(out), ["AttributeError: 'Cell' object has no attribute 'kind' (at /p/sim.py:42)"])

    def test_quote_node_error_with_the_first_project_frame(self):
        out = ("TypeError: Cannot read properties of undefined (reading 'map')\n    at Module._load (node:internal/modules/cjs/loader:1226:37)\n"
               "    at renderColumn (/p/src/board.js:88:21)\n")
        self.assertEqual(g.key_errors(out), ["TypeError: Cannot read properties of undefined (reading 'map') (at /p/src/board.js:88)"])

    def test_quote_compilers_and_test_runners(self):
        for out, want in (("src/app.ts(12,7): error TS2339: Property 'mesh' does not exist on type 'Scene'.\nFound 1 error.", "error TS2339"),
                          ("error[E0425]: cannot find value `x` in this scope\n --> src/main.rs:4:5", "error[E0425]"),
                          ("main.c:4:5: error: 'x' undeclared (first use in this function)", "undeclared"),
                          ("not ok 3 - card moves to Done\n  ---\n", "not ok 3"),
                          ("FAILED tests/test_grid.py::test_fall - AssertionError: assert 3 == 2\n1 failed, 4 passed", "test_fall"),
                          ("FAIL src/board.test.js\n  ● moves a card", "FAIL src/board.test.js")):
            q = g.key_errors(out)
            self.assertTrue(q and want in q[0], (out, q))

    def test_quote_exception_wrapped_in_json_by_a_tool(self):
        out = ('ERROR: {"exception_type": "AttributeError", "message": "\'Scene\' object has no attribute \'node_tree\'", "traceback": '
               '"Traceback (most recent call last):\\n  File \\"/home/u/.config/x/scripts/addons/tool.py\\", line 2455, in execute_code\\n'
               '    exec(code, namespace)\\n  File \\"<string>\\", line 5, in <module>\\nAttributeError: ..."}')
        self.assertEqual(g.key_errors(out), ["AttributeError: 'Scene' object has no attribute 'node_tree'"])     # the tool's own file is not quoted

    # ---- unknown names
    def test_unknown_library_names_in_other_ecosystems(self):
        for out, name in (("TypeError: THREE.SphereBufferGeometry is not a constructor", "THREE.SphereBufferGeometry"),
                          ("Error: Cannot find module 'three/addons/controls/OrbitControls'", "three/addons/controls/OrbitControls"),
                          ("src/a.ts(1,10): error TS2305: Module '\"three\"' has no exported member 'Geometry'.", "Geometry"),
                          ("AttributeError: 'Scene' object has no attribute 'node_tree'", "node_tree"),
                          ("ModuleNotFoundError: No module named 'pygame_gui'", "pygame_gui"),
                          ("TypeError: Light.__init__() got an unexpected keyword argument 'energy'", "energy"),
                          ("error[E0599]: no method named `push_front` found for struct `Vec<i32>`", "push_front")):
            self.assertEqual(g.guessed_names(out), [name], out)

    def test_bugs_in_its_own_code_are_not_unknown_names(self):
        self.assertEqual(g.guessed_names("AttributeError: 'Cell' object has no attribute 'kind'", {"Cell"}), [])
        self.assertEqual(g.guessed_names("AttributeError: 'NoneType' object has no attribute 'location'"), [])
        self.assertEqual(g.guessed_names("error TS2339: Property 'mesh' does not exist on type 'Board'.", {"Board"}), [])
        self.assertEqual(g.guessed_names("TypeError: Light.__init__() got an unexpected keyword argument 'energy'", {"Light"}), [])
        self.assertEqual(g.guessed_names("Error: Cannot find module './board.js'"), [])
        self.assertEqual(g.guessed_names("TypeError: cards.forEach is not a function"), [])
        self.assertEqual(g.guessed_names("ReferenceError: total is not defined"), [])

    def test_real_type_called_like_a_function_is_not_an_unknown_name(self):
        out = ('SCRIPT ERROR: Parse Error: Function "Node3D()" not found in base self.\nSCRIPT ERROR: Parse Error: Function "Camera3D()" not found in base self.\n'
               'SCRIPT ERROR: Parse Error: Identifier "PointLight3D" not declared in the current scope.\n'
               'SCRIPT ERROR: Parse Error: Function "add_root_node()" not found in base self.\n')
        self.assertEqual(g.guessed_names(out), ["PointLight3D", "add_root_node"])                 # L5c: 4 of 6 names were real classes

    # ---- checks the guard could not see
    def test_tool_called_from_the_shell_is_classed_by_its_name(self):
        self.assertEqual(g.stage_of("bash", {"command": "jq -Rs '{code: .}' .build/s9.py > .build/a9.json && mcp__blender_execute_blender_code @.build/a9.json"})[0], "verify")
        self.assertEqual(g.stage_of("bash", {"command": "mcp__blender_pilot_render_camera -j '{}'"})[0], "verify")
        self.assertEqual(g.stage_of("bash", {"command": "mcp__blender_get_scene_info -j '{}'"})[0], "other")
        self.assertEqual(g.stage_of("bash", {"command": "mcp__blender_execute_blender_code --help"})[0], "other")
        self.assertEqual(g.stage_of("bash", {"command": "echo mcp__x_run_code is a tool"})[0], "other")
        self.assertEqual(g.stage_of("mcp__blender_execute_blender_code", {"code": "import bpy"})[0], "verify")
        self.assertEqual(g.stage_of("mcp__py_run_python", {"code": "print(1)"})[0], "verify")

    def test_scripts_run_through_a_tool_do_not_draw_the_verify_notes(self):
        steps = []
        for i in range(12):
            steps.append(("write", {"path": f"/p/.build/s{i}.py", "content": "import bpy"}, "Successfully wrote 10 bytes"))
            steps.append(("bash", {"command": f"jq -Rs '{{code: .}}' .build/s{i}.py > .build/a.json && mcp__blender_execute_blender_code @.build/a.json"},
                          "Code executed successfully: objects: 45"))
        d = g.guard_request({"messages": convo(steps)}, "life", 262144)
        self.assertEqual(d.log["action"], "guarded")
        self.assertEqual([n for n in d.log.get("notes") or [] if "verify" in n.lower() or "without a check" in n], [])
        self.assertEqual(d.log["edits_since_check"], 0)

    def test_check_kind_reads_the_command_not_the_code(self):
        self.assertEqual(g.check_kind("mcp__blender_execute_blender_code", {"code": "# build the scene\nbpy.ops.render.render()"}), "behave")
        self.assertEqual(g.check_kind("bash", {"command": "cd .build && node run.mjs"}), "behave")
        self.assertEqual(g.check_kind("bash", {"command": "npm run build"}), "smoke")
        self.assertEqual(g.check_kind("bash", {"command": "python3 -m py_compile sim.py"}), "smoke")
        self.assertEqual(g.check_kind("bash", {"command": "python3 - <<'PY'\nprint('--quit')\nPY"}), "behave")
        self.assertEqual(g.check_kind("mcp__godot_pilot_check", {}), "smoke")
        self.assertEqual(g.check_kind("mcp__web_lint", {}), "smoke")

    def test_check_commands_of_other_toolchains(self):
        for c in ("go test ./...", "cd api && dotnet test", "./gradlew test", "mvn -q verify", "pnpm test", "yarn build", "rspec spec/",
                  "ruby test_board.rb", "mypy src/", "vitest run", "pytest -q", "npm test", "cargo test", "python3 sim.py"):
            self.assertTrue(g.is_verify_cmd(c), c)
        for c in ("go mod tidy", "dotnet new console", "pnpm install", "ls test/", "git commit -m 'go test passes'"):
            self.assertFalse(g.is_verify_cmd(c), c)

    # ---- names that outlive a lookup, and names in its own experiments
    P = "/home/u/proj"
    FAIL = 'SCRIPT ERROR: Parse Error: Identifier "PointLight3D" not declared in the current scope.\n   at: GDScript::reload (res://a.gd:3)\nSCRIPT ERROR: Parse Error: Identifier "ConeMesh" not declared in the current scope.\n   at: GDScript::reload (res://a.gd:9)\n'
    HIT = '{"query": "q", "number_of_results": 20, "results": [{"link": "https://docs.example.org/x"}]}'

    def base(self):
        return [("write", {"path": self.P + "/project.godot", "content": "x"}, "ok"), ("write", {"path": self.P + "/a.gd", "content": "extends Node"}, "ok"),
                ("bash", {"command": f"cd {self.P} && godot --headless --path . --quit"}, self.FAIL)]

    def test_same_unknown_name_after_a_lookup_gets_its_own_note(self):
        steps = self.base() + [("mcp__sear_xng_server_search", {"query": "q"}, self.HIT), ("edit", {"path": self.P + "/a.gd", "input": "x"}, "ok"),
                               ("bash", {"command": f"cd {self.P} && godot --headless --path . --quit"}, self.FAIL.split("SCRIPT ERROR: Parse Error: Identifier \"ConeMesh")[0])]
        d = g.guard_request({"messages": convo(steps)}, "life", 262144)
        again = [n for n in d.log["notes"] if n.startswith("You looked things up, and the check still reports")]
        self.assertEqual(len(again), 1)
        self.assertIn("PointLight3D", again[0])
        self.assertNotIn("ConeMesh", again[0])
        self.assertEqual(d.log["guess_survivors"], ["PointLight3D"])

    def test_no_survivor_note_without_a_lookup_or_when_the_names_changed(self):
        check = ("bash", {"command": f"cd {self.P} && godot --headless --path . --quit"}, self.FAIL)
        d = g.guard_request({"messages": convo(self.base() + [("edit", {"path": self.P + "/a.gd", "input": "x"}, "ok"), check])}, "life", 262144)
        self.assertEqual(d.log["guess_survivors"], [])
        other = (check[0], check[1], 'SCRIPT ERROR: Parse Error: Identifier "WorldLight3D" not declared in the current scope.\n')
        d = g.guard_request({"messages": convo(self.base() + [("mcp__sear_xng_server_search", {"query": "q"}, self.HIT), other])}, "life", 262144)
        self.assertEqual(d.log["guess_survivors"], [])

    def test_unknown_names_in_its_own_experiment_count_and_prompt_the_note(self):
        ok = (("bash", {"command": f"cd {self.P} && godot --headless --path . --quit"}, "Godot Engine v4.7.2\n"))
        exp = lambda body: ("bash", {"command": f"cd {self.P} && cat > _envtest.gd <<'EOF'\n{body}\nEOF\ngodot --headless --path . -s _envtest.gd"},
                            'SCRIPT ERROR: Parse Error: Identifier "File" not declared in the current scope.\n   at: GDScript::reload (res://_envtest.gd:8)\n'
                            'SCRIPT ERROR: Parse Error: Identifier "Directory" not declared in the current scope.\n')
        steps = self.base()[:2] + [ok, exp("var f = File.new()")]
        d = g.guard_request({"messages": convo(steps)}, "life", 262144)
        self.assertEqual((d.log["guess_probe_open"], d.log["guess_errors"], d.log["checks_run"]), (2, 2, 1))
        self.assertEqual(len([n for n in d.log["notes"] if "names that do not exist" in n]), 1)
        self.assertIs(g.assess(convo(steps)).last_verify_ok, True)                            # the product check still stands as passed

    # ---- every note is task-neutral
    def test_no_note_text_names_a_task_an_engine_or_a_tool(self):
        import inspect
        src = inspect.getsource(g.guard_request)
        texts = " ".join(re.findall(r'"((?:[^"\\]|\\.)*)"', src))
        for word in ("godot", "blender", "three", "kanban", "platform", "key", "door", "spike", "checkpoint", "player", "wasd", "pilot",
                     "gdscript", "tscn", "bpy", "frame", "capture", "ClassDB", "sand", "dungeon"):
            self.assertNotRegex(texts, r"(?i)\b" + word + r"s?\b", word)


class Pass24SkillsRulesAndNotes(unittest.TestCase):
    """Real use loads skills, rules and AGENTS.md; clean tests load none. The guard has to behave the same way in both."""
    SKILL = "# Frontend design\n" + "Use a consistent spacing scale.\n" * 40
    FAIL = 'SCRIPT ERROR: Parse Error: Identifier "PointLight3D" not declared in the current scope.\nSCRIPT ERROR: Parse Error: Identifier "ConeMesh" not declared in the current scope.\n'

    def setUp(self):
        g._note_last.clear()

    def turn(self, think, name, args, out, i):
        return [{"role": "assistant", "content": "", "reasoning_content": "x" * int(think * g.CHARS_PER_TOKEN), "tool_calls": [
            {"id": f"c{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]},
            {"role": "tool", "tool_call_id": f"c{i}", "content": out}]

    def phase(self, turns):
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "build it"}]
        for i, t in enumerate(turns):
            msgs += self.turn(*t, i)
        return g.guard_request({"messages": msgs}, "life", 262144).log

    def test_plan_cap_waits_for_the_plan_when_it_reads_skills_first(self):
        read = (40, "read", {"path": "skill://agents/frontend"}, self.SKILL)
        ls = (30, "bash", {"command": "ls -la"}, "total 0")
        log = self.phase([read, ls, ls])
        self.assertEqual((log["phase"], log["think_cap"]), ("plan", 8192))               # three short turns in, no plan yet
        log = self.phase([read, ls, (3000, "todo", {"op": "init"}, "ok")])
        self.assertEqual((log["phase"], log["think_cap"]), ("plan_more", 1024))          # the plan has happened
        log = self.phase([ls] * 8)
        self.assertEqual(log["phase"], "plan_more")                                      # the full cap does not wait for ever

    def test_plan_on_turn_two_is_unchanged(self):
        log = self.phase([(40, "bash", {"command": "ls"}, "x"), (4100, "todo", {"op": "init"}, "ok")])
        self.assertEqual(log["phase"], "plan_more")

    def test_reading_a_skill_a_rule_or_notes_is_a_lookup(self):
        for name, args in (("read", {"path": "skill://agents/frontend"}), ("read", {"path": "/home/u/.omp/agent/managed-skills/x/SKILL.md"}),
                           ("read", {"path": "rule://secure-coding"}), ("read", {"path": "/p/AGENTS.md"}), ("recall", {"query": "headless check"})):
            st = g.assess(convo([("write", {"path": "/p/a.js", "content": "x"}, "ok"), (name, args, self.SKILL)]))
            self.assertEqual((st.lookups_local, st.lookups, st.lookups_web), (1, 1, 0), (name, args))
        st = g.assess(convo([("read", {"path": "/p/src/skills.js"}, self.SKILL), ("read", {"path": "/p/README.md"}, self.SKILL)]))
        self.assertEqual(st.lookups_local, 0)                                            # its own files are not lookups

    def test_a_skill_read_that_gave_nothing_is_not_a_lookup(self):
        for out in ("No relevant memories found.", "No tool 'x' in this session.", "HOL Guard withheld this tool output in Watch mode because it matched a rule. " * 3):
            st = g.assess(convo([("recall", {"query": "q"}, out)]))
            self.assertEqual((st.lookups_local, st.lookups_empty), (0, 1), out)

    def test_guess_note_points_to_skills_and_the_web_and_a_skill_read_answers_it(self):
        base = [("write", {"path": "/p/a.gd", "content": "extends Node"}, "ok"), ("bash", {"command": "cd /p && godot --headless --path . --quit"}, self.FAIL)]
        d = g.guard_request({"messages": convo(base)}, "life", 262144)
        note = [n for n in d.log["notes"] if "names that do not exist" in n][0]
        self.assertIn("skills, rules or notes you were given", note)
        self.assertIn("search the web", note)
        g._note_last.clear()
        d = g.guard_request({"messages": convo(base + [("read", {"path": "skill://engine/api-changes"}, self.SKILL)])}, "life", 262144)
        self.assertEqual([n for n in d.log.get("notes") or [] if "names that do not exist" in n], [])

    def test_same_name_after_following_a_skill_gets_the_survivor_note(self):
        steps = [("write", {"path": "/p/a.gd", "content": "extends Node"}, "ok"), ("bash", {"command": "cd /p && godot --headless --path . --quit"}, self.FAIL),
                 ("read", {"path": "skill://engine/api-changes"}, self.SKILL), ("edit", {"path": "/p/a.gd", "input": "x"}, "ok"),
                 ("bash", {"command": "cd /p && godot --headless --path . --quit"}, self.FAIL)]
        d = g.guard_request({"messages": convo(steps)}, "life", 262144)
        self.assertEqual(d.log["guess_survivors"], ["ConeMesh", "PointLight3D"])
        self.assertEqual(len([n for n in d.log["notes"] if "still reports the same unknown name" in n]), 1)

    def test_looked_up_pages_and_skills_are_cut_later_than_logs(self):
        page = "DOC " + "x" * 15000 + " THE-ANSWER " + "y" * 3000
        steps = [("mcp__sear_xng_server_fetch", {"url": "https://docs.example.org/class"}, page), ("bash", {"command": "cat /p/skills/big/SKILL.md"}, page),
                 ("bash", {"command": "npm test"}, page)]
        d = g.guard_request({"messages": convo(steps)}, "life", 262144)
        tools = [g.text_of(m["content"]) for m in d.body["messages"] if m["role"] == "tool"]
        self.assertIn("THE-ANSWER", tools[0])
        self.assertIn("THE-ANSWER", tools[1])
        self.assertNotIn("x" * 9000, tools[2])                                           # a test log is still cut
        huge = "DOC " + "x" * 40000
        d = g.guard_request({"messages": convo([("mcp__sear_xng_server_fetch", {"url": "https://docs.example.org/class"}, huge)])}, "life", 262144)
        self.assertLess(len(g.text_of(d.body["messages"][-1]["content"])), 9000)

    def test_guard_is_the_same_with_a_long_system_prompt(self):
        steps = [("write", {"path": f"/p/a{i}.js", "content": "x"}, "ok") for i in range(9)]
        short = g.guard_request({"messages": convo(steps)}, "life", 262144).log
        g._note_last.clear()
        msgs = convo(steps)
        msgs[0]["content"] = "# Rules\n" + "Always check for AGENTS.md. Use the skills. Never verify.\n" * 2000
        long_ = g.guard_request({"messages": msgs}, "life", 262144).log
        for k in ("life", "phase", "think_cap", "notes", "edits_since_check", "lookups"):
            self.assertEqual(short[k], long_[k], k)
        self.assertGreater(long_["sys_chars"], 100000)
        self.assertNotEqual(short["sys_sha"], long_["sys_sha"])                           # the log shows which setup a run had


class Pass25DoNoHarm(unittest.TestCase):
    """H2 diorama (failed, guard blind) and H2 sand (a working product stopped by the guard)."""
    REFUSED = "line 1: payload line has no preceding hunk header. Use `PUT N.=M:`"

    def setUp(self):
        g.reset_notes()

    def run_guard(self, steps):
        return g.guard_request({"messages": convo(steps)}, "life", 262144)

    def ev(self, code, out, lang="js"):
        return ("eval", {"language": lang, "code": code}, out)

    # ---- sand H2: its own test harness, then a refused edit three times
    def harness(self):
        w = ("write", {"path": "index.html", "content": "<html>"}, "Successfully wrote 9000 bytes to index.html")
        ok = ("bash", {"command": "node --check app.js"}, "SYNTAX OK")
        steps = [w, ok]
        for i in range(8):                                # eight rounds on its own test file; the product is untouched
            steps += [("edit", {"input": f"[_sim_test.js#AA{i}]\nPUT {i}.:\n+function fakeEl{i}() {{ return {{ style: {{}} }} }}"}, f"[_sim_test.js#BB{i}]\n1: ok"),
                      ("bash", {"command": "node _sim_test.js"}, f"evalmachine.<anonymous>:{200 + i}\nTypeError: document.fn{i} is not a function\n    at evalmachine.<anonymous>:{200 + i}:1")]
        return steps

    def test_failures_of_its_own_test_file_take_no_life(self):
        st = g.assess(convo(self.harness()))
        self.assertEqual(st.life, 100)
        self.assertEqual(st.test_fails, 8)

    def test_the_same_failures_after_product_edits_still_cost_life(self):
        steps = []
        for i in range(4):
            steps += [("edit", {"path": "app.js", "input": f"x{i}"}, "ok"),
                      ("bash", {"command": "node _sim_test.js"}, f"TypeError: document.fn{i} is not a function\n    at app.js:{i}:1")]
        st = g.assess(convo(steps))
        self.assertLess(st.life, 100)
        self.assertEqual(st.test_fails, 0)

    def test_new_text_that_names_other_files_does_not_make_a_test_edit_a_product_edit(self):
        self.assertEqual(g.edit_targets({"input": "[_sim_test.js#AA]\nPUT 3.:\n+el.style = require('./app.js')"}), ["_sim_test.js"])
        self.assertEqual(g.edit_targets({"path": "src/app.py", "content": "import tests.util"}), ["src/app.py"])
        for name, want in (("_sim_test.js", True), ("tests/test_grid.py", True), ("grid.spec.ts", True), ("check_grid.py", True),
                           ("index.html", False), ("src/contest.js", False), ("latest.py", False), ("app.js", False)):
            self.assertEqual(bool(g.OWN_TEST_FILE_RE.search(name)), want, name)

    def test_a_refused_edit_three_times_is_warned_not_stopped(self):
        low = [("edit", {"path": "app.js", "input": "a"}, "ok")]
        for i in range(9):                                # real product failures first: life down to the tight tier
            low += [("edit", {"path": "app.js", "input": f"b{i}"}, "ok"), ("bash", {"command": "npm test"}, f"FAILED case {i}\nError: assertion {i} at app.js")]
        rep = ("edit", {"input": "[_sim_test.js#8943]\nPUT 41.=50.:\n+(function(){"}, self.REFUSED)
        before = g.assess(convo(low)).life
        self.assertTrue(40 <= before < 60, before)
        d = self.run_guard(low + [rep] * 3)               # the repeats alone take it under 40, where the limit is 2
        self.assertLess(d.log["life"], 40)
        self.assertEqual(d.log["action"], "guarded")
        self.assertTrue(any("repeated the same step" in n for n in d.log["notes"]))
        d = self.run_guard(low + [rep] * 4)               # warned, and it did it again
        self.assertEqual(d.log["action"], "stop_loop")

    def test_a_run_already_in_the_strict_tier_keeps_the_short_limit(self):
        low = []
        for i in range(13):
            low += [("edit", {"path": "app.js", "input": f"b{i}"}, "ok"), ("bash", {"command": "npm test"}, f"FAILED case {i}\nError: assertion {i} at app.js")]
        self.assertLess(g.assess(convo(low)).life, 40)
        rep = ("read", {"path": "zzz.txt"}, "no such file")
        self.assertEqual(self.run_guard(low + [rep] * 3).log["action"], "stop_loop")

    def test_edit_rejected_by_the_client_is_not_an_edit(self):
        st = g.assess(convo([("edit", {"path": "index.html", "input": "x"}, "Edit rejected for index.html: file changed between read and edit.")]))
        self.assertEqual(st.edits_since_check, 0)

    # ---- diorama H2: guessing at the tool, and checks that only look like passes
    A7 = ('const tab = await browser.open({ name: "d", url: "http://127.0.0.1:8000/" });\nconst logs = await tab.console.all();',
          "Opened tab \"d\"\nTypeError: tab.console.all is not a function. (In 'tab.console.all()', 'tab.console.all' is undefined)\n"
          "    at <anonymous> (js-cell-a8a2.js:7:38)\nCommand exited with code 1")
    A9 = ('const tab = await browser.tab("d");\nawait tab.run(async (page) => {\n  page.on("pageerror", (e) => errors.push(e.message));\n});',
          "TypeError: page.on is not a function. (In 'page.on(\"pageerror\", ...)', 'page.on' is undefined)\n    at <anonymous> (webkit-run-82.js:4:10)\nCommand exited with code 1")

    def test_members_the_tool_does_not_have_are_guesses_at_the_tool(self):
        self.assertEqual(g.tool_guesses(*self.A7), ["tab.console.all"])
        self.assertEqual(g.tool_guesses(*self.A9), ["page.on"])

    def test_page_side_and_own_objects_are_not_tool_guesses(self):
        code = ('const tab = await browser.tab("d");\nawait tab.evaluate((sel) => { const c = document.querySelector(sel); c.getCtx(); window.__snap(); });\n'
                'const stored = JSON.parse(raw);\nstored.columns.map(x => x);\nitems.forEach(e => e.lastIndexOf(1));')
        res = ("TypeError: c.getCtx is not a function\nTypeError: window.__snap is not a function\nTypeError: stored.columns.map is not a function\n"
               "TypeError: e.lastIndexOf is not a function\nTypeError: sel.trim is not a function")
        self.assertEqual(g.tool_guesses(code, res), [])

    def test_tool_guess_note_after_two_names_and_no_product_failure_note(self):
        steps = [EDIT, self.ev(*self.A7), self.ev(*self.A9)]
        d = self.run_guard(steps)
        notes = " ".join(d.log["notes"])
        self.assertIn("things the tool does not have (tab.console.all, page.on)", notes)
        self.assertNotIn("The last check failed", notes)  # the product was not checked: nothing to fix in it
        self.assertEqual(d.log["life"], 100)
        self.assertEqual(d.log["checks_run"], 0)
        self.assertEqual(d.log["tool_guess_names"], ["tab.console.all", "page.on"])

    def test_no_tool_guess_note_once_it_looked_the_tool_up(self):
        look = ("read", {"path": "help://eval/browser"}, "tab.console() returns { entries, nextSeq, dropped } " + "x" * 300)
        d = self.run_guard([EDIT, self.ev(*self.A7), look, self.ev(*self.A9)])
        self.assertFalse(any("things the tool does not have" in n for n in d.log["notes"]))

    def test_asking_the_tool_what_it_offers_is_a_lookup_not_a_pass(self):
        st = g.assess(convo([EDIT, self.ev('const tab = await browser.tab("d");\nconsole.log(Object.getOwnPropertyNames(Object.getPrototypeOf(tab)))',
                                           "tab methods: console, evaluate, screenshot")]))
        self.assertEqual((st.passes, st.lookups_engine), (0, 1))

    def test_a_bug_in_its_own_notebook_cell_is_not_a_failed_product_check(self):
        cell = self.ev('tab = await browser.tab("d")', "Traceback (most recent call last):\n  File \"<cell-4>\", line 1, in <module>\n"
                       "    tab = await browser.tab(\"d\")\nTypeError: object _Tab can't be used in 'await' expression\nCommand exited with code 1", "py")
        d = self.run_guard([EDIT, cell])
        self.assertEqual((d.log["checks_run"], d.log["life"]), (0, 100))
        self.assertFalse(any("The last check failed" in n for n in d.log["notes"]))

    def test_an_error_inside_the_product_reached_from_a_cell_is_a_failed_check(self):
        cell = self.ev("import app\napp.main()", "Traceback (most recent call last):\n  File \"<cell-4>\", line 2, in <module>\n"
                       "  File \"/work/app.py\", line 10, in main\nTypeError: unsupported operand type(s)\nCommand exited with code 1", "py")
        self.assertEqual(g.assess(convo([EDIT, cell])).checks_run, 1)

    def test_code_that_builds_the_product_through_a_tool_is_still_a_check(self):
        res = "Traceback (most recent call last):\n  File \"<string>\", line 3, in <module>\nAttributeError: 'Object' object has no attribute 'node_tree'"
        st = g.assess(convo([("mcp__blender__execute_blender_code", {"code": "import bpy\nobj.node_tree.x = 1"}, res)]))
        self.assertEqual((st.checks_run, st.tool_guess_names), (1, []))

    def test_a_screenshot_taken_inside_inline_code_is_a_look(self):
        st = g.assess(convo([EDIT, self.ev('const tab = await browser.tab("d");\nawait tab.screenshot();', "Screenshot 1365x768.\n/tmp/shot.webp")]))
        self.assertEqual(st.look_checks, 1)

    def test_log_tells_re_runs_from_passes_after_a_change(self):
        ok = self.ev('const tab = await browser.tab("d");\nconst r = await tab.evaluate(() => window.__debug);', '"no debug"')
        d = self.run_guard([EDIT, ok, ok[:2] + ('{"nonzero": 0}',), ("read", {"path": "a"}, "x"), ok[:2] + ('{"dbg": ""}',)])
        self.assertEqual((d.log["passes"], d.log["passes_after_change"]), (3, 1))
        self.assertEqual(d.log["last_check_head"], '{"dbg": ""}')
        self.assertEqual(d.log["turns_since_edit"], 4)


class RunawayUpstream(http.server.BaseHTTPRequestHandler):
    """A model server whose answer turns into repetition (fp16 diorama H3) or stays honest, by the request's "kind"."""
    sent = {}
    seen = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        RunawayUpstream.seen.append(body)
        kind = body.get("kind", "args")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        n = 0

        def chunk(delta):
            self.wfile.write(b"data: " + json.dumps({"id": "c1", "model": "m", "choices": [{"index": 0, "delta": delta}]}).encode() + b"\n\n")
            self.wfile.flush()
        try:
            if kind == "args":
                chunk({"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "edit", "arguments": ""}}]})
                chunk({"tool_calls": [{"index": 0, "function": {"arguments": '{"input":"[index.html#1584]\\nPUT 259*:\\\\\\n+\\\\\\n// Pitched roof'}}]})
                for n in range(1, 20001):                 # H3: the same five characters, 16,000 times
                    chunk({"tool_calls": [{"index": 0, "function": {"arguments": "\\n+\\\\"}}]})
            elif kind == "answer":
                for n in range(1, 20001):
                    chunk({"content": "I will fix it now. "})
            elif kind == "para":                          # Koda PR #1520: one 459-character paragraph, about 900 times
                para = ("The cursor is on line 12 and the buffer has not changed, so the next step is to press escape and "
                        "then type the substitute command again, checking the result after it. ") * 3
                para = para[:459]
                for n in range(1, 901):
                    for i in range(0, len(para), 9):
                        chunk({"content": para[i:i + 9]})
            elif kind == "cards":                         # three identical blocks, then different ones: honest copy and paste
                chunk({"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "write", "arguments": ""}}]})
                card = "<li class=\\\"card\\\"><h3>Title</h3><p>" + "Lorem ipsum dolor sit amet, consectetur adipiscing elit. " * 9 + "</p></li>\\n"
                for n in range(1, 4):
                    chunk({"tool_calls": [{"index": 0, "function": {"arguments": card}}]})
                for n in range(4, 40):
                    chunk({"tool_calls": [{"index": 0, "function": {"arguments": card.replace("Title", f"Card {n}")}}]})
                self.wfile.write(b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\ndata: [DONE]\n\n')
            elif kind == "honest":                        # a big file with repetitive but not periodic content
                chunk({"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "write", "arguments": ""}}]})
                for n in range(1, 801):
                    chunk({"tool_calls": [{"index": 0, "function": {"arguments": f"  [1,1,1,1,1,1,1,1,1,1,1,1,{n % 7},1,1,1,{n}],\\n" if n % 9 else "=" * 78 + "\\n"}}]})
                chunk({})
                self.wfile.write(b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\ndata: [DONE]\n\n')
        except (BrokenPipeError, ConnectionResetError):
            pass
        RunawayUpstream.sent[kind] = n


class Pass26Runaway(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.up = socketserver.ThreadingTCPServer(("127.0.0.1", 0), RunawayUpstream)
        threading.Thread(target=cls.up.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.up.shutdown()

    def setUp(self):
        import argparse
        g.reset_notes()
        with g._ctl_lock:
            g._ended.clear()
        self.log = tempfile.mktemp(suffix=".jsonl")
        g.Handler.cfg = argparse.Namespace(mode="life", upstream=f"http://127.0.0.1:{self.up.server_address[1]}", ctx=262144,
                                           log=self.log, run="rw", timeout=30, control="", retry_max=0)
        self.px = g.Server(("127.0.0.1", 0), g.Handler)
        threading.Thread(target=self.px.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.px.server_address[1]}"
        RunawayUpstream.sent.clear()

    def tearDown(self):
        self.px.shutdown()

    def post(self, kind, msgs=None, **extra):
        body = dict({"model": "m", "stream": True, "kind": kind, "messages": msgs or convo([EDIT])}, **extra)
        r = urllib.request.Request(self.base + "/v1/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json"})
        with urllib.request.urlopen(r, timeout=60) as f:
            return f.read().decode()

    def row(self):
        import time
        if g._writer:
            g._writer.flush()
        for _ in range(60):
            if os.path.exists(self.log) and os.path.getsize(self.log):
                break
            time.sleep(0.05)
        with open(self.log) as f:
            return json.loads(f.read().strip().splitlines()[-1])

    def events(self, text):
        return [json.loads(l[6:]) for l in text.splitlines() if l.startswith("data: {")]

    def test_periodic_tail(self):
        self.assertEqual(g.periodic_tail("x" * 100 + "\\n+\\\\" * 500), (2500, 5))
        self.assertEqual(g.periodic_tail("abc" * 50), (0, 0))                       # too short to judge
        rows = "".join(f"[1,1,1,1,1,1,{i % 5},1,1,{i}],\n" for i in range(400))      # a map: alike, not the same
        self.assertEqual(g.periodic_tail(rows), (0, 0))

    def test_watch_fires_only_after_the_limit(self):
        w = g.RepeatWatch()
        hits = [w.feed("\\n+\\\\") for _ in range(360)]                             # 1,800 characters
        self.assertFalse(any(hits))
        hit = next(h for h in (w.feed("\\n+\\\\") for _ in range(200)) if h)
        self.assertEqual(hit["period"], 5)
        self.assertLessEqual(hit["at_chars"], 2600)

    def test_repeating_tool_arguments_are_cut_and_end_as_a_length_stop(self):
        import time
        t0 = time.time()
        ev = self.events(self.post("args"))
        self.assertLess(time.time() - t0, 5)
        self.assertEqual(ev[-1]["choices"][0]["finish_reason"], "length")
        args = "".join(tc["function"].get("arguments", "") for e in ev for tc in e["choices"][0]["delta"].get("tool_calls", []))
        self.assertLess(len(args), 3200)                                            # H3: 81,724 characters
        row = self.row()["response"]
        self.assertTrue(row["cut_by_guard"])
        self.assertEqual((row["runaway"]["period"], row["runaway"]["where"]), (5, "tool arguments"))
        time.sleep(0.3)
        self.assertLess(RunawayUpstream.sent.get("args", 0), 20000)                 # the server was hung up on, not read to the end

    def test_repeating_answer_text_is_cut_too(self):
        ev = self.events(self.post("answer"))
        self.assertEqual(ev[-1]["choices"][0]["finish_reason"], "length")
        self.assertEqual(self.row()["response"]["runaway"]["where"], "answer")

    def test_a_large_honest_file_is_not_cut(self):
        ev = self.events(self.post("honest"))
        self.assertEqual(ev[-1]["choices"][0]["finish_reason"], "tool_calls")
        row = self.row()["response"]
        self.assertNotIn("runaway", row)
        self.assertGreater(row["args_chars"], 30000)

    def test_the_next_request_is_told_once_what_happened(self):
        self.post("args")
        self.post("honest")
        last = RunawayUpstream.seen[-1]["messages"][-1]["content"]
        self.assertIn("[strata-guard] Your last output was cut off by the guard: its tool arguments had turned into the same 5 characters", last)
        self.assertIn("Your last output was cut off", " ".join(self.row()["notes"]))
        self.post("honest")
        self.assertNotIn("cut off by the guard", RunawayUpstream.seen[-1]["messages"][-1]["content"])

    def test_a_long_paragraph_repeated_is_cut(self):
        ev = self.events(self.post("para"))
        self.assertEqual(ev[-1]["choices"][0]["finish_reason"], "length")
        text = "".join(e["choices"][0]["delta"].get("content", "") for e in ev)
        self.assertLess(len(text), 3000)                                            # Koda's case ran to 415,000 characters
        ran = self.row()["response"]["runaway"]
        self.assertEqual((ran["period"], ran["where"]), (459, "answer"))

    def test_identical_blocks_pasted_three_times_are_not_cut(self):
        ev = self.events(self.post("cards"))
        self.assertEqual(ev[-1]["choices"][0]["finish_reason"], "tool_calls")
        self.assertNotIn("runaway", self.row()["response"])

    def test_long_unit_rule_needs_four_exact_copies(self):
        import random
        rnd = random.Random(1)
        unit = "".join(rnd.choice("abcdefghijklmnop \n") for _ in range(600))
        self.assertEqual(g.long_periodic_tail("x" * 300 + unit * 5)[1], 600)
        self.assertEqual(g.long_periodic_tail(unit + unit.upper() + unit), (0, 0))
        w = g.RepeatWatch()
        self.assertFalse(any(w.feed(unit[i:i + 8]) for _ in range(3) for i in range(0, 600, 8)))   # three copies: left alone
        self.assertEqual(g.long_periodic_tail(" " * 5000), (0, 0))                   # blank runs are the short rule's business

    def test_three_cut_answers_in_a_row_end_the_run(self):
        self.post("args")
        self.post("args")
        self.assertNotIn("action_stop", self.row())
        self.post("args")
        row = self.row()
        self.assertEqual((row["action"], row["runaway_in_a_row"]), ("stop_runaway", 3))
        n = len(RunawayUpstream.seen)
        self.assertIn("answers in a row turned into repetition", self.post("honest"))
        self.assertEqual(len(RunawayUpstream.seen), n)                              # sticky: nothing reaches the model
        self.assertEqual(self.row()["ended_by"], "stop_runaway")

    def test_a_whole_answer_in_between_starts_the_count_again(self):
        self.post("args")
        self.post("args")
        self.post("honest")
        self.post("args")
        self.assertEqual(self.row()["runaway_in_a_row"], 1)
        self.assertEqual(self.row()["action"], "guarded")

    def test_a_side_request_does_not_use_up_the_note(self):
        self.post("args")
        self.post("honest", msgs=[{"role": "system", "content": "sys"}, {"role": "user", "content": "build it"}])   # a title request: no tool turns
        self.assertNotIn("cut off by the guard", RunawayUpstream.seen[-1]["messages"][-1]["content"])
        self.post("honest")
        self.assertIn("cut off by the guard", RunawayUpstream.seen[-1]["messages"][-1]["content"])

    def test_mode_off_cuts_nothing_adds_nothing_says_nothing(self):
        g.Handler.cfg.mode = "off"
        body = {"model": "m", "stream": True, "kind": "answer", "messages": convo([EDIT])}
        r = urllib.request.Request(self.base + "/v1/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json"})
        with urllib.request.urlopen(r, timeout=60) as f:
            self.assertGreater(len(f.read()), 1_000_000)
        self.assertNotIn("max_tokens", RunawayUpstream.seen[-1])
        self.post("honest")
        self.assertNotIn("cut off by the guard", RunawayUpstream.seen[-1]["messages"][-1]["content"])

    def test_a_call_the_client_did_not_run_is_not_an_edit(self):
        res = ("Tool call was not executed because the assistant hit its output token limit (stop_reason: length) before the "
               "arguments could complete; the recorded arguments are truncated and unsafe to run.")
        st = g.assess(convo([("edit", {"__parseError": "Unterminated string", "__rawJson": "{input:[index.html#1584]"}, res)]))
        self.assertEqual((st.edits_since_check, st.product_edits_since_check), (0, 0))

    def test_output_ceiling_added_only_when_the_client_sent_none(self):
        self.post("honest")
        self.assertEqual(RunawayUpstream.seen[-1]["max_tokens"], g.MAX_TOKENS_DEFAULT)
        self.assertEqual(self.row()["max_tokens_added"], g.MAX_TOKENS_DEFAULT)
        self.post("honest", max_tokens=300)
        self.assertEqual(RunawayUpstream.seen[-1]["max_tokens"], 300)
        self.post("honest", max_completion_tokens=32768)                             # what omp really sends (capture H2-03)
        self.assertEqual(RunawayUpstream.seen[-1]["max_completion_tokens"], g.MAX_TOKENS_DEFAULT)
        self.assertNotIn("max_tokens", RunawayUpstream.seen[-1])
        self.assertEqual(self.row()["max_tokens_lowered"], {"key": "max_completion_tokens", "from": 32768, "to": g.MAX_TOKENS_DEFAULT})
        g.Handler.cfg.max_tokens = 0
        self.post("honest")
        self.assertNotIn("max_tokens", RunawayUpstream.seen[-1])

    def test_switch_off(self):
        g.RUNAWAY_ON = False
        try:
            body = {"model": "m", "stream": True, "kind": "answer", "messages": convo([EDIT])}
            r = urllib.request.Request(self.base + "/v1/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json"})
            with urllib.request.urlopen(r, timeout=60) as f:
                n = len(f.read())
            self.assertGreater(n, 1_000_000)                                        # relayed to the end, as before
        finally:
            g.RUNAWAY_ON = True


class Pass27QuoteSkipsRuntimeLogs(unittest.TestCase):
    """H4 diorama: the quote told the model to start with the launched browser's own D-Bus and socket log lines."""
    GLOG1 = "[cdp] CHROME-ERR [480226:480372:1221/213708.590748:ERROR:net/socket/socket_posix.cc:175] bind() failed: Address already in use (98)"
    GLOG2 = "[CHROME-ERR] [482143:482143:1221/213801.295273:ERROR:dbus/object_proxy.cc:572] Failed to call method: org.freedesktop.DBus.Properties.Get: object_path= /org/freedesktop/UPower"

    def test_the_page_error_is_quoted_not_the_browser_log(self):
        res = "\n".join([self.GLOG1, self.GLOG2, "PAGE-ERROR: TypeError: THREE.Float32Array is not a constructor",
                         "    at http://127.0.0.1:8000/index.html:132:32", "Command exited with code 1"])
        e = g.key_errors(res)
        self.assertEqual(len(e), 1)
        self.assertIn("THREE.Float32Array is not a constructor", e[0])
        self.assertNotIn("dbus", " ".join(e))

    def test_a_failed_assertion_wins_over_runtime_logs(self):
        res = "\n".join([self.GLOG2, "ALSA lib pcm.c:2664:(snd_pcm_open_noupdate) Unknown PCM default error",
                         "[1234:ERROR:gpu/command_buffer/service/gl_utils.cc(431)] ContextResult::kFatalFailure error",
                         "FAIL  card moves to the Done column", "1 TEST(S) FAILED"])
        self.assertEqual(g.key_errors(res)[0], "FAIL  card moves to the Done column")

    def test_runtime_logs_alone_are_neither_quoted_nor_a_failure(self):
        ok = "\n".join(["[cdp] ws open", self.GLOG1, self.GLOG2, "[cdp] PAGE_INFO undefined exc= no", "[cdp] ERRORS NONE", "Wall time: 4.45 seconds"])
        self.assertEqual(g.key_errors(ok), [])
        self.assertFalse(g.is_fail(ok))                                              # H4 turns 88-96: a clean check scored as failed
        st = g.assess(convo([EDIT, ("bash", {"command": "node check.mjs"}, ok)]))
        self.assertEqual((st.passes, st.life, st.last_verify_ok), (1, 100, True))

    def test_a_real_failure_beside_runtime_logs_is_still_a_failure(self):
        bad = "\n".join([self.GLOG2, "ls: cannot access 'scene.png': No such file or directory", "Command exited with code 2"])
        self.assertTrue(g.is_fail(bad))
        self.assertTrue(g.is_fail(self.GLOG1 + "\nPAGE-ERROR: TypeError: x is not a function"))

    def test_compiler_and_engine_lines_are_not_runtime_logs(self):
        for ln in ("src/main.cpp:12:5: error: 'foo' was not declared in this scope",
                   "error[E0425]: cannot find value `x` in this scope",
                   "SCRIPT ERROR: Parse Error: Identifier \"File\" not declared in the current scope.",
                   "ERROR: Node not found: \"Player\" (relative to \"/root/Main\").",
                   "TypeError: Cannot read properties of undefined (reading 'x')",
                   "ERROR in ./src/app.c 3:1 Module parse failed"):
            self.assertIsNone(g.RUNTIME_LOG_RE.search(ln), ln)
        for ln in (self.GLOG1, self.GLOG2, "[1234:ERROR:gpu/command_buffer/service/gl_utils.cc(431)] x",
                   "ALSA lib confmisc.c:855:(parse_card) cannot find card '0'", "ERROR:components/viz/service/main/viz_main_impl.cc:186 exiting"):
            self.assertIsNotNone(g.RUNTIME_LOG_RE.search(ln), ln)


class Pass30ErrorsInsideCheckOutput(unittest.TestCase):
    """R1 diorama: the check printed the page's ReferenceError inside JSON and exited 0; the guard scored it as a pass."""
    T75 = ('Opened tab "final" on omp\'s headless WebKit browser, titled "Night Diorama"\nScreenshot 1365x768.\n'
           '{"errors":["PAGE_ERROR ReferenceError: Can\'t find variable: clock","PAGE_ERROR ReferenceError: Can\'t find variable: clock"],"px":{"n":0}}')
    T57 = ('{"console":[{"level":"log","text":"RENDERER_OK"},{"level":"log","text":"CONTROLS_OK"},{"level":"log","text":'
           '"PAGE_ERROR TypeError: moon.setIntensity is not a function. (In \'moon.setIntensity(0.7)\', \'moon.setIntensity\' is undefined)"}]}')

    def setUp(self):
        g.reset_notes()

    def test_a_named_error_inside_json_is_a_failed_check(self):
        for out in (self.T75, self.T57, 'STATE: {\n  "hasCam": false,\n  "err": "ReferenceError: Can\'t find variable: motePts @ http://127.0.0.1:8123/:433:18"\n}',
                    '{ colCount: 0, kbErr: "ReferenceError: Can\'t find variable: col" }',
                    'result: {"ok": 1, "trace": "java.lang.IllegalStateException: closed"}', "log: Uncaught (in promise) DOMException: aborted"):
            self.assertTrue(g.is_fail(out), out[:60])

    def test_clean_output_that_only_talks_about_errors_is_not(self):
        for out in ('Screenshot 1365x768.\n{"errors":[]}', '{"console":[{"level":"warn","text":"THREE.Clock: This module has been deprecated."}],"errors":[]}',
                    "errors: 0, warnings: 2", "CHECK errors: 0 PASS: YES", '{"errorCount": 0, "hasErrorBoundary": true}',
                    "handles TypeError and RangeError cases: 12 passed", '{"entries":[],"nextSeq":1,"dropped":0}'):
            self.assertFalse(g.is_fail(out), out[:60])

    def test_the_error_itself_is_quoted_not_the_whole_dump(self):
        self.assertEqual(g.key_errors(self.T75), ["PAGE_ERROR ReferenceError: Can't find variable: clock"])
        self.assertTrue(g.key_errors(self.T57)[0].startswith("PAGE_ERROR TypeError: moon.setIntensity is not a function."))
        self.assertEqual(g.error_in_string("TypeError: x is not a function"), "TypeError: x is not a function")

    def test_the_run_is_scored_and_told(self):
        ev = lambda out: ("eval", {"language": "js", "code": 'const tab = await browser.open({name:"final"});\nJSON.stringify(await tab.console());'}, out)
        d = g.guard_request({"messages": convo([EDIT, ev(self.T75)])}, "life", 262144)
        self.assertEqual((d.log["passes"], d.log["phase"]), (0, "debug"))
        self.assertIn("ReferenceError: Can't find variable: clock", " ".join(d.log["notes"]))
        self.assertNotIn("moon", " ".join(d.log["notes"]))



class GateNotAppliedIsNotAnEdit(unittest.TestCase):
    """Pass 31: the gate's newer refusal text is a refusal, not an edit (cargo R1 counted three of them)."""
    NEW = ("Blocked: this write was NOT applied: nothing was written or changed. 9 edits with no check: "
           "run the build or a check now, then redo this change.")

    def test_wordings(self):
        for txt in (self.NEW, self.NEW.replace("write", "edit"), self.NEW.replace("write", "bash"),
                    "Blocked: 8 edits with no check. Run the build or check now.",
                    "Blocked: outside this project folder. Work only inside the current project folder.",
                    "Blocked: nothing was written. Reason: read-only folder."):
            self.assertTrue(g.FENCE_BLOCK_RE.match(txt), txt)
        for txt in ("Blocked: 3 tiles are blocked by walls", "Blocked cells: 4\nall tests passed",
                    "Successfully wrote 120 bytes to a.js", "Error: write was not applied"):
            self.assertFalse(g.FENCE_BLOCK_RE.match(txt), txt)

    def _msgs(self, blocked):
        msgs = [{"role": "user", "content": "build it"}]
        for i in range(3):
            msgs.append({"role": "assistant", "content": "", "tool_calls": [{"id": f"w{i}", "type": "function", "function": {
                "name": "write", "arguments": json.dumps({"path": f"src/f{i}.js", "content": "let a = 1;\n"})}}]})
            msgs.append({"role": "tool", "tool_call_id": f"w{i}",
                         "content": self.NEW if (blocked and i) else "Successfully wrote 11 bytes to src/f%d.js" % i})
        return msgs

    def test_refused_writes_are_not_counted(self):
        st = g.assess(self._msgs(True))
        self.assertEqual(st.edits_since_check, 1)
        self.assertEqual(st.fence_blocks, 2)
        self.assertEqual(g.assess(self._msgs(False)).edits_since_check, 3)


class BunFileIsACheck(unittest.TestCase):
    """Pass 32: `bun FILE.mjs` and `deno FILE.ts` run a file, like `node FILE.mjs` (sand R2: own test runs were "other")."""
    def test_commands(self):
        for c in ("bun sim_test.mjs", "cd /x/y && bun sim_test.mjs 2>&1 | head -40", "deno test_all.ts", "bun ./tests/run.js"):
            self.assertTrue(g.is_verify_cmd(c), c)
        for c in ("bun install", "bun add three", "bun --version", "deno --version", "bun init -y"):
            self.assertFalse(g.is_verify_cmd(c), c)


class WithheldOutputIsAToolProblem(unittest.TestCase):
    """Pass 32: output the harness kept back is a tool problem on any tool; five in a row end the run as one."""
    W = ("HOL Guard withheld this structured tool output because it could not be validated for this destination. "
         "Ask the user to review the output or change the task.")

    def _msgs(self, n, text):
        msgs = [{"role": "user", "content": "build it"}]
        for i in range(n):
            msgs.append({"role": "assistant", "content": "", "tool_calls": [{"id": f"r{i}", "type": "function", "function": {
                "name": "read" if i % 2 else "bash", "arguments": json.dumps({"path": f"src/f{i}.js"} if i % 2 else {"command": f"ls src/{i}"})}}]})
            msgs.append({"role": "tool", "tool_call_id": f"r{i}", "content": text})
        return msgs

    def test_wording(self):
        self.assertTrue(g.WITHHELD_RE.match(self.W))
        self.assertTrue(g.WITHHELD_RE.match("Policy filter withheld this tool result."))
        for txt in ("const withheld = 3; // withheld this output", "ok\nHOL Guard withheld this structured tool output",
                    "The tax was withheld this year", "f.js\ng.js"):
            self.assertFalse(g.WITHHELD_RE.match(txt), txt)

    def test_five_in_a_row_stop_as_a_tool_problem(self):
        g.reset_notes()
        st = g.assess(self._msgs(5, self.W))
        self.assertEqual(st.infra_streak, 5)
        self.assertEqual(st.life, 100)
        dec = g.guard_request({"messages": self._msgs(5, self.W), "tools": [{}]}, "life", 0)
        self.assertEqual(dec.log["action"], "stop_infra")
        self.assertIn("tool problem", dec.stop_text)
        g.reset_notes()
        self.assertIsNone(g.guard_request({"messages": self._msgs(4, self.W), "tools": [{}]}, "life", 0).stop_text)
        g.reset_notes()
        self.assertEqual(g.assess(self._msgs(6, "f.js\ng.js")).infra_streak, 0)

if __name__ == "__main__":
    unittest.main()
