# Skill and Core versions

Each Faber version pins the public contracts of one Platform Core commit. Its first Core release is the first one that contains that commit; the same value is in `metadata.core-release` of `SKILL.md` and in `core_release` of [the snapshot lock](contracts/snapshot-lock.json). The newest Faber covers that release and every later one in the same major. An earlier Faber stops at the release before the next contract refresh. Versions 1.0.0 and earlier were written for Core 1.x apps, although their contracts were pinned from development commits later released in Core 2.0.0.

A range says which guidance was written for a release; it does not certify the release. The pinned commit can precede its first release by some commits, and Core has changed a public contract in a patch release (2.0.7), so a later release in the range can still differ from the pinned contracts.

| Faber | Core releases | Core commit | `requires_core` for new apps | Get this version |
|---|---|---|---|---|
| 1.4.0 | 2.0.7 and later 2.x | `8bd0c1b986` | `>=2.0,<3.0`; with `session_execution`: `>=2.0.7rc2,<3.0` | tag `v1.4.0` |
| 1.3.0 | 2.0.7 and later 2.x | `8bd0c1b986` | `>=2.0,<3.0`; with `session_execution`: `>=2.0.7rc2,<3.0` | tag `v1.3.0` |
| 1.2.0 | 2.0.7 and later 2.x | `8bd0c1b986` | `>=2.0,<3.0`; with `session_execution`: `>=2.0.7rc2,<3.0` | commit `eec1b83` |
| 1.1.0 | 2.0.0 to 2.0.6 | `a44fd195ea` | `>=2.0,<3.0` | commit `795ade9` |
| 1.0.0 | 1.3 and later 1.x | `a44fd195ea` | `>=1.3,<2.0` | commit `1c1bd00` |
| 0.8.0 | 1.3 and later 1.x | `ea864468d8` | `>=1.3,<2.0` | commit `722f2b2` |

Use the newest Faber whose range contains the target's Core release.

`validate.py --target-url` prints a `WARN:` when the target's Core is older than the first release of the installed Faber, or belongs to a later major. It prints nothing for a later release in the same major. An installed copy cannot know that a newer Faber closed its range: this table in the current repository is the authority. On every target, check the operations the app uses on its OpenAPI, as [API discovery](api-discovery.md) requires.

Versions from 1.3.0 are tagged `vX.Y.Z` in `galeneai/platform-skills`; earlier ones are plain commits. Versions before 1.4.0 have no plugin manifests: check out the tag or commit and copy or link `skills/galeneai-faber`.
