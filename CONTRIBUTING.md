# Contributing

Bug reports and small, focused pull requests are welcome.

Two rules decide whether a change fits:

1. **Never give the model the answer.** A note may quote the agent's own output and suggest a next step. It may not
   contain a fix, code or a hint about how a task is graded.
2. **Stay task-neutral.** No note may name a task, engine, library or test.

For a new or changed rule, please include:

- the session pattern that led to it (remove private paths and content);
- a unit test that fails without the change;
- what happens to runs that were going well: a rule that interrupts good runs isn't worth having.

Run the tests before you send it: `python3 -m unittest test_strata_guard`. There is nothing to install.
