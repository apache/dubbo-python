# Guidance for coding agents

Read [CONTRIBUTING.md](CONTRIBUTING.md) first: its setup, checks and
guidelines apply to every change. This file adds the project's conventions.

They are defaults, not a checklist. When one does not fit the case, two pull
against each other, or following one would make the code harder to read or
use, raise it and discuss it instead of applying it mechanically. A
maintainer's decision on a change takes precedence over this file.

## Product boundary

- This repository is a Python-native RPC framework for the Apache Dubbo
  ecosystem. It owns the end-to-end Python experience of defining, exposing,
  discovering and invoking Dubbo services.
- What crosses languages, such as wire formats, registry data, metadata,
  rule formats and shared vocabulary, follows Dubbo Java and Go exactly.
  Everything else follows mainstream Python practice, and Python owns the SDK
  mechanics.
- Dubbo Java and Go are related implementations, not specifications. Before
  reusing an upstream construct, separate its shared commitment from its
  language-specific mechanism, and compare references at the same actor,
  capability and layer.
- A feature earns its place by a working path that helps Python users. Do
  not add one only because another implementation has it; remove a forced or
  half-supported one rather than documenting around it. Adoption and
  mainstream practice are evidence about tradeoffs, not authority.

## Working rules

- Read the affected code, its callers, tests, exports and configuration
  before editing, and settle the outcome and its non-goals before adding
  files or abstractions.
- Ask before changing the public API, package boundaries, protocol or
  serialization behavior, dependencies, tooling or layout.
- While the project is in beta, replace an incorrect design directly,
  without compatibility aliases or shims.
- Prefer the standard library and existing dependencies.
- Run the checks of CONTRIBUTING.md on what you touch, and report exactly
  which ran and their results.
- When a change follows Dubbo Java or Go, a specification or a library
  contract, link the source in the pull request.
- Keep generated output, local environments, editor state, reports and
  personal instructions out of version control.

## Code

### Layout

- Packages follow Dubbo domains: `rpc`, `application.py`, `registry`,
  `metadata`, `cluster`, `protocol`, `transport` and the other extension
  domains. The code that connects a domain to the application lives in that
  domain.
- An `__init__.py` re-exports. A domain's extension points keep their
  contracts in its `base.py` and their implementations in sibling modules
  named after them; a hook that serves a single implementation can live
  beside it. Exceptions live in `exceptions.py`.
- Module names have no leading underscore; private names inside a module do.
  Generated packages such as `_proto` are the exception.

### Naming

Name a function by what the caller gets and who closes it, as the standard
library does: `get` looks up what exists; `get_` or a noun returns what its
arguments determine; `create_` builds what the caller closes; `connect` or
`open_` is a context manager holding a resource; `from_` is an alternate
constructor and `replace` returns a changed copy. Names and errors that users
see use plain Python vocabulary.

### Concurrency and lifetimes

- The framework runs on asyncio, with uvloop optional. Use AnyIO for task
  groups, timeouts, cancellation, events, locks and thread offload, and
  asyncio directly for the I/O layer AnyIO does not cover or where a
  measurement shows its cost.
- Each thing with a lifetime has one owner that closes it. A public lifetime
  is a context manager entered and exited in one task, and background work
  runs in a task group its owner holds.
- Opening is all or nothing. Leaving `async with` normally stops gracefully,
  with cancellable waits bounded by configuration; a cancellation means stop
  now, releasing what waits on no peer under a short, bounded shield.
- Keep runtime types such as futures, tasks and events out of extension
  contracts.

### Data and configuration

- Declarative data models use `attrs.define` with explicit options.
- Only the configuration layer reads environment variables.
- `dubbo.constants` holds Dubbo vocabulary shared with other languages and
  the `DEFAULT_*` values of configuration; other constants stay in their
  module.
- Validate data where it enters: network bytes, files, the environment,
  registry and configuration center content, and the arguments of public
  entry points. Inside, trust the value.
- Compute what calls reuse when exporting, referring or receiving a
  notification, not on every call, unless that makes the design awkward.

### Logging

Log as the Python logging HOWTO advises libraries: a module logger and no
handlers, `%` arguments, a sentence that says what happened and what
follows, `debug` for detail, `info` for lifecycle, `warning` for recovered
failures and `error` for lost work, a traceback when it helps, and never a
secret.

### Style

Ruff formats and lints, and ty checks types. Comments say what the code does,
or why when it cannot show it; mark the steps of a branching function.
Docstrings state the contract: what a function returns, raises and owns.

## Tests

A test states one claim about a contract the code owns, such as a public
docstring, a cross-language format, a lifecycle promise or an error the
caller can act on, and fails when that claim breaks.

- Name it as its claim, and know the plausible wrong implementation it
  catches. Test at the layer that owns the claim, and end to end only where
  the wiring can break.
- Take edge cases from the real input domain, including values other Dubbo
  languages produce. Never add defensive code to `src` so that a test passes.
- Prefer small fakes of extension contracts over patching internals; use
  loopback sockets for connection semantics and real ZooKeeper or Nacos for
  registry semantics.
- Async tests run on AnyIO's asyncio backend and synchronize on events. Unit
  tests run on a virtual clock that jumps to the next timer while every task
  waits: assert the exact times a contract promises, and mark a test that
  waits on threads or processes `real_clock`. Integration tests run in real
  time, since bytes between sockets travel outside the event loop. Mark one
  whose claim rests on timing between our own clients and servers, such as
  a deadline or one timer firing before another, `memory_network`: its
  sockets stay in memory on the virtual clock, so it asserts exact times.
  Elsewhere check a time with `on_time`, and make the wrong implementation
  take longer than a busy host runs late.
- Close every resource; warnings are errors.
- Evidence captured from a Java or Go peer becomes a golden file under the
  test package's `data` directory, with a note on how it was produced.
- `tests/unit/<domain>/` mirrors `src/dubbo` with no network or processes;
  `tests/integration/` uses loopback sockets, subprocesses and real registries
  behind markers, each test under its own ZooKeeper root or Nacos group.
