# kemo-plugin-market

<p align="center">
  <a href="README.md">简体中文</a> · <strong>English</strong>
</p>

<p align="center">
  <strong>Capability publication and distribution infrastructure for the Kemo ecosystem.</strong>
</p>

<p align="center">
  Receive, validate and review capability packages, produce immutable public indexes,<br>
  and make knowledge, skills, tools, agents and workflows discoverable and installable.
</p>

<p align="center">
  <a href="version.json"><img src="https://img.shields.io/badge/version-1.2.1-00a98f" alt="version 1.2.1"></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.10%2B-3776ab" alt="python"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache%202.0-green.svg" alt="license"></a>
  <a href="deploy/README.md"><img src="https://img.shields.io/badge/guide-deployment-0ea5e9" alt="deployment guide"></a>
</p>

> Just want to run it? [Jump to quick start](#quick-start)

---

## Capabilities should be published, and carefully received

Kemo capabilities can come from many places: a maintained knowledge base, a skills workflow, a set of plugin tools, or a super workflow composed of several components.

The hard part is not uploading a file. It is keeping the whole process trustworthy:

- What is this package, and which components does it contain?
- Where will it install, and which permissions does it need?
- Has this version been reviewed, and can it be overwritten?
- Does the public index match the downloaded bytes?
- After unpublishing, can users still obtain the old package?

`kemo-plugin-market` handles this publication boundary for Kemo. It connects submission, static validation, human review, versioned publication and public distribution, while leaving installation to the user's own Kemo Agent.

It is not another agent and does not take over the Kemo runtime. It is a release gate before capabilities enter the ecosystem.

---

## Its place in the Kemo ecosystem

```text
Maintainers / third-party submitters
        │
        ▼
Submission and admin services ──► Private review state ──► Immutable packages
        │                                                        │
        └──────────────────────────────────────► Atomic index build
                                                             │
                                                             ▼
                                                Public read-only index and ZIPs
                                                             │
                                                             │ HTTPS
                                                             ▼
                                                    User's Kemo Agent
                                                             │
                                                Preview · Questions · Confirm
                                                             │
                                                             ▼
                                               User's own installation directory
```

Three processes maintain separate boundaries:

| Process | Responsibility | What it does not do |
|---|---|---|
| Admin | Login, upload preview, review, publish, unpublish, diagnostics | Never public; never executes package code |
| Submit | Accept third-party submissions and return redacted receipts | Never reads review state or other submissions |
| Public | Read-only `kemo-index.json` and referenced ZIP distribution | Never redirects, lists directories or exposes admin routes |

The Kemo framework only reads the index over HTTP. It neither imports publisher code nor starts publisher processes.

---

## What it does

| Capability | Description |
|---|---|
| Eight package kinds | Knowledge, subagents, tools, skills, senses, expansions, message routes and super workflows |
| Static contract validation | ZIP paths, component manifests, installation targets, questions, permissions, network domains and compatibility |
| Human review | Submission and publication are separate; approval does not publish automatically |
| Immutable versions | A released version cannot be overwritten; history and source packages remain available |
| Atomic publication | Build and validate first, then switch the public index; failure preserves the last usable index |
| Public-only distribution | Only packages referenced by the current index can be downloaded through public routes |
| End-to-end verification | Index readability, entry validation, ZIP download, digest and package manifest checks |
| Three-process deployment | Separate admin, submission and public services with systemd, Nginx and backup examples |

The publisher does not install dependencies, run component Python, execute installation hooks, or certify package behavior. SHA-256 proves byte consistency, not authorship or safety.

---

## Quick start

Python 3.10+ is required. Start in an isolated directory rather than a production content root.

### Install dependencies and initialize

```bash
python -m pip install -r requirements.txt
python -m kemo_plugin_market init --root ./market --base-url https://market.example.com
```

`base_url` is the HTTPS site root reachable by user Kemo instances. A placeholder domain is sufficient for local development; replace it before publication.

### Start the three services

Use three separate terminals:

```bash
# Public read-only service, 127.0.0.1:8099 by default
python -m kemo_plugin_market serve --root ./market/public

# Admin service, 127.0.0.1:8100 by default
python -m kemo_plugin_market admin --root ./market --credentials ./admin.yaml

# Submission service, 127.0.0.1:8101 by default
python -m kemo_plugin_market submit --root ./market
```

Admin credentials use YAML:

```yaml
token: replace-with-a-strong-random-admin-token
session_secret: replace-with-an-independent-secret-of-at-least-32-bytes
```

Set the file mode to `0600`. Never commit credentials, put them in URLs, or print them to logs. Production systemd units provide them through `LoadCredential`; see [deployment and backup](deploy/README.md).

### Generate and publish the example

```bash
python examples/build_sample.py field-notes-1.0.0.zip
```

Open `http://127.0.0.1:8100/admin/`, upload the ZIP, complete review, then explicitly publish it. The same ZIP can be submitted at `http://127.0.0.1:8101/submit/` to try the third-party flow.

### Verify distribution

Keep the public service running:

```bash
python -m kemo_plugin_market verify --local --url http://127.0.0.1:8099/kemo-index.json
```

`--local` is only for isolated validation. Public verification requires a real HTTPS URL without `--local`.

---

## Admin workspace

The admin workspace follows the actual publication process:

- **Overview**: pending queue, recent activity and index health;
- **Submissions**: package summary, components, permissions, network domains, question preview and submitter details;
- **Packages**: version history, publication state and unpublish actions;
- **Index and diagnostics**: builds, verification, logs and storage checks;
- **Settings**: publication URL, submission rate limits and basic configuration.

Review details use a dedicated page. Every write requires a session, CSRF token and current state revision. Published versions cannot be edited or overwritten in place.

---

## Contract and consumer

The default contract targets the Kemo Agent 2.1 capability market:

- Public index: `kemo-index.json` with `schema_version` and `packages[]`;
- Package manifest: `kemo-package.json` inside the ZIP;
- Component packages: `components/*.zip`;
- Tags: the index and package manifest must agree after deduplication. The Other tag can be combined with existing capability types;
- Read-only methods: a single-component knowledge or skill package tagged Other (`其他`) can use `method.document` to identify a UTF-8 `.md` or `.txt` file inside its component (up to 64 KiB). The public index carries metadata only. Tool declarations confer no permissions. Indexes containing methods require an Agent 2.2.0 build that recognizes the field;
- Separate normal and secret question schemas;
- Secrets restricted to the package-specific `private/` data directory.

The [contract snapshot](kemo_plugin_market/contract-snapshot.yaml) records SHA-256 hashes of consumer sources. Those Agent files were untracked when the snapshot was created, so `source_commit` is empty. The publisher HEAD is not a consumer source commit.

CI uses local samples and a golden index. With a matching Agent checkout, run the consumer integration separately:

```bash
KEMO_AGENT_SOURCE=/path/to/kemo-agent python -m pytest tests/test_agent_integration.py
```

---

## Legacy gateway mode

The original `plugin.yaml`, `plugins[]` and `index.json` remain supported through explicit `--mode legacy`. That mode serves the `kemo-adapter-api` advanced plugin market and must not share a content root or publication state with the Agent market.

See [legacy gateway compatibility](docs/legacy-gateway.md) for commands, index format and deployment boundaries.

---

## Layout

```text
kemo_plugin_market/
├── agent_contract/     Static Agent package, component and index contracts
├── capability.py       Review state, immutable packages and atomic publication
├── intake.py           Submissions, previews, receipts and rate-limit settings
├── publisher_http.py   Admin and submission services
├── public_verify.py    Public index, download and package verification
├── server.py           Public read-only service
deploy/
├── install.sh           Installation and in-place upgrades
├── kemo-market-*.service  Three-process systemd units
├── nginx-location.conf Reverse proxy example
└── pack.py             Release package builder
examples/
└── build_sample.py     Sample capability package builder
tests/                   Contract, review, publication, deployment and consumer tests
```

Tests do not require real services or real users.

```bash
python -m pip install -e ".[dev]"
python -m pytest -q
```

---

## Kemo ecosystem

`kemo-plugin-market` is not an island. It works with several independently maintained projects while keeping clear boundaries:

- [kemo-agent](https://github.com/kesepain-KE/kemo-agent)

  A local multi-user Agent runtime for personal intelligent infrastructure. It consumes the market index, presents capabilities, collects answers and installs locally.

- [kemo-adapter-api](https://github.com/kesepain-KE/kemo-adapter-api)

  The unified Kemo model gateway. Legacy plugin-market mode can still serve as its advanced plugin source.

- [kemo-graph](https://github.com/kesepain-KE/kemo-graph)

  Local graph and retrieval infrastructure for Kemo. Its knowledge capabilities can be distributed as capability packages.

- [kemo-agent-app](https://github.com/kesepain-KE/kemo-agent-app)

  The Android client for kemo-agent, using bridge channels for conversations, tasks, files and runtime state.

Each project can be used independently or as part of the same personal intelligent infrastructure.

---

## Current status and boundaries

Current version: **1.2.1**. In-place upgrades now stage and validate code, replace the complete tree, retain a code backup and roll back on failure. Production upgrades still require a maintenance window.

The publisher validates package structure; it is not a malicious-code sandbox. Third-party submission is not an official endorsement. Review permissions and sources before installation.

See [deployment and backup](deploy/README.md) for production deployment, recovery, submission exposure and credential management. Ubuntu servers with Docker can use the [Docker Compose deployment](deploy/docker.md).

---

## Maintainer

[@kesepain](https://github.com/kesepain-KE)

---

## Contributing

Issues, feedback, documentation improvements and feature proposals are welcome. Explain the purpose, scope and validation of each pull request.

---

## License

This project is licensed under the [Apache License 2.0](LICENSE).
