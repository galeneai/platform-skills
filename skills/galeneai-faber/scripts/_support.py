"""Shared offline helpers for the galeneai-faber skill."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

SKILL_ROOT = Path(__file__).resolve().parent.parent
CONTRACTS = SKILL_ROOT / "references" / "contracts"
MANIFEST_SCHEMA = CONTRACTS / "application-manifest.schema.json"
PROJECT_SCHEMA = CONTRACTS / "galene-app-project.schema.json"
SEMVER = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
CORE_BASELINE = ">=2.0,<3.0"
LEGACY_CORE_SAMPLES = ("1.0.0", "1.2.0", "1.3.0", "1.4.0", "1.99.0")
TURN_PROTOCOL = "galene.session-turn/1"
SUPPORTED_TURN_PROTOCOLS = (TURN_PROTOCOL,)
SESSION_TURN_CORE_BASELINE = ">=2.0.7rc2,<3.0"
NATIVE_TURN_CORE_MINIMUM = "2.0.7rc2"
PRE_NATIVE_TURN_CORE_SAMPLES = ("2.0.0", "2.0.6")
IMAGE_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")
SOURCE_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


def load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in {path}: {exc}") from exc


def validator_for(schema_path: Path):
    try:
        from jsonschema import Draft202012Validator, FormatChecker
    except ImportError as exc:
        raise RuntimeError(
            "jsonschema is required; install scripts/requirements.txt"
        ) from exc

    schema = load_json(schema_path)
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker())


def _error_order(error: Any) -> tuple[str, ...]:
    return tuple(f"{type(part).__name__}:{part}" for part in error.absolute_path)


def format_error(error: Any) -> str:
    location = ".".join(str(part) for part in error.absolute_path)
    prefix = f"{location}: " if location else ""
    return prefix + error.message


def validate_project_context(value: Any) -> list[str]:
    validator = validator_for(PROJECT_SCHEMA)
    return [
        format_error(error)
        for error in sorted(validator.iter_errors(value), key=_error_order)
    ]


def _strings(value: Any) -> set[str]:
    if not isinstance(value, list):
        return set()
    return {item for item in value if isinstance(item, str)}


def validate_manifest(
    value: Any, *, flow: str = "version", require_digests: bool = False
) -> list[str]:
    if flow not in {"version", "archive-import"}:
        raise ValueError("flow must be version or archive-import")

    validator = validator_for(MANIFEST_SCHEMA)
    errors = [
        format_error(error)
        for error in sorted(validator.iter_errors(value), key=_error_order)
    ]
    if not isinstance(value, dict):
        return errors

    components = value.get("components")
    if not isinstance(components, list):
        return errors

    names = [
        item["name"]
        for item in components
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    ]
    component_names = set(names)
    if len(names) != len(set(names)):
        errors.append("components: names must be unique")

    archive_targets: list[str] = []
    archive_registry_ids: list[Any] = []
    env_names: set[tuple[str, str]] = set()
    for component in components:
        if not isinstance(component, dict):
            continue
        name = component.get("name")
        if isinstance(component.get("archive_import"), dict):
            archive_targets.append(name)
            archive_registry_ids.append(component["archive_import"].get("registry_source_id"))

        env_schema = component.get("env_schema", [])
        if not isinstance(env_schema, list):
            env_schema = []
        for env_spec in env_schema:
            if not isinstance(env_spec, dict):
                continue
            env_name = env_spec.get("name")
            if not isinstance(name, str) or not isinstance(env_name, str):
                continue
            key = (name, env_name)
            if key in env_names:
                errors.append(f"components.{name}.env_schema: duplicate environment name {env_name}")
            env_names.add(key)

        connectivity = component.get("connectivity", {})
        if isinstance(connectivity, dict):
            missing = sorted(_strings(connectivity.get("depends_on", [])) - component_names)
            if missing:
                errors.append(f"components.{name}.connectivity.depends_on: unknown components {', '.join(missing)}")

        if require_digests:
            image = component.get("image")
            source = component.get("image_source")
            if isinstance(image, str) and not IMAGE_DIGEST.search(image):
                errors.append(f"components.{name}.image: released images must be pinned to sha256 digest")
            if isinstance(source, dict) and not SOURCE_DIGEST.fullmatch(str(source.get("reference", ""))):
                errors.append(f"components.{name}.image_source.reference: released images must be pinned to sha256 digest")

    if flow == "version" and archive_targets:
        errors.append("components: archive_import is accepted only by the archive-import flow")
    if flow == "archive-import" and not archive_targets:
        errors.append("components: integrated archive import requires at least one archive_import component")
    if flow == "archive-import" and archive_targets:
        valid_registry_ids = {
            source_id for source_id in archive_registry_ids if isinstance(source_id, str)
        }
        if len(valid_registry_ids) != 1 or len(archive_registry_ids) != len(archive_targets):
            errors.append("components: all archive_import components must use the same registry_source_id")

    routes = value.get("routes", [])
    if not isinstance(routes, list):
        routes = []
    for index, route in enumerate(routes):
        component = route.get("component") if isinstance(route, dict) else None
        if isinstance(component, str) and component not in component_names:
            errors.append(f"routes[{index}].component: unknown component")

    endpoints = value.get("internal_endpoints", [])
    if isinstance(endpoints, list):
        endpoint_names: set[str] = set()
        component_by_name = {
            item.get("name"): item for item in components
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        }
        for index, endpoint in enumerate(endpoints):
            if not isinstance(endpoint, dict):
                continue
            name = endpoint.get("name")
            if isinstance(name, str):
                if name in endpoint_names:
                    errors.append(f"internal_endpoints[{index}].name: names must be unique")
                endpoint_names.add(name)
            target = component_by_name.get(endpoint.get("component")) if isinstance(endpoint.get("component"), str) else None
            if target is None:
                errors.append(f"internal_endpoints[{index}].component: unknown component")
            elif target.get("kind") != "backend" or not target.get("port"):
                errors.append(f"internal_endpoints[{index}].component: a backend with a port is required")

    capabilities = value.get("capabilities", [])
    if not isinstance(capabilities, list):
        capabilities = []
    for index, capability in enumerate(capabilities):
        if not isinstance(capability, dict):
            continue
        missing = sorted(_strings(capability.get("target_components", [])) - component_names)
        if missing:
            errors.append(f"capabilities[{index}].target_components: unknown components {', '.join(missing)}")

    database_resources = value.get("database_resources", [])
    if not isinstance(database_resources, list):
        database_resources = []
    for index, resource in enumerate(database_resources):
        if not isinstance(resource, dict):
            continue
        missing = sorted(_strings(resource.get("target_components", [])) - component_names)
        if missing:
            errors.append(f"database_resources[{index}].target_components: unknown components {', '.join(missing)}")

    model_requirements = value.get("model_requirements")
    if not isinstance(model_requirements, list):
        model_requirements = []
    for index, requirement in enumerate(model_requirements):
        if not isinstance(requirement, dict):
            continue
        for target in requirement.get("env", []):
            component = target.get("component") if isinstance(target, dict) else None
            if isinstance(component, str) and component not in component_names:
                errors.append(f"model_requirements[{index}].env: unknown component {component}")

    return errors


def canonical_json(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def baseline_drift(target_version: str) -> str | None:
    """Warning when the target Core is outside the releases this skill version is written for.

    The lock's ``core_release`` is the first Core release that contains the pinned commit. The
    skill covers that release and every later one in the same major: it cannot know offline
    that a newer Faber superseded it, so a newer target in the same major is not reported.
    Unparseable and unstamped (0.x) targets are left to the qualification checks.
    """
    from packaging.version import InvalidVersion, Version

    lock = load_json(CONTRACTS / "snapshot-lock.json")
    try:
        target = Version(Version(target_version).base_version)
    except InvalidVersion:
        return None
    pinned = Version(lock["core_release"])
    if target.major == 0 or (target >= pinned and target.major == pinned.major):
        return None
    covered = f'Faber {lock["skill_version"]} is written for Core {pinned} and later {pinned.major}.x'
    if target < pinned:
        return (
            f"target Core {target_version} is older: {covered}. This guidance may describe features the "
            "target lacks; references/core-compatibility.md lists the skill version written for it"
        )
    return (
        f"target Core {target_version} is a later major: {covered}. Install a Faber version written for it; "
        "references/core-compatibility.md in the current galeneai/platform-skills lists them"
    )


def core_compatibility(value: Any, target_version: str | None = None) -> tuple[list[str], list[str]]:
    """``(errors, warnings)`` of ``app.requires_core`` against the Core 2.x baseline.

    New apps declare CORE_BASELINE. A range that excludes Core 2.x or still admits 1.x is a
    warning that asks for an upgrade proposal; it becomes an error only against a target Core
    whose version the range excludes. See references/contracts.md.
    """
    try:
        from packaging.specifiers import InvalidSpecifier, SpecifierSet
        from packaging.version import InvalidVersion, Version
    except ImportError as exc:
        raise RuntimeError("packaging is required; install scripts/requirements.txt") from exc

    app = value.get("app") if isinstance(value, dict) else None
    if not isinstance(app, dict):
        return [], []
    constraint = app.get("requires_core")
    if not isinstance(constraint, str) or not constraint.strip():
        return [], [f'app.requires_core is missing; new apps declare "{CORE_BASELINE}"']
    try:
        required = SpecifierSet(constraint)
    except InvalidSpecifier:
        return ["app.requires_core must be a valid PEP 440 version constraint"], []

    upgrade = (
        f'propose to the user an app update to requires_core "{CORE_BASELINE}" '
        "(new app version, checks repeated on Core 2.x)"
    )
    errors: list[str] = []
    warnings: list[str] = []
    if not required.contains(Version("2.0.0"), prereleases=True):
        warnings.append(f'app.requires_core "{constraint}" excludes Core 2.x: {upgrade}')
    elif any(required.contains(Version(sample), prereleases=True) for sample in LEGACY_CORE_SAMPLES):
        warnings.append(
            f'app.requires_core "{constraint}" still admits Core 1.x; new apps start at "{CORE_BASELINE}". '
            "Keep 1.x only for a verified legacy release"
        )
    session_execution = value.get("session_execution")
    declares_turns = isinstance(session_execution, dict)
    turn_protocol = session_execution.get("turn_protocol") if declares_turns else None
    protocol_missing = declares_turns and turn_protocol not in SUPPORTED_TURN_PROTOCOLS
    if protocol_missing:
        warnings.append(
            "session_execution.turn_protocol does not name a supported protocol; Core 2.0.7 and later "
            f'refuse the app as incompatible. Declare "{TURN_PROTOCOL}" and run session turns on the '
            "native routes, never on /v1/responses"
        )
    if declares_turns and any(
        required.contains(Version(sample), prereleases=True) for sample in PRE_NATIVE_TURN_CORE_SAMPLES
    ):
        warnings.append(
            f'app.requires_core "{constraint}" admits Core builds before 2.0.7, which do not serve the native '
            f'session-turn routes; an app with session_execution declares "{SESSION_TURN_CORE_BASELINE}"'
        )
    if target_version is not None:
        try:
            target = Version(target_version)
        except InvalidVersion:
            errors.append("the target Core does not report a version that a requires_core range can match")
        else:
            if protocol_missing and target >= Version(NATIVE_TURN_CORE_MINIMUM):
                errors.append(
                    f"the target runs Core {target_version}, which refuses a session_execution app without "
                    f'turn_protocol "{TURN_PROTOCOL}"'
                )
            if not required.contains(target, prereleases=True):
                hint = upgrade if target.major == 2 else "choose a target Core this app supports"
                errors.append(
                    f'the target runs Core {target_version}, which app.requires_core "{constraint}" excludes: {hint}'
                )
    return errors, warnings


def manifest_warnings(value: Any) -> list[str]:
    """Non-blocking findings for patterns that pass the schema but fail on real clusters.

    See references/runtime-readiness.md. These never make validation fail.
    """
    warnings: list[str] = core_compatibility(value)[1] if isinstance(value, dict) else []
    if not isinstance(value, dict) or not isinstance(value.get("components"), list):
        return warnings
    components = [item for item in value["components"] if isinstance(item, dict)]
    names = {item.get("name") for item in components if isinstance(item.get("name"), str)}
    for component in components:
        name = component.get("name")
        if not isinstance(name, str):
            continue
        volume = component.get("persistent_volume")
        if isinstance(volume, dict) and not volume.get("storage_class"):
            warnings.append(
                f"components.{name}.persistent_volume: no storage_class; on a cluster without a default "
                "StorageClass the pod stays Pending. Prefer the app database or object storage, or document the prerequisite"
            )
        connectivity = component.get("connectivity")
        depends = []
        if isinstance(connectivity, dict) and isinstance(connectivity.get("depends_on"), list):
            depends = [item for item in connectivity["depends_on"] if isinstance(item, str) and item in names]
        env_schema = component.get("env_schema")
        for env_spec in env_schema if isinstance(env_schema, list) else []:
            if not isinstance(env_spec, dict) or not isinstance(env_spec.get("name"), str):
                continue
            env_name = env_spec["name"]
            required = env_spec.get("required") is True
            if required and not env_spec.get("sensitive") and env_spec.get("default") in (None, ""):
                hint = ""
                if depends and any(token in env_name.upper() for token in ("ORIGIN", "URL", "UPSTREAM", "BACKEND", "API")):
                    hint = (
                        "; the platform injects GALENE_COMPONENT_<NAME>_URL for "
                        + ", ".join(sorted(depends))
                        + ": use it as the default"
                    )
                warnings.append(
                    f"components.{name}.env_schema.{env_name}: required with no default, so the installer must type it"
                    f"{hint}. Derive it or give a default when the platform already knows the value"
                )
            default = env_spec.get("default")
            if isinstance(default, str) and any(token in default for token in ("test-tenant", ".elettra.ai", "api-beta")):
                warnings.append(
                    f"components.{name}.env_schema.{env_name}: the default looks like a lab value; ship neutral defaults"
                )
    return warnings
