# OrnithGuard

[![release](https://img.shields.io/github/v/release/Vyeche/OrnithGuard)](https://github.com/Vyeche/OrnithGuard/releases)
[![License](https://img.shields.io/github/license/Vyeche/OrnithGuard)](LICENSE)
[![tests](https://github.com/Vyeche/OrnithGuard/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/Vyeche/OrnithGuard/actions/workflows/tests.yml)
[![CodeQL](https://github.com/Vyeche/OrnithGuard/actions/workflows/github-code-scanning/codeql/badge.svg)](https://github.com/Vyeche/OrnithGuard/actions/workflows/github-code-scanning/codeql)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/Vyeche/OrnithGuard/badge)](https://scorecard.dev/viewer/?uri=github.com/Vyeche/OrnithGuard)
[![PRs welcome](https://img.shields.io/badge/PRs-welcome-brightgreen)](CONTRIBUTING.md)
[![Sponsor](https://img.shields.io/github/sponsors/Vyeche?label=Sponsor&logo=GitHub)](https://github.com/sponsors/Vyeche)
[![security scan](https://github.com/Vyeche/OrnithGuard/actions/workflows/security-scan.yml/badge.svg?branch=main)](https://github.com/Vyeche/OrnithGuard/actions/workflows/security-scan.yml)
[![dependencies: Dependabot](https://img.shields.io/badge/dependencies-Dependabot-1f6feb)](.github/dependabot.yml)

**Get more out of Ornith as a local coding agent.** OrnithGuard is a small proxy that sits between your coding agent
and your model server. It watches for the ways Ornith gets stuck and nudges it back to work. It never gives it the
answer.

It's one Python file with nothing to install. It was built for [Ornith 1.5 35B-A3B](https://huggingface.co/ornith-ai/Ornith-1.5-35B-A3B)
and should work with any model behind an OpenAI-style server, but only Ornith with the omp agent has been tested so
far.

> Status: early (v0.x). It does catch the problems below, but our tests so far don't show that Ornith finishes
> more tasks with it. See [Results](#results).

![OrnithGuard steps in after three refused edits](docs/ornithguard.png)

**Watch it (36 seconds):** [Ornith gets stuck on a dungeon game, then finds another way](https://youtube.com/shorts/CytjEdFbH84)
· **Read more:** [the announcement on vyechi.com](https://vyechi.com/2026/12/22/ornithguard/)

## Is this for you?

Yes, if you run Ornith on your own PC as a coding agent and have seen it do any of these:

| What Ornith does | What OrnithGuard does |
|---|---|
| Sends the same broken edit again and again | Tells it to stop, reread the error and try another way |
| Writes for a long time without testing | Reminds it to run a check |
| Ignores a failed test, or plans everything again | Quotes its own test's error lines and says to fix only those |
| Guesses names that don't exist in a library | Tells it to look them up |
| Fills a reply with the same lines, over and over | Cuts the reply and asks for a short redo |
| Thinks for minutes before every small step | Limits thinking: long for the plan, short while building, longer after a failure |
| Goes in circles until you stop it | Ends the run cleanly |

## How it works

```
agent (omp, opencode, …)  ──►  OrnithGuard :8161  ──►  model server :8160
```

On every chat request it:

- **Tracks progress:** edits, checks (smoke / look / behave), failures, lookups and repeats, as a "life" score.
- **Shapes thinking by phase:** a long think for the first plan (8192 tokens), short ones while building, longer
  ones right after a failed check.
- **Adds a note when it helps:**
  - it quotes the failing check's own error lines;
  - it asks for a lookup when names don't exist;
  - it asks to apply what was found;
  - it asks for a real use test once the program loads.
- **Cuts runaway output:** a reply that has become pure repetition is cut within seconds, and the model is told to
  redo the step briefly.
- **Stops cleanly:** on a real loop, on life reaching zero, or on too many edits with no check. Once ended, a run
  stays ended.

**Thinking limits need a server that supports them.** They use a request field called `reasoning_budget_tokens`, which
Strata reads. Other servers haven't been tested: one that doesn't know the field may ignore it, or refuse the request.
The notes about loops, checks and lookups don't depend on it.

Ground rules: notes never contain the answer, and nothing in a note names a task, engine or tool.

## Quick start

```bash
# guard in front of a server on :8160, agent points at :8161
python3 strata_guard.py --mode life --upstream http://127.0.0.1:8160 --port 8161 --log logs/guard-myrun.jsonl

# or the helper, which also gives live controls
./run-guard.sh start life myrun          # logs go to ./logs (GUARD_LOGDIR to change)
./run-guard.sh note "TEXT"               # add a note to the model's next step
./run-guard.sh end "REASON"              # end the run at its next step
./run-guard.sh hold | resume | status | stop
```

Modes: `off` (pass-through, logging only), `guard`, `life` (the full rule set). `python3 strata_guard.py --help`
lists all options. The [wiki](https://github.com/Vyeche/OrnithGuard/wiki) has a step-by-step guide and every rule.

## Getting the most out of Ornith

OrnithGuard is one part of it. These also matter:

- **Set the sampling.** The [model card](https://huggingface.co/ornith-ai/Ornith-1.5-35B-A3B) recommends
  `temperature=0.6`, `top_p=0.95` and `top_k=20` for general use. Some servers use other defaults when the agent sends none.
  OrnithGuard can fill them in: `--sampling '{"temperature":0.6,"top_p":0.95,"top_k":20,"presence_penalty":0}'`. The last value matters on
  Strata, which otherwise adds a repetition penalty meant for a different model.
- **Match the context size.** Ornith handles up to 262,144 tokens. If your server runs with less, tell the guard with
  `--ctx`.
- **Explain your agent's edit format.** In our runs with the omp agent, 133 of Ornith's 321 edits (41%) were refused, mostly
  because the edit command was written slightly wrong, not because the code was bad. A few lines in your agent's rules file, with one correct example of each edit command, are
  worth adding. Keep them short: in a small test (10 editing tasks each), a longer version of our tip sheet did no better, with 30% of edits
  refused against 20%.
- **Ask for a test.** Say in your prompt how the result should be checked. The guard can only point Ornith at a failed
  check if there is one.
- **Look at the result yourself.** Ornith's own tests can pass while something on screen is still wrong.

## Tests

```bash
python3 -m unittest test_strata_guard      # 244 tests
python3 replay_omp.py SESSION.jsonl        # replay a recorded agent session through the rules
```

Three live-control tests have failed now and then on a busy machine. The cause isn't known yet.

## Results

**Our tests don't show that the guard makes Ornith pass more often.** In the fairest comparison so far, 4 of 6 builds
passed with the guard and 5 of 6 without. Six pairs are too few to show a small difference either way.

Each run builds one small app or game from a written prompt, with a 20-minute limit. Both sides use the same model
(Ornith 1.5 35B-A3B, Q5_K_M), the same agent (omp) and the same short tip sheet on the agent's own edit commands. The
model gets no skills, rules or memory from anyone's personal setup.

### Matched pairs, 23 December 2026

Every pair ran the same task on both sides, with Ornith's recommended settings and no extra penalty
(`presence_penalty` 0). The builds were graded without knowing which side they came from.

| Pair | With the guard | Without the guard |
|---|---|---|
| Dungeon crawler, 1 | Failed: the map stays black | Failed: torches and enemies never appear |
| Dungeon crawler, 2 | Passed | Passed |
| Dungeon crawler, 3 | Passed | Passed |
| Seating planner, 1 | Failed: the script stops at the start | Passed |
| Seating planner, 2 | Passed, borderline | Passed |
| Seating planner, 3 | Passed | Passed, borderline |
| **Total** | **4 of 6 passed** | **5 of 6 passed** |

- In no pair did only the guarded build pass.
- **Better with the guard:** Ornith first tested its own work earlier in 5 of 6 pairs, and its first round of thinking was
  shorter (about 8,200 tokens, against 14,700 to 24,600).
- **Worse with the guard:** the agent refused more of its edits, 31 against 21.
- If both borderline builds had failed, it would be 3 of 6 and 4 of 6.
- **Left out:** one more dungeon pair, where both builds passed. A test page Ornith wrote for the unguarded build used up
  the 12 GB memory limit, and our rule, written beforehand, says that voids the run. With that pair it's 5 of 7 and 6 of 7. Another
  guarded run was stopped because the PC's video memory was full, so its unguarded partner isn't counted either.
- **Who checked:** Claude, an AI, by the rule "it mostly works": up to two broken features still pass. That line was set
  after the builds were tested but before the sides were revealed. One label was seen early by accident, on a clear pass
  without the guard.

Guard version `473af7360464`, 16-bit K/V cache, 128K context, Strata 0.2.37, one PC with a 16 GB graphics card.

### Earlier runs, 22 December 2026

There are few runs per task here, and the two sides don't have the same number.

| Task | Sampling | With the guard | Without the guard |
|---|---|---|---|
| 3D scene (Three.js) ¹ | server default | 1 of 2 passed | 1 of 1 passed |
| Falling-sand game ¹ | server default | 2 of 2 passed | 0 of 1 passed |
| Kanban board ¹ | server default | 1 of 2 passed | 1 of 1 passed |
| Dungeon crawler ² | server default | 1 of 1 passed ³ | 1 of 1 passed ³ |
| Dungeon crawler, repeated ⁴ | server default | 0 of 1 passed: the game doesn't start | 1 of 1 passed |
| Dungeon crawler ⁴ | recommended, plus a penalty ⁵ | 1 of 1 passed, often too dark to win | 1 of 1 passed |
| Seating planner ² | server default | 1 of 1 passed, with visible flaws | 1 of 1 passed, with visible flaws |
| Seating planner ⁴ | recommended, plus a penalty ⁵ | 1 of 1 passed in 14 minutes, one visible flaw | 1 of 1 passed, one visible flaw |
| **Total** | | **8 of 11 passed** | **7 of 8 passed** |

"Server default" means no settings were sent, so the server always picked the most likely word. "Recommended" means the
settings from [Ornith's model card](https://huggingface.co/ornith-ai/Ornith-1.5-35B-A3B): temperature 0.6, top_p 0.95,
top_k 20.

¹ Guard version `352c37676bbd`. All other rows: `473af7360464`, on tasks the guard was not tuned on.
² Morning runs.
³ Both games first failed one check: the player can stand on the locked door. The prompt allowed that reading, so both
were changed to a pass after the results were seen.
⁴ Later the same day, after the prompt's locked-door rule was made clearer and some mistakes in the test harness were
fixed. Don't compare these rows directly with the morning ones.
⁵ The server, Strata, added a repetition penalty (`presence_penalty` 1.5) meant for a different model. We only noticed
afterwards.

### What to keep in mind

- **Most of these verdicts are provisional.** Of all the runs on this page, only the morning's two dungeon games and the later guarded one with the
  penalty have had a final check by a person.
- **"With the guard" is more than this proxy.** On both days, those runs also had a test-harness rule that blocks further edits after
  too many without a check. The results can't say which part did what.
- **Ornith varies a lot from run to run,** even with the same settings. One run per row is a hint, not proof.
- Five more runs from 22 December were thrown out. In four, two on each side, a security tool on the test PC hid the agent's tool output.
  In the fifth, with the guard, one of Ornith's own tests used up so much memory that we had to stop the run.
- Most runs used the full 20 minutes. "Passed" means the app was good enough when time ran out, not that it was
  finished.

The wiki shows [what the guard did in real runs](https://github.com/Vyeche/OrnithGuard/wiki/A-run-step-by-step),
including one that failed. More runs are planned.

## Related work

- [Koda #1520](https://github.com/lijunzh/koda/pull/1520): a reply-repetition check in the client.
- [OptiLLM](https://github.com/algorithmicsuperintelligence/optillm): inference-time thinking budgets.
- LoopGuard (arXiv 2604.10044) and "When Agents Do Not Stop" (arXiv 2607.01641).

## Contributors

Thanks to everyone who has helped make OrnithGuard, with code, ideas, docs, test runs or bug reports. Want to help? See
[CONTRIBUTING.md](CONTRIBUTING.md).

<!-- ALL-CONTRIBUTORS-LIST:START - Do not remove or modify this section -->
<!-- prettier-ignore-start -->
<!-- markdownlint-disable -->
<table>
  <tbody>
    <tr>
      <td align="center" valign="top" width="14.28%"><a href="https://github.com/Vyeche"><img src="https://avatars.githubusercontent.com/u/972377?v=4&s=64" width="64px;" alt="Vye"/><br /><sub><b>Vye</b></sub></a><br /><a href="#ideas-Vyeche" title="Ideas, Planning, & Feedback">🤔</a> <a href="#maintenance-Vyeche" title="Maintenance">🚧</a></td>
    </tr>
  </tbody>
</table>

<!-- markdownlint-restore -->
<!-- prettier-ignore-end -->

<!-- ALL-CONTRIBUTORS-LIST:END -->

## Follow along

[Blog](https://vyechi.com) · [YouTube](https://www.youtube.com/@vyechi) · [X](https://x.com/ArtistVye) ·
[Mastodon](https://mastodon.social/@vyechi) · [Instagram](https://www.instagram.com/vyevibes) ·
[TikTok](https://www.tiktok.com/@vyechie)

## License

MIT. See [LICENSE](LICENSE).
