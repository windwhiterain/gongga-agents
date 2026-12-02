---
name: lsp
description: Create or close a project's standalone language server daemon. The daemon is a system-level process shared by Gongga, other harnesses and an IDE stdio proxy. This skill has only two nonblocking lifecycle functions and registers no tool rows or commands.
compatibility: Needs Python 3 and the community gongga_lsp package in ~/.agents/gongga-agents or GONGGA_AGENTS_DIR.
---

# Language server lifecycle

A language server is not owned by the Gongga server or by a session. The community
`gongga_lsp` package starts one standalone daemon per canonical project root and
language. The daemon owns the real language server process, open documents, versions,
requests and diagnostics. Other harnesses and `gongga-lsp proxy` attach to the same
process.

## Functions

- `create(project, language, cwd=None)` -- start or attach to the project's daemon. It
  returns immediately with the daemon identity and a `starting` or `ready` state; it
  does not wait for `initialize`.
- `close(project, language, cwd=None)` -- ask the project's daemon to stop. It returns
  immediately with a `stopping` or `stopped` state; it does not wait for process exit.

Both functions are idempotent. `cwd` resolves a relative project path. A project is
found by its manifests, not by a file extension, and `.agents/lsp.toml` is read only in
the project root.

No LSP function is a Gongga tool row or a declared command. The functions are reached
only by a skill call, and they never wait for a language server response.

## Requests and readiness

Use the system CLI for readiness and LSP work:

```text
gongga-lsp wait-ready --project <root> --language rust
gongga-lsp request --project <root> --language rust <method> <params-json>
gongga-lsp rename --project <root> --language rust <path> <line> <new-name>
gongga-lsp wait-closed --project <root> --language rust
```

`wait-ready` and `request` are client processes. Run them through `exec` when the agent
needs channel waiting or cancellation. The server command that created the daemon has
already returned; the CLI process is what waits.

An IDE launches `gongga-lsp proxy --project <root> --language <language>` as its stdio
language server. The proxy attaches to the same daemon, so the IDE and Gongga share the
language server process and document state.

## Configuration

The community `language-servers.toml` declares each language's manifests and candidate
servers in order. A project's `.agents/lsp.toml` may name one candidate. A missing first
candidate falls through to the next; a project-named candidate is the only one tried.

The daemon has no idle timeout. It lives until `close`, a fatal server exit or system
shutdown. Deleting a Gongga session or channel does not stop it.
