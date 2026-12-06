# Guidance for coding agents

Read [CONTRIBUTING.md](CONTRIBUTING.md) first: its setup, checks and
guidelines apply to every change. This file adds what an agent needs beyond
them, including the detailed code conventions and test rules below.

## Product boundary

- This repository is a Python-native RPC framework for the Apache Dubbo
  ecosystem. It owns the end-to-end Python experience of defining, exposing,
  discovering and invoking Dubbo services.
- Interoperable formats, observable behavior, shared Dubbo roles and
  vocabulary, and public extension contracts belong to the cross-language
  Dubbo model; keep each at the fidelity its consumers need, and let Python
  own the SDK mechanics.
- Treat Dubbo Java and Go as related implementations, not independent
  specifications. Split an upstream construct into its shared commitment and
  its language-specific mechanism before reusing its structure, and compare
  references only at the same actor, capability and layer.
- Treat adoption and mainstream practice as evidence about tradeoffs, not as
  authority; check the underlying constraint and how it fits this project.

## Working rules

- Read the affected implementation, its callers, tests, exports and
  configuration before editing.
- Establish the requested outcome and its non-goals before adding files or
  abstractions.
- Stop and ask before any change to the public API, package boundaries,
  protocol or serialization behavior, dependencies, tooling or layout.
- Run the checks of CONTRIBUTING.md on what you touch, and report exactly
  which ran and their results. Never claim that a check passed without
  running it.
- Keep generated output, local environments, editor state, reports and
  personal instructions out of version control.

## Code conventions

### Scope

- Derive behavior from Dubbo contracts and the needs of Python users. What
  crosses languages, such as wire formats, registry data, metadata and rule
  formats, follows Dubbo Java and Go exactly; everything else follows
  mainstream Python practice.
- When a change follows Dubbo Java or Go, a specification or a library
  contract, link the source it follows in the pull request.
- Prefer the standard library and existing dependencies. Add a dependency
  only for a current need.
- While the project is in beta, an incorrect design is replaced directly,
  without compatibility aliases or shims.

### Layout

- Packages follow Dubbo domains: `rpc` for the call model, `application.py`
  for the application, then `registry`, `metadata`, `cluster`, `protocol`,
  `transport` and the other extension domains. The code that connects a
  domain to the application lives in that domain, such as provider
  registration in `registry`.
- An `__init__.py` only re-exports. An extension point keeps its contract in
  `base.py` and its implementations in sibling modules named after them,
  such as `kazoo.py`; a package's exceptions live in `exceptions.py`. An
  implementation of several extension points of one domain is a package
  named after it, with a module per extension point, such as
  `registry/zookeeper/interface.py`.
- Module names have no leading underscore; private names inside a module
  do. Only generated code, such as `_proto`, keeps one on its package.

### Naming

Name a function by what the caller gets and who closes it, as the standard
library does:

- a `get` method looks up something that exists, such as `extensions.get`;
- `get_` or a noun returns what its arguments determine: an equal value, such
  as `inspect.signature`, or the same instance for the same arguments, such
  as `logging.getLogger`, which its owner opens on first use and closes;
- `create_` builds a new resource that the caller closes, such as
  `anyio.create_task_group`;
- `connect` or `open_` is a context manager holding a connection or a stream
  until it exits, such as `anyio.open_file`;
- a verb names a context manager that keeps a state while its block runs and
  returns no handle, such as `contextlib.suppress`;
- a `from_` class method is an alternate constructor, and a `replace` method
  returns a changed copy of an immutable value.

The function that returns an instance of an extension point lives in that
point's `base.py`, such as `get_serialization`. A hook that only subclasses
implement has a leading underscore. Names and errors that users see use
plain Python vocabulary.

### Concurrency

- The framework runs on asyncio, with uvloop optional; trio is not a target.
- Use AnyIO for task groups, timeouts, cancel scopes, shielding, events,
  locks, sleeping and thread offload. Use asyncio directly only for the I/O
  layer AnyIO does not cover, such as protocols, transports and servers, and
  on per-call paths where a measurement shows the cost of AnyIO; say so where
  it is used.
- Wait for one condition with one kind of primitive. Keep runtime types such
  as futures, tasks and events out of extension contracts.

### Lifetimes

Nothing outlives its owner, as in AnyIO structured concurrency:

- Each thing with a lifetime, such as a connection, server, task, watch,
  session or worker thread, has one owner that closes it. It is entered with
  `async with`, or registered on the owner's exit stack as soon as it is
  acquired.
- A lifetime is entered and exited in one task, so a public lifetime is a
  context manager, never a `start` and `stop` pair. Background work runs
  only in a task group that such a lifetime owns. A pool may close a pooled
  resource from another task when the resource holds no task group or cancel
  scope of the tasks that use it, as httpcore and asyncpg pools do.
- Opening is all or nothing: a failure or a cancellation part way releases
  what was acquired.
- Closing has two phases. The graceful waits, such as draining calls or
  waiting for a peer, stay cancellable and are bounded by configuration or a
  module constant. Once cancelled, release at once by what waits on no peer,
  such as cancelling tasks and aborting transports, under a short, bounded
  shield. Never shield a graceful wait.
- Stop gracefully only when asked, by leaving `async with` normally; a
  cancellation means stop now.

### Data, configuration and constants

- Declarative data models use attrs, declared with `attrs.define` and
  explicit options, such as `@attrs.define(frozen=True, kw_only=True)`.
  Ordinary classes need no model decorator.
- Only the configuration layer reads environment variables. A variable
  shared with other languages, such as `DUBBO_IP_TO_REGISTRY`, sets a
  configuration field that names it in its metadata; components read the
  field or the URL it becomes.
- `dubbo.constants` holds only Dubbo vocabulary shared with other languages,
  such as URL parameter keys named `*_KEY`, and the values that
  configuration fields left as `None` stand for, named `DEFAULT_*`.
  Constants private to one module stay in it.

### Logging

Log as the Python logging HOWTO advises libraries:

- each module logs through `_logger = logging.getLogger(__name__)`, and the
  framework never adds handlers or configures logging;
- pass the arguments of `%` placeholders instead of formatting the message;
- write a sentence without a final period that says what happened and, when
  the reader cannot tell, what follows, such as
  `"Cannot read the rule %s; the one before stays"`;
- use `debug` for detail, `info` for lifecycle events, `warning` for a
  failure the framework recovers from, and `error` or `exception` for one
  that loses work;
- attach the traceback when it helps, and never log secrets; the `str` of a
  URL hides its password.

### Style

- Ruff formats and lints the code; ty checks types.
- Order the members of a class: class attributes, `__init__` and the `from_`
  constructors, properties, public methods, protocol methods such as
  `__aenter__` and `__repr__`, then private methods.
- Separate the logical steps of a function with a single blank line: after a
  guard clause, and between setup, processing and returning. Formatters keep
  these lines but never add them.
- Comments state what the code does, or why when the code cannot show it.
  They do not discuss alternatives, history or other implementations.
  Docstrings state the contract: what a function returns, raises and owns.

## Tests

A test states one claim about a contract and fails when that claim breaks.

### What to test

- Start from a contract the code owns: a public docstring, a cross-language
  format such as wire bytes, registry nodes, metadata JSON or rule YAML, a
  lifecycle promise, or an error the caller can act on.
- Name the plausible wrong implementation the test would catch; if no
  realistic bug fails it, do not write it.
- Test at the layer that owns the claim, once, and end to end only where the
  wiring itself can break.
- Take edge cases from the input domain and the states the contract defines:
  boundaries, lifecycle states, the interleavings the contract promises, the
  failures the layer owns, and values that other Dubbo languages produce. Do
  not invent inputs the public path cannot produce.
- Do not test library behavior, private helpers, annotation spelling, or log
  text that is not a contract.

### Tests never justify defensive code

Do not add guards, `isinstance` checks or fallback branches to `src` so that
a test passes with an impossible input. Validate once where data enters from
outside: network bytes, files, environment variables, registry and
configuration center content, and the arguments of public entry points.
Inside, trust the value.

### How to write a test

- Name the test as its claim: `test_failover_retries_another_provider_after_unavailable`.
- Separate arrange, act and assert with single blank lines, and assert the
  whole observable result with equality where possible.
- Use `pytest.raises` with the specific exception and a `match` on the part
  the caller relies on, and `pytest.mark.parametrize` with readable ids for
  one rule over many inputs.
- Prefer small fakes that implement an extension contract over patching
  internals. Use real loopback sockets for connection semantics, and real
  ZooKeeper or Nacos for registry semantics.
- Async tests use the AnyIO pytest plugin on asyncio. Synchronize on events,
  never on a delay that guesses whether another task is ready, and bound
  waits with `anyio.fail_after`.
- Async tests run on a virtual clock that starts at 0 and, while every task
  waits, jumps to the next timer. Assert exactly the time a deadline, timeout
  or grace period promises, such as
  `assert anyio.current_time() - started == pytest.approx(0.2)`, and step
  through time with `anyio.sleep`, never by looping until the clock passes a
  point. The clock holds still while a thread of AnyIO or of the event loop
  works, so a test never waits in a thread for the event loop: it reads raw
  sockets with `loop.sock_recv`. A test that waits for other threads, a
  process or the operating system is marked `real_clock` and runs in real
  time.
- Close every resource. Warnings are errors, and a test asserts that the
  tasks, watches and listeners its subject owns have exited.
- Interoperability evidence captured from a Java or Go peer becomes a golden
  file under the test package's `data` directory, with a note giving the
  peer, its version, and the commands that produced it.
- For a contract whose failure is costly, such as a lifecycle or a wire
  format, break the code once by hand and confirm that a test fails.

### Layout

- `tests/unit/<domain>/test_<module>.py` mirrors `src/dubbo`, with no
  network and no external processes.
- `tests/integration/` uses loopback sockets, subprocesses, and real
  ZooKeeper or Nacos behind markers.
- Shared fixtures live in the nearest `conftest.py`. Tests share one registry
  server per run, so each keeps what it creates under a unique ZooKeeper
  root or Nacos service and group.
