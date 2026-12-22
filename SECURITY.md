# Security

OrnithGuard is a local proxy. It listens on `127.0.0.1` by default, has no login, and sees everything your agent sends
to the model.

- Don't put it on a public address.
- The run log and any saved captures can hold your prompts, code and tool output. Check them before you share them.
- It is not a security sandbox. It keeps a model on track; it doesn't stop an agent from running a harmful command.

To report a problem, use GitHub's private vulnerability reporting on this repo. Please don't open a public issue for
something that can be exploited.
