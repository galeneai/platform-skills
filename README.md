# Platform skills

This repository contains reusable agent skills for work on Galene applications and platform workflows. [Galene.AI Faber](skills/galeneai-faber/) guides an application from discovery and approved blueprint through a portable release and tenant installation.

## Install Galene.AI Faber

Faber is a standard [Agent Skills](https://agentskills.io) folder, and this repository is also a plugin for the harnesses that have a plugin system. Install it once per harness. If an earlier copy or link of `galeneai-faber` exists in the harness skill directory, remove it first so the skill is not loaded twice.

Each Faber version is written for a range of Core releases: see [skill and Core versions](skills/galeneai-faber/references/core-compatibility.md). The commands below install the latest version. To pin a version, use its tag `vX.Y.Z` where a command shows `@<tag>`.

| Harness | Install | Invoke |
|---|---|---|
| Claude Code | plugin | `/galeneai-faber:galeneai-faber` |
| Codex | plugin | `$galeneai-faber:galeneai-faber` |
| Pi | package | `/skill:galeneai-faber` |
| Hermes Agent | plugin or skill | `galeneai-faber:galeneai-faber` (plugin), `galeneai-faber` (skill) |
| Gemini CLI | skill | by description, or name the skill in the prompt |
| opencode and others | skill folder | by description, or name the skill in the prompt |

### Claude Code

```sh
claude plugin marketplace add galeneai/platform-skills
claude plugin install galeneai-faber@galeneai
```

To pin: `claude plugin marketplace add galeneai/platform-skills@<tag>`. Update with `claude plugin marketplace update galeneai` and `claude plugin update galeneai-faber@galeneai`.

### Codex

```sh
codex plugin marketplace add galeneai/platform-skills
codex plugin add galeneai-faber@galeneai
```

To pin: `codex plugin marketplace add galeneai/platform-skills@<tag>`. Update with `codex plugin marketplace upgrade`.

### Pi

```sh
pi install git:github.com/galeneai/platform-skills
```

To pin: `pi install git:github.com/galeneai/platform-skills@<tag>`. Update an unpinned install with `pi update --extensions`.

### Hermes Agent

```sh
hermes plugins install galeneai/platform-skills --enable
```

`--enable` activates the plugin at once; it contains only the skill, no hooks or servers. To pin, pass `--ref` with the full commit SHA of the tag. Update with `hermes plugins update galeneai-faber`. To install only the skill, without the plugin: `hermes skills install galeneai/platform-skills/skills/galeneai-faber`.

### Gemini CLI

```sh
gemini skills install https://github.com/galeneai/platform-skills.git --path skills/galeneai-faber
```

The command takes no tag. To pin, clone the repository at the tag and run `gemini skills install <clone>/skills/galeneai-faber`.

### opencode and any other Agent Skills harness

Clone the repository (check out a tag to pin) and link or copy the skill folder into a directory the harness reads. `~/.agents/skills` is read by opencode, Codex and Pi; Claude Code reads `~/.claude/skills`, which opencode also reads.

```sh
git clone https://github.com/galeneai/platform-skills.git
mkdir -p ~/.agents/skills
ln -s "$PWD/platform-skills/skills/galeneai-faber" ~/.agents/skills/galeneai-faber
```

### Offline or air-gapped install

Copy a clone of this repository, at the tag you need, to the machine. Then use the clone's path in place of `galeneai/platform-skills`:

```sh
claude plugin marketplace add /path/to/platform-skills
codex plugin marketplace add /path/to/platform-skills
pi install /path/to/platform-skills
hermes plugins install file:///path/to/platform-skills --enable
```

Hermes warns that a `file://` source is local and unreviewed; that is expected here.

The plugin install commands that follow are the same as above. Linking or copying the skill folder also works offline. The Python packages in `scripts/requirements.txt` must come from a local package index or wheel files. The skill's scripts call only the target platform you name and the upload URLs it returns.

A link also suits skill development: the harness loads local edits. The skill needs no plugin or platform runtime; its scripts need Python 3.10+ and `scripts/requirements.txt`.

## Version and update policy

The current skill version is **1.4.0**, written for Core **2.0.7** and later 2.x; both are in `skills/galeneai-faber/SKILL.md` metadata and the snapshot lock, and every version is listed in [skill and Core versions](skills/galeneai-faber/references/core-compatibility.md). The authoring baseline is Platform Core develop commit `8bd0c1b986a670046a8064dd3d3d0a4fe7a90909`, first released in Core 2.0.7. The skill includes [inference interface guidance](skills/galeneai-faber/references/inference-gateway.md): tenant-user REST, durable application operations and backend live audio/realtime channels. It covers all six model slots, tools/structured output/reasoning, multimodal embeddings, SystemOne decisions, speech/transcription, token-count scope and native runtime gates. The offline export honestly retains Core's `0.0.0+dev` identity; a source pin is not a released or deployed version. Preflight qualifies stable Core 1.3+ in major 1 or stable 2.x with the required contracts, checks declared model/inference features and rejects unknown/development/prerelease/future-major targets. Core still validates the full release constraint. WebSocket support and native readiness require separate verification.

Version 1.1.0 sets the Core compatibility baseline: new apps declare `app.requires_core: ">=2.0,<3.0"`, and when an existing app's range excludes Core 2.x (or still admits 1.x) the skill proposes the upgrade to a new app version on that baseline. `doctor.py` and `validate.py` warn about such ranges, and `validate.py --target-url` fails when the target Core is outside the range.

Version 1.2.0 follows Core 2.0.7: `/v1/responses` and `/v1/conversations` are the OpenAI contract only, and Galene session turns run on the native protocol `galene.session-turn/1` (`POST /sessions/{session_id}/turns`), whose pinned contract is packaged with the snapshot. An app with a `session_execution` block declares `turn_protocol: "galene.session-turn/1"` and `app.requires_core: ">=2.0.7rc2,<3.0"`; `doctor.py` and `validate.py` warn otherwise, and `validate.py --target-url` fails against a Core that refuses the app. Token counting moved to `POST /v1/responses/input_tokens`.

Version 1.3.0 adds tenant self-service delivery: with private publication enabled for the tenant, `scripts/publish.py` publishes into the tenant's private catalog with the tenant token only (validated external-registry versions, or a multi-image archive import into the integrated registry), and `scripts/install.py --auth-context tenant` runs the tenant capacity preflight, binds reserved domains or zone labels, updates existing deployments (`--update-deployment`, `--allow-stop-replace`) and waits for readiness (`--wait`). Private packages are activated after their first version, every required capability is approved explicitly (`--approved-capability`), every declared app permission needs a decision on existing tenant roles (`--permission-role`, `--list-roles`), and `--dedicated-filesystem` creates a filesystem private to the installation. Both tenant tokens (`gln_tenant_`, Bearer) and Control Plane API keys (`gln_cp_`, `ApiKey` scheme) are accepted. The tenant routes are checked on the target's public OpenAPI before use; the pinned Core snapshot is unchanged and does not yet include them.

Version 1.4.0 records the Core release of each skill version (`metadata.core-release`, `core_release` in the lock and the version table), makes `validate.py --target-url` warn when the target Core is older than that release or in a later major, and adds plugin manifests for Claude Code, Codex, Pi and Hermes. The pinned Core snapshot is unchanged.

Existing conditional guidance for generic app SSO returns, `authentication.login_path` and application-completed password recovery is retained; those contracts remain absent from this pinned baseline and require separate target verification. Temporary-password first sign-in uses the explicit challenge contract. Next.js/Python examples cover provider discovery, conditional recovery and required password changes; API discovery supports Console, Control Plane and application URLs. Logging follows the platform content rules. The schema, focused OpenAPI and source hashes come from the exact revision recorded in the lock. The skill version is independent of app and Core versions.

It also covers manifest 1.0 application service/resource requirements and internal MCP/callback endpoints, explicit service approvals and bindings, managed backend/worker credentials, durable direct operations, offline job consent, callbacks and recipient notifications. The focused snapshot includes installed MCP registration, agent tool binding, explicit revocable offline owner consent and provider introspection. A snapshot pins source contracts and does not establish runtime deployment or delivery.

Version 0.8.0 adds a runtime-readiness guide (injected libpq-style database URL, service-mesh proxy and probe behaviour, derived configuration, persistent volumes, zero-touch demo apps and Kubernetes verification) and non-blocking manifest warnings in `validate.py`.

- PATCH fixes wording or tooling behavior without changing the workflow.
- MINOR adds a compatible workflow or reference.
- MAJOR changes required behavior or an assumed public contract.

When public Core contracts change, inspect the exact committed Core revision, refresh only affected snapshots and source hashes, update the lock's Core commit and skill version, and review the compatibility example. Do not copy native Core implementation into this repository. For a skill, documentation or tooling update that does not refresh Core contracts, keep the Core snapshot unchanged and bump the skill version as appropriate.

Every release writes the skill version in `SKILL.md`, the snapshot lock, `plugin.json`, `.claude-plugin/marketplace.json`, `.codex-plugin/plugin.json`, `package.json` and this README, and adds a first row to the [version table](skills/galeneai-faber/references/core-compatibility.md). A contract refresh also sets `core_release` and `metadata.core-release` to the first Core release that contains the pinned commit (in Platform Core: `git tag --contains <commit> | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | sort -V | head -1`), and closes the Core range of the earlier rows at the release before it. `tests/test_versions.py` fails when these disagree. The Claude Code, Codex and Pi manifests name this skill's folder, so another skill under `skills/` needs its own plugin entry; the Hermes `plugin.json` always ships every skill under `skills/`. After the merge to `main`, tag the commit `vX.Y.Z` and push the tag.

## Checks

The app-builder tooling and unit tests are stack-free and require Python 3.10+. Install its small Python dependency set and run the focused suite from the repository root:

```sh
python3 -m pip install -r skills/galeneai-faber/scripts/requirements.txt
python3 -m unittest discover -s skills/galeneai-faber/tests -v
```

The auth example has separate checks using the app's FastAPI/httpx dependencies:

```sh
python3 -m unittest discover -s skills/galeneai-faber/assets/auth/python -v
```

The Next.js page can be type-checked in an app with React/TypeScript. See [auth integration examples](skills/galeneai-faber/references/auth-examples.md) for the required session/store adapters and target SSO/recovery limitations.

These checks do not validate deployment behavior; app projects must verify the relevant behavior on each supported Compose and Kubernetes adapter.
