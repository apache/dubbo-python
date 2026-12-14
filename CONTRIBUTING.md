# Contributing to Apache Dubbo for Python

Apache Dubbo for Python is part of [Apache Dubbo](https://dubbo.apache.org/), a
project of the Apache Software Foundation, and is developed in the open by its
community. Bug reports, fixes, tests, documentation and interoperability
findings are all welcome. The
[Dubbo contributor guide](https://dubbo.apache.org/en/contact/contributor/)
describes how the community works across its repositories; this guide adds
what is specific to Python.

Participation is governed by the
[Apache Code of Conduct](https://www.apache.org/foundation/policies/conduct).

## Reporting issues

Report bugs and request features in the
[Apache Dubbo issue tracker](https://github.com/apache/dubbo/issues/new/choose),
choosing the component **Python SDK (apache/dubbo-python)**. A bug report helps
most with:

- the versions of apache-dubbo and Python, the operating system, and whether
  the application runs on uvloop;
- the registry, configuration center, or Dubbo Java or Go peer involved, with
  its version;
- the smallest code that shows the problem, and what was expected instead;
- the traceback, and the log of the `dubbo` logger at `DEBUG` when the problem
  involves connections or registries, with credentials removed.

Report security vulnerabilities privately to
[security@dubbo.apache.org](mailto:security@dubbo.apache.org), never in a
public issue, as
[Reporting security issues](https://dubbo.apache.org/en/contact/contributor/reporting-security-issues_dev/)
describes.

## Asking questions and discussing

Ask questions in [Apache Dubbo discussions](https://github.com/apache/dubbo/discussions).
Proposals and decisions that concern the project, such as a change to the
public API or a release, are discussed on the
[dev@dubbo.apache.org](mailto:dev@dubbo.apache.org) mailing list
([how to subscribe](https://dubbo.apache.org/en/contact/contributor/mailing-list-subscription-guide_dev/)).

## Contributing a change

For a bug fix or a feature, opening an issue first lets the community agree on
the problem and the approach before the code; a small fix, such as a typo,
needs none. A change to the public API, to protocol or serialization
behavior, or to the dependencies is agreed in an issue or on the mailing list
before a pull request.

Contributions are made under the Apache License 2.0. For a larger
contribution, the community may ask its author to sign a
[contributor license agreement](https://dubbo.apache.org/en/contact/committer/cla-signing-guide_dev/).

### Development setup

You need Git, Python 3.11 to 3.14, [uv](https://docs.astral.sh/uv/), and
Docker for the registry tests:

```console
git clone https://github.com/apache/dubbo-python.git
cd dubbo-python
uv sync --locked --all-extras
uv run --locked pre-commit install
```

### Checks

Run the checks CI runs before you push:

```console
uv run --locked pre-commit run --all-files
uv run --locked pytest tests/unit tests/integration -m "not zookeeper and not nacos and not samples"
```

The registry tests and the samples need a real ZooKeeper and Nacos. Start the
versions CI uses and point the tests at them:

```console
docker compose -f tests/integration/compose.yaml up -d --wait
DUBBO_TEST_ZOOKEEPER=127.0.0.1:2181 DUBBO_TEST_NACOS=127.0.0.1:8848 \
    uv run --locked pytest tests/integration -m "zookeeper or nacos or samples"
docker compose -f tests/integration/compose.yaml down -v
```

CI also runs the tests on macOS and Windows, against the oldest and newest
supported ZooKeeper and Nacos, and with the lowest dependency versions that
`pyproject.toml` allows. `uv run scripts/generate_protos.py` regenerates the
modules of the protos in `src/dubbo/_proto`.

### Guidelines

- What crosses languages, such as wire formats, registry data, metadata and
  rule formats, stays compatible with Dubbo Java and Go; a pull request that
  changes it links the upstream source it follows. The API and everything
  else follow common Python practice.
- The framework runs on asyncio and uses AnyIO for structured concurrency.
  Anything with a lifetime, such as an application, server, connection or
  watch, is an `async with` block.
- An extension point keeps its contract in `base.py` and its implementations
  in modules beside it, loaded through entry points.
- Ruff and ty check the code. Public APIs have Google-style docstrings that
  state their contract. Each module logs through
  `logging.getLogger(__name__)` and never configures logging.
- A change comes with tests: unit tests under `tests/unit` mirror `src/dubbo`,
  and integration tests use loopback sockets and real ZooKeeper and Nacos.
  Interoperability evidence captured from a Java or Go peer is kept as a
  golden file.
- Document the migration path for changes to the public API.

### Pull requests

A pull request makes one change against `main`, with its tests, and with its
docstrings, README.md or samples updated where the change shows there. Its
title says what it does in one line, and its description says why and links
its issue, such as `Fixes apache/dubbo#12345`.

A committer reviews it, and it is squash-merged once CI passes, so the title
becomes the commit message on `main`. As the Apache Software Foundation
requires:

- every new source file starts with the Apache License header, copied from an
  existing file;
- files carry no author names; the history records who contributed;
- code from another project is included only under a license that the
  [ASF third-party license policy](https://www.apache.org/legal/resolved.html)
  allows, and after discussion;
- a contribution made with generative AI tools follows the
  [ASF Generative Tooling Guidance](https://www.apache.org/legal/generative-tooling.html).

Contributors who keep contributing may be invited to become committers, as
[Become a committer](https://dubbo.apache.org/en/contact/contributor/become-a-committer_dev/)
describes.

## Releases

Releases follow the [Apache release policy](https://www.apache.org/legal/release-policy.html)
and the [Dubbo release guide](https://dubbo.apache.org/en/contact/committer/release-guide/common/).
A release manager tags `vX.Y.Z` on `main`, matching the version in
`pyproject.toml`. The tag builds the source release, the sdist and the wheel
with their checksums; the release manager signs them and calls a vote of the
PMC on the dev mailing list, and uploads the sdist and wheel to PyPI once the
vote passes.

Run `bash scripts/release.sh` to rehearse from a clean checkout with uv.
Move any existing `dist/candidate` aside first. Only the `apache-dubbo`
wheel and sdist go to PyPI. The wheel includes `protoc-gen-python-dubbo`.
The full Git source archive is for ASF distribution under `dubbo-python/`.
The script tests a fresh wheel install and performs a dry run of the PyPI
upload.

Protect the GitHub environment `pypi` with reviewers and an allowlist for
release tags. A PyPI project owner configures a [Trusted Publisher](https://docs.pypi.org/trusted-publishers/)
for `apache/dubbo-python`, workflow `release.yml`, environment `pypi`.
Set the environment variable `RELEASE_ENABLED=true` in GitHub after setup.
No PyPI token is needed.

Record the tag build's run ID and the SHA-512 of `SHA512SUMS` from its
summary in the vote. After approval, promote the signed source to ASF
distribution and manually run the [release workflow](.github/workflows/release.yml)
on the same tag. Supply `candidate_run`, `manifest_sha512` and `vote_url`
(the result thread on lists.apache.org). The reviewer must confirm the
vote outcome, tag, commit and digest. The job verifies the original
artifacts and publishes those bytes. If retention expires (at most
30 days), start a new candidate and review.
