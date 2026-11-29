#!/usr/bin/env python3
"""Install a published app version using the selected tenant or publisher API."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

from _support import load_json, validate_project_context
from http_client import open_no_redirect

RequestJson = Callable[[str, str, str, str, dict[str, Any] | None], Any]


def _validated_base_url(value: str) -> str:
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    ):
        raise ValueError("base URL must use HTTPS (HTTP is allowed only on localhost)")
    if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("base URL must be an origin/path without user info, query, or fragment")
    return value.rstrip("/")


def request_json(
    base_url: str,
    path: str,
    token: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> Any:
    url = f"{_validated_base_url(base_url)}/{path.lstrip('/')}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if token:
        # Control Plane API keys are accepted only with the ApiKey scheme; tenant
        # API keys and every OIDC access token use Bearer.
        scheme = "ApiKey" if token.startswith("gln_cp_") else "Bearer"
        headers["Authorization"] = f"{scheme} {token}"
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)

    try:
        with open_no_redirect(request, timeout=30) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"application API returned HTTP {exc.code}") from None
    except urllib.error.URLError:
        raise RuntimeError("application API request failed; check the endpoint and network") from None

    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RuntimeError("application API returned a non-JSON response") from None


def _target_schema(document: dict[str, Any], schema: Any) -> dict[str, Any]:
    """Resolve only local component schema references from the advertised contract."""
    seen: set[str] = set()
    while isinstance(schema, dict):
        if "$ref" in schema:
            reference = schema["$ref"]
            if (
                not isinstance(reference, str)
                or not reference.startswith("#/components/schemas/")
                or reference in seen
            ):
                raise RuntimeError("target OpenAPI has an unsupported application-service schema reference")
            seen.add(reference)
            schema = document["components"]["schemas"].get(reference.rsplit("/", 1)[-1])
        elif "anyOf" in schema:
            alternatives = schema["anyOf"]
            if not isinstance(alternatives, list):
                raise RuntimeError("target OpenAPI has an invalid application-service schema")
            alternatives = [item for item in alternatives if item != {"type": "null"}]
            if len(alternatives) != 1:
                raise RuntimeError("target OpenAPI has an ambiguous application-service schema")
            schema = alternatives[0]
        else:
            break
    if not isinstance(schema, dict):
        raise RuntimeError("target OpenAPI is missing an application-service schema")
    return schema


def _target_properties(document: dict[str, Any], schema: Any) -> dict[str, Any]:
    properties = _target_schema(document, schema).get("properties")
    if not isinstance(properties, dict):
        raise RuntimeError("target OpenAPI is missing application-service schema fields")
    return properties


def _target_enum(document: dict[str, Any], schema: Any) -> set[str]:
    field = _target_schema(document, schema)
    values = field.get("enum")
    if field.get("type") != "string" or not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise RuntimeError("target OpenAPI has an unsupported string enumeration")
    return set(values)


def verify_service_target(
    base_url: str,
    manifest: dict[str, Any] | None,
    *,
    auth_context: str = "publisher",
    api_request: RequestJson | None = None,
) -> None:
    """Fail closed for new requirements; Core still validates the full requires_core range."""
    if not manifest or not (
        manifest.get("service_requirements") or manifest.get("resource_requirements")
        or manifest.get("internal_endpoints") or manifest.get("model_requirements")
    ):
        return
    requester = api_request or request_json
    document = requester(_validated_base_url(base_url), "/openapi.json", "", "GET", None)
    if not isinstance(document, dict):
        raise RuntimeError("target must advertise a verified Core application-service contract")
    info = document.get("info")
    version = info.get("version") if isinstance(info, dict) else None
    release = re.fullmatch(r"([0-9]+)\.([0-9]+)\.([0-9]+)", version) if isinstance(version, str) else None
    if not release or not (
        (int(release[1]) == 1 and int(release[2]) >= 3) or int(release[1]) == 2
    ):
        raise RuntimeError("application services require a verified Core 1.3+ or 2.x stable target")
    if not str(document.get("openapi", "")).startswith("3."):
        raise RuntimeError("target OpenAPI does not expose the application-service contract")
    components = document.get("components")
    schemas = components.get("schemas") if isinstance(components, dict) else None
    if not isinstance(schemas, dict):
        raise RuntimeError("target OpenAPI is missing application-service schemas")
    manifest_fields = _target_properties(document, schemas.get("ApplicationManifest"))
    for field, required in (
        ("service_requirements", {
            "role": "string", "service": "string", "operations": "array",
            "resource_roles": "array", "execution_modes": "array",
        }),
        ("resource_requirements", {"role": "string", "kind": "string", "access": "string"}),
    ):
        requirement = _target_schema(document, manifest_fields.get(field))
        if requirement.get("type") != "array":
            raise RuntimeError("target OpenAPI is missing manifest service/resource requirements")
        fields = _target_properties(document, requirement.get("items"))
        if any(_target_schema(document, fields.get(name)).get("type") != kind for name, kind in required.items()):
            raise RuntimeError("target OpenAPI has an unsupported manifest requirement contract")
    paths = document.get("paths")
    if not isinstance(paths, dict):
        raise RuntimeError("target OpenAPI is missing application-service routes")
    inference_operations = {
        operation for requirement in manifest.get("service_requirements", [])
        if requirement.get("service") == "inference"
        for operation in requirement.get("operations", [])
    }
    if inference_operations:
        requirement = _target_schema(document, manifest_fields["service_requirements"])
        fields = _target_properties(document, requirement["items"])
        operations = _target_schema(document, fields["operations"])
        advertised = _target_enum(document, operations.get("items"))
        if not inference_operations.issubset(advertised):
            raise RuntimeError("target OpenAPI does not support the declared inference operations")
    if manifest.get("model_requirements"):
        requirements = _target_schema(document, manifest_fields.get("model_requirements"))
        if requirements.get("type") != "array":
            raise RuntimeError("target OpenAPI is missing model requirements")
        fields = _target_properties(document, requirements.get("items"))
        for requirement in manifest["model_requirements"]:
            slot = requirement.get("slot")
            capabilities = {"llm": "chat", "embedding": "embedding", "stt": "transcription", "tts": "tts", "classification": "systemone", "realtime": "realtime"}
            if slot not in capabilities or slot not in _target_enum(document, fields.get("slot")):
                raise RuntimeError("target OpenAPI does not support the declared model slot")
            defaults = {
                "capabilities": [capabilities[slot]],
                "input_modalities": ["audio" if slot in {"stt", "realtime"} else "text"],
            }
            for name, default in defaults.items():
                field = _target_schema(document, fields.get(name))
                if field.get("type") != "array":
                    raise RuntimeError(f"target OpenAPI has unsupported model {name}")
                advertised = _target_enum(document, field.get("items"))
                if not set(requirement.get(name) or default).issubset(advertised):
                    raise RuntimeError(f"target OpenAPI does not support the declared model {name}")
            if requirement.get("min_context_window") is not None:
                from jsonschema import Draft202012Validator, SchemaError

                context_schema = _target_schema(document, fields.get("min_context_window"))
                if context_schema.get("type") != "integer":
                    raise RuntimeError("target OpenAPI does not support minimum model context windows")
                # Validate numeric bounds without resolving target-controlled nested references.
                bounds = {key: value for key, value in context_schema.items() if key in {
                    "type", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
                }}
                if any(isinstance(value, float) and not math.isfinite(value) for value in bounds.values()):
                    raise RuntimeError("target OpenAPI has invalid model context bounds")
                try:
                    Draft202012Validator.check_schema(bounds)
                except SchemaError:
                    raise RuntimeError("target OpenAPI has invalid model context bounds") from None
                if not Draft202012Validator(bounds).is_valid(requirement["min_context_window"]):
                    raise RuntimeError("declared model context minimum is outside the target contract")
    if "speak" in inference_operations:
        route = paths.get("/v1/services/inference/{service_role}/speak")
        operation = route.get("post") if isinstance(route, dict) else None
        body = operation.get("requestBody") if isinstance(operation, dict) else None
        content = body.get("content") if isinstance(body, dict) else None
        media = content.get("application/json") if isinstance(content, dict) else None
        schema = media.get("schema") if isinstance(media, dict) else None
        fields = _target_properties(document, schema)
        if any(_target_schema(document, fields.get(name)).get("type") != "string" for name in ("model_role", "input")):
            raise RuntimeError("target OpenAPI is missing the application speech channel contract")
    if manifest.get("internal_endpoints"):
        endpoints = _target_schema(document, manifest_fields.get("internal_endpoints"))
        if endpoints.get("type") != "array":
            raise RuntimeError("target OpenAPI is missing installed application endpoints")
        endpoint = _target_schema(document, endpoints.get("items"))
        fields = _target_properties(document, endpoint)
        if set(fields) != {"name", "kind", "component", "path"} or endpoint.get("additionalProperties") is not False:
            raise RuntimeError("target OpenAPI has an unsupported installed endpoint contract")
        if any(_target_schema(document, field).get("type") != "string" for field in fields.values()):
            raise RuntimeError("target OpenAPI has an unsupported installed endpoint contract")
        if set(_target_schema(document, fields["kind"]).get("enum", [])) != {"mcp", "callback"}:
            raise RuntimeError("target OpenAPI has an unsupported installed endpoint kind")
        if any(item.get("kind") == "mcp" for item in manifest["internal_endpoints"] if isinstance(item, dict)):
            introspection = paths.get("/v1/services/mcp/introspect")
            if not isinstance(introspection, dict) or not isinstance(introspection.get("post"), dict):
                raise RuntimeError("target OpenAPI is missing installed MCP authority introspection")
    for path, methods in (
        ("/v1/services/token", ("post",)),
        ("/v1/services/grants", ("get",)),
        ("/v1/services/operations", ("post", "get")),
        ("/v1/services/operations/{operation_id}", ("get",)),
        ("/v1/services/operations/{operation_id}/cancel", ("post",)),
        ("/v1/services/operations/{operation_id}/artifacts/{name}", ("get",)),
    ):
        if not isinstance(paths.get(path), dict) or not all(
            isinstance(paths[path].get(method), dict) for method in methods
        ):
            raise RuntimeError("target OpenAPI is missing application-service routes")
    install_path = (
        "/tenant/applications/deployments" if auth_context == "tenant"
        else "/controlplane/tenants/{tenant_id}/application-deployments"
    )
    route = paths.get(install_path)
    operation = route.get("post") if isinstance(route, dict) else None
    body = operation.get("requestBody") if isinstance(operation, dict) else None
    content = body.get("content") if isinstance(body, dict) else None
    media = content.get("application/json") if isinstance(content, dict) else None
    request_schema = media.get("schema") if isinstance(media, dict) else None
    fields = _target_properties(document, request_schema)
    approvals = _target_schema(document, fields.get("approved_services"))
    bindings = _target_schema(document, fields.get("service_bindings"))
    if approvals.get("type") != "array" or (
        _target_schema(document, approvals.get("items")).get("type") != "string"
    ):
        raise RuntimeError("target OpenAPI is missing explicit application-service approvals")
    if bindings.get("type") != "object":
        raise RuntimeError("target OpenAPI is missing explicit application-service resource bindings")
    binding_value = bindings.get("additionalProperties")
    alternatives = binding_value.get("anyOf") if isinstance(binding_value, dict) else None
    if isinstance(alternatives, list):
        # Core accepts one binding per role, or a list for roles declared multiple: true.
        objects = [item for item in alternatives if isinstance(item, dict) and item.get("type") != "array"]
        arrays = [item for item in alternatives if isinstance(item, dict) and item.get("type") == "array"]
        if len(objects) != 1 or len(arrays) > 1 or (arrays and arrays[0].get("items") != objects[0]):
            raise RuntimeError("target OpenAPI has an unsupported application-service binding contract")
        binding_value = objects[0]
    binding_schema = _target_schema(document, binding_value)
    binding_fields = _target_properties(document, binding_schema)
    if set(binding_fields) != {"resource_id", "access"} or binding_schema.get("additionalProperties") is not False:
        raise RuntimeError("target OpenAPI has an unsupported public application-service binding contract")
    resource_id = _target_schema(document, binding_fields.get("resource_id"))
    access = _target_schema(document, binding_fields.get("access"))
    if (
        resource_id.get("type") != "string" or resource_id.get("format") != "uuid"
        or access.get("type") != "string" or access.get("enum") not in (
            ["read", "read_write"], ["read_write", "read"]
        )
    ):
        raise RuntimeError("target OpenAPI has an unsupported application-service binding contract")


def _result(body: Any) -> Any:
    if isinstance(body, dict):
        if body.get("success") is False:
            raise RuntimeError("application API rejected the request")
        return body.get("result", body)
    return body


def _collection(body: Any, description: str) -> list[dict[str, Any]]:
    value = _result(body)
    if isinstance(value, dict):
        value = value.get("items")
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise RuntimeError(f"application API {description} response has an unsupported shape")
    return value


def _matches_available(
    items: list[dict[str, Any]], package_id: str, version_id: str, slug: str, app_version: str
) -> bool:
    for item in items:
        package = item.get("package")
        version = item.get("version")
        if not isinstance(package, dict) or not isinstance(version, dict):
            continue
        if (
            str(package.get("id")) == package_id
            and str(version.get("id")) == version_id
            and package.get("slug") == slug
            and version.get("version") == app_version
        ):
            return True
    return False


def _publisher_targets(
    api_request: RequestJson,
    base_url: str,
    token: str,
    tenant: str,
    package_id: str,
    version_id: str,
    slug: str,
    app_version: str,
) -> tuple[str, str, str]:
    tenant_rows = _collection(
        api_request(base_url, "/controlplane/tenants", token, "GET", None),
        "tenant catalog",
    )
    tenant_row = next((row for row in tenant_rows if row.get("slug") == tenant), None)
    if tenant_row is None:
        raise RuntimeError("selected tenant was not found in the publisher tenant catalog")
    tenant_id = str(tenant_row.get("id", ""))
    try:
        tenant_id = str(uuid.UUID(tenant_id))
        package_id = str(uuid.UUID(package_id))
        version_id = str(uuid.UUID(version_id))
    except ValueError:
        raise RuntimeError("tenant, package, and version IDs must be valid UUIDs") from None

    packages = _collection(
        api_request(base_url, "/controlplane/applications", token, "GET", None),
        "app package catalog",
    )
    package = next(
        (row for row in packages if str(row.get("id")) == package_id and row.get("slug") == slug),
        None,
    )
    if package is None:
        raise RuntimeError("selected package ID does not match the app manifest slug")

    versions = _collection(
        api_request(
            base_url,
            f"/controlplane/applications/{package_id}/versions",
            token,
            "GET",
            None,
        ),
        "app version catalog",
    )
    version = next(
        (row for row in versions if str(row.get("id")) == version_id and row.get("version") == app_version),
        None,
    )
    if version is None:
        raise RuntimeError("selected version ID does not match the requested app SemVer")

    return tenant_id, package_id, version_id


def _required_domain_routes(routes: list[dict[str, Any]] | None) -> list[tuple[str, str]]:
    required: list[tuple[str, str]] = []
    for route in routes or []:
        if not isinstance(route, dict) or route.get("host_required", True) is False:
            continue
        component = route.get("component")
        role = route.get("role", "frontend")
        if not isinstance(component, str) or not isinstance(role, str):
            raise ValueError("host-required manifest routes need component and role names")
        if role not in {"frontend", "api", "webhook"}:
            raise ValueError(f"unsupported route role for host binding: {role}")
        key = (component, role)
        if key not in required:
            required.append(key)
    return required


def _publisher_domain_bindings(
    api_request: RequestJson,
    base_url: str,
    token: str,
    tenant_id: str,
    routes: list[dict[str, Any]] | None,
    selections: dict[tuple[str, str], str],
) -> list[tuple[str, str, str, str]]:
    required = _required_domain_routes(routes)
    if not required:
        if selections:
            raise ValueError("domain bindings were supplied but the manifest has no host-required routes")
        return []

    options = _collection(
        api_request(
            base_url,
            f"/controlplane/tenants/{tenant_id}/application-domain-options",
            token,
            "GET",
            None,
        ),
        "tenant application-domain options",
    )
    normalized_options: dict[str, dict[str, Any]] = {}
    for option in options:
        option_id = option.get("id")
        host = option.get("host")
        if not isinstance(option_id, str) or not isinstance(host, str):
            raise RuntimeError("application-domain options response is missing id or host")
        try:
            normalized_options[str(uuid.UUID(option_id))] = option
        except ValueError:
            raise RuntimeError("application-domain options response contains an invalid ID") from None

    unknown_routes = sorted(set(selections) - set(required))
    if unknown_routes:
        labels = ", ".join(f"{component}:{role}" for component, role in unknown_routes)
        raise ValueError(f"domain selections do not match host-required manifest routes: {labels}")
    missing = [key for key in required if key not in selections]
    invalid_ids = []
    for key in required:
        if key not in selections:
            continue
        try:
            domain_id = str(uuid.UUID(selections[key]))
        except ValueError:
            raise ValueError(f"domain ID for {key[0]}:{key[1]} must be a UUID") from None
        if domain_id not in normalized_options:
            invalid_ids.append(f"{key[0]}:{key[1]}={domain_id}")
        else:
            selections[key] = domain_id
    if missing or invalid_ids:
        choices = ", ".join(
            f"{domain_id} ({option['host']})"
            for domain_id, option in sorted(normalized_options.items())
        ) or "no managed domains are available"
        problems = []
        if missing:
            problems.append(
                "select a domain for " + ", ".join(f"{component}:{role}" for component, role in missing)
            )
        if invalid_ids:
            problems.append("unavailable domain selections: " + ", ".join(invalid_ids))
        raise ValueError("; ".join(problems) + f". Tenant options: {choices}")

    return [
        (component, role, selections[(component, role)], normalized_options[selections[(component, role)]]["host"])
        for component, role in required
    ]


_SERVICE_ROLE = re.compile(r"^[a-z][a-z0-9_-]{0,62}$")


def _declared_roles(manifest: dict[str, Any], field: str) -> dict[str, dict[str, Any]]:
    entries = manifest.get(field, [])
    if not isinstance(entries, list):
        raise ValueError(f"manifest {field} must be a list")
    roles = {}
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("role"), str) or not _SERVICE_ROLE.fullmatch(entry["role"]):
            raise ValueError(f"manifest {field} contains an invalid role")
        if entry["role"] in roles:
            raise ValueError(f"manifest {field} contains duplicate roles")
        roles[entry["role"]] = entry
    return roles


DEDICATED_FILESYSTEM_PATH = "/tenant/application-service-resources/filesystems"
# Stands in for a dedicated filesystem in the selection checks; replaced by the
# created filesystem's id before the deployment request is sent.
_PENDING_FILESYSTEM = "00000000-0000-4000-8000-00000000f5f5"


def _dedicated_filesystem_bindings(manifest, roles, service_bindings) -> dict[str, dict[str, str]]:
    """Placeholder bindings for the filesystem roles that get a dedicated instance."""
    resources = _declared_roles(manifest or {}, "resource_requirements")
    bindings: dict[str, dict[str, str]] = {}
    for role in roles or []:
        spec = resources.get(role)
        if spec is None or spec.get("kind") != "filesystem":
            raise ValueError(f"--dedicated-filesystem {role} must name a filesystem resource role of the manifest")
        if role in (service_bindings or {}) or role in bindings:
            raise ValueError(f"resource role {role} is bound twice; drop it from --service-bindings or --dedicated-filesystem")
        bindings[role] = {"resource_id": _PENDING_FILESYSTEM, "access": spec.get("access", "read")}
    return bindings


def _create_dedicated_filesystems(
    api_request: RequestJson, base_url: str, token: str, payload: dict[str, Any], roles: list[str], *,
    label: str, tenant_id: str | None, slug: str,
) -> None:
    for role in roles:
        if tenant_id is None:
            path = DEDICATED_FILESYSTEM_PATH
            body = {"package_id": payload["package_id"], "version_id": payload["version_id"],
                    "resource_name": role, "instance_label": label}
        else:
            path = f"/controlplane/tenants/{tenant_id}/applications/{slug}/filesystems"
            body = {"resource_name": role, "instance_label": label}
        created = _result(api_request(base_url, path, token, "POST", body))
        try:
            filesystem_id = str(uuid.UUID(str(created.get("filesystem_id")))) if isinstance(created, dict) else ""
        except ValueError:
            filesystem_id = ""
        if not filesystem_id:
            raise RuntimeError(f"the dedicated filesystem of {role} was not created; nothing was installed")
        payload["service_bindings"][role]["resource_id"] = filesystem_id


PERMISSION_ACCESS = "access"
PERMISSION_EVERYONE = "everyone"
PERMISSION_NOBODY = "none"


def _parse_permission_roles(values: list[str] | None) -> dict[str, list[str]]:
    """Parse repeated ``PERMISSION=ROLE[,ROLE...]`` decisions."""
    decisions: dict[str, list[str]] = {}
    for value in values or []:
        key, separator, roles = value.partition("=")
        key = key.strip()
        tokens = [item.strip() for item in roles.split(",")]
        if not separator or not key or not roles.strip() or any(not item for item in tokens):
            raise ValueError("--permission-role must be PERMISSION=ROLE[,ROLE...], PERMISSION=none or access=everyone")
        if key in decisions:
            raise ValueError(f"decide the roles of {key} once")
        decisions[key] = tokens
    return decisions


def _declared_permissions(manifest: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [item for item in (manifest or {}).get("permissions") or [] if isinstance(item, dict) and item.get("name")]


def tenant_roles(
    api_request: RequestJson, base_url: str, token: str, *, auth_context: str, tenant_id: str | None = None,
) -> list[dict[str, Any]]:
    """The tenant's existing roles, which application permissions can be given to."""
    path = (
        "/tenant/roles" if auth_context == "tenant"
        else f"/controlplane/tenants/{tenant_id}/application-permission-roles"
    )
    roles = []
    for row in _collection(api_request(base_url, path, token, "GET", None), "tenant role"):
        try:
            role_id = str(uuid.UUID(str(row.get("id"))))
        except ValueError:
            raise RuntimeError("the tenant role list returned an invalid role ID") from None
        if not isinstance(row.get("name"), str):
            raise RuntimeError("the tenant role list returned a role without a name")
        roles.append({"id": role_id, "name": row["name"], "description": row.get("description") or "",
                      "is_default": row.get("is_default") is True})
    return roles


def describe_roles(roles: list[dict[str, Any]]) -> str:
    return ", ".join(role["name"] + (" (default role)" if role.get("is_default") else "") for role in roles) or "none"


def _permission_role_bindings(
    manifest: dict[str, Any] | None,
    decisions: dict[str, list[str]],
    roles: list[dict[str, Any]],
    *,
    require_all: bool,
) -> dict[str, list[str]]:
    """Resolve explicit role decisions to the role ids Core expects.

    Core gives a manifest permission that is left out of the request to no role,
    so on installation every declared permission needs a decision taken with the
    user: the existing tenant roles that hold it, or ``none``. ``access`` (who sees
    and opens the app) is optional: left out, or ``everyone``, every tenant user.
    """
    declared = [item["name"] for item in _declared_permissions(manifest)]
    unknown = sorted(set(decisions) - {PERMISSION_ACCESS, *declared})
    if unknown:
        raise ValueError("these permissions are not declared by the manifest: " + ", ".join(unknown))
    missing = [name for name in declared if name not in decisions]
    if require_all and missing:
        raise ValueError(
            "ask the user which existing tenant roles hold each application permission, then pass "
            "--permission-role PERMISSION=ROLE[,ROLE...] (or PERMISSION=none) for: " + ", ".join(missing)
            + "; tenant roles: " + describe_roles(roles)
        )
    by_id = {role["id"]: role["id"] for role in roles}
    by_name = {role["name"]: role["id"] for role in roles}
    bindings: dict[str, list[str]] = {}
    for key, tokens in decisions.items():
        special = PERMISSION_EVERYONE if key == PERMISSION_ACCESS else PERMISSION_NOBODY
        if tokens == [special]:
            bindings[key] = []
            continue
        if PERMISSION_EVERYONE in tokens or PERMISSION_NOBODY in tokens:
            raise ValueError(
                f"{key} takes " + ("access=everyone" if key == PERMISSION_ACCESS else f"{key}=none")
                + " alone, or a list of tenant roles"
            )
        resolved = []
        for token in tokens:
            role_id = by_id.get(token.lower()) or by_name.get(token)
            if role_id is None:
                raise ValueError(f"{token} is not a role of this tenant; tenant roles: {describe_roles(roles)}")
            if role_id in resolved:
                raise ValueError(f"{key} lists the role {token} twice")
            resolved.append(role_id)
        bindings[key] = resolved
    return bindings


def _capability_selections(manifest, approved_capabilities) -> dict[str, Any]:
    """Explicit approvals of the manifest capabilities; required ones must be listed."""
    declared = {
        item.get("name"): item for item in (manifest or {}).get("capabilities") or [] if isinstance(item, dict)
    }
    if approved_capabilities is None:
        approved_capabilities = []
    if len(set(approved_capabilities)) != len(approved_capabilities):
        raise ValueError("approve each capability once")
    unknown = sorted(set(approved_capabilities) - set(declared))
    if unknown:
        raise ValueError("approved capabilities are not declared by the manifest: " + ", ".join(unknown))
    missing = sorted(name for name, item in declared.items() if item.get("required") and name not in approved_capabilities)
    if missing:
        raise ValueError(
            "approve every required manifest capability with --approved-capability: " + ", ".join(missing)
        )
    return {"approved_capabilities": list(approved_capabilities)} if declared else {}


def _service_selections(manifest, approved_services, service_bindings) -> dict[str, Any]:
    if manifest is None:
        if approved_services is not None or service_bindings is not None:
            raise ValueError("service selections require the manifest")
        return {}
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be an object")
    services = _declared_roles(manifest, "service_requirements")
    resources = _declared_roles(manifest, "resource_requirements")
    if approved_services is not None and not isinstance(approved_services, list):
        raise ValueError("approved_services must be a list")
    approved = approved_services if approved_services is not None else []
    seen = set()
    for role in approved:
        if not isinstance(role, str) or not _SERVICE_ROLE.fullmatch(role) or role not in services:
            raise ValueError("approved service must name a declared manifest role")
        if role in seen:
            raise ValueError("approved service selections must be unique")
        seen.add(role)
    if any(spec.get("required", False) and role not in seen for role, spec in services.items()):
        raise ValueError("explicitly approve every required service; no services are granted automatically")
    if service_bindings is not None and not isinstance(service_bindings, dict):
        raise ValueError("service_bindings must be an object keyed by manifest resource role")
    def one_binding(binding: Any, spec: dict[str, Any]) -> dict[str, str]:
        if not isinstance(binding, dict) or set(binding) != {"resource_id", "access"}:
            raise ValueError("each binding must contain only resource_id and access")
        if not isinstance(binding["resource_id"], str):
            raise ValueError("binding resource_id must be a UUID string")
        try:
            resource_id = str(uuid.UUID(binding["resource_id"]))
        except ValueError:
            raise ValueError("binding resource_id must be a UUID string") from None
        access = binding["access"]
        if not isinstance(access, str) or access not in {"read", "read_write"}:
            raise ValueError("binding access must be read or read_write")
        if access == "read_write" and (spec.get("kind") != "filesystem" or spec.get("access", "read") != "read_write"):
            raise ValueError("binding write access exceeds the declared resource access")
        return {"resource_id": resource_id, "access": access}

    bindings: dict[str, Any] = {}
    for role, binding in (service_bindings or {}).items():
        if not isinstance(role, str) or not _SERVICE_ROLE.fullmatch(role) or role not in resources:
            raise ValueError("binding must name a declared manifest resource role")
        spec = resources[role]
        if isinstance(binding, list):
            if spec.get("multiple") is not True:
                raise ValueError(f"resource role {role} takes one binding; only multiple: true roles accept a list")
            if not binding:
                raise ValueError(f"resource role {role} needs at least one binding")
            values = [one_binding(item, spec) for item in binding]
            if len({item["resource_id"] for item in values}) != len(values):
                raise ValueError(f"resource role {role} lists the same resource twice")
            bindings[role] = values
        else:
            bindings[role] = one_binding(binding, spec)
    required_resources = {role for role, spec in resources.items() if spec.get("required", False)}
    for role in approved:
        dependencies = services[role].get("resource_roles", [])
        if not isinstance(dependencies, list) or any(not isinstance(item, str) or item not in resources for item in dependencies):
            raise ValueError("approved service references invalid resource roles")
        required_resources.update(dependencies)
    if not required_resources.issubset(bindings):
        raise ValueError("bind every required resource and every approved service resource role")
    selections = {}
    if approved_services is not None:
        selections["approved_services"] = list(approved)
    if service_bindings is not None:
        selections["service_bindings"] = bindings
    return selections


def _load_service_bindings(path: Path) -> dict[str, Any]:
    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("service bindings JSON contains duplicate keys")
            result[key] = value
        return result

    try:
        value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys)
    except json.JSONDecodeError:
        raise ValueError("service bindings file must contain valid JSON") from None
    if not isinstance(value, dict):
        raise ValueError("service bindings file must contain a resource-role mapping")
    return value


TENANT_PREFLIGHT_PATH = "/tenant/applications/preflight"


def _target_paths(base_url: str, api_request: RequestJson) -> dict[str, Any]:
    document = api_request(base_url, "/openapi.json", "", "GET", None)
    paths = document.get("paths") if isinstance(document, dict) else None
    if not isinstance(paths, dict):
        raise RuntimeError("target does not publish an OpenAPI document with paths")
    return paths


def _advertises(paths: dict[str, Any], path: str, method: str) -> bool:
    return isinstance(paths.get(path), dict) and isinstance(paths[path].get(method), dict)


def tenant_preflight(
    api_request: RequestJson,
    base_url: str,
    token: str,
    body: dict[str, Any],
    *,
    allow_stop_replace: bool,
) -> dict[str, Any]:
    """Quote tenant capacity before the mutation; Core checks again atomically."""
    quote = _result(api_request(base_url, TENANT_PREFLIGHT_PATH, token, "POST", {
        **body, "allow_stop_replace": allow_stop_replace,
    }))
    if not isinstance(quote, dict) or not isinstance(quote.get("eligible"), bool):
        raise RuntimeError("tenant preflight returned an unsupported response")
    if quote["eligible"]:
        return quote
    reasons = [
        f"{reason.get('code')}: {reason.get('message')}"
        for reason in quote.get("reasons") or [] if isinstance(reason, dict)
    ]
    hint = ""
    if quote.get("requires_stop_replace") and not allow_stop_replace:
        hint = "; the running revision must stop before the replacement starts: pass --allow-stop-replace to accept the downtime"
    raise RuntimeError("tenant capacity preflight refused the change: " + ("; ".join(reasons) or "no reason returned") + hint)


def _tenant_domain_plan(
    api_request: RequestJson,
    base_url: str,
    token: str,
    routes: list[dict[str, Any]] | None,
    selections: dict[tuple[str, str], str],
) -> list[tuple[str, str, dict[str, str], str]]:
    """Resolve each host-required route to a reserved exact host or a zone label."""
    required = _required_domain_routes(routes)
    unknown_routes = sorted(set(selections) - set(required))
    if unknown_routes:
        labels = ", ".join(f"{component}:{role}" for component, role in unknown_routes)
        raise ValueError(f"domain selections do not match host-required manifest routes: {labels}")
    if not required:
        return []
    hosts = {
        str(uuid.UUID(str(row["id"]))): row for row in _collection(
            api_request(base_url, "/tenant/domains?available_only=true", token, "GET", None), "tenant domains",
        ) if isinstance(row.get("id"), str) and isinstance(row.get("host"), str)
    }
    zones = {
        str(uuid.UUID(str(row["id"]))): row for row in _collection(
            api_request(base_url, "/tenant/domain-zones", token, "GET", None), "tenant domain zones",
        ) if isinstance(row.get("id"), str) and isinstance(row.get("suffix"), str) and row.get("enabled", True)
    }
    plan = []
    missing = []
    for component, role in required:
        selection = selections.get((component, role))
        if selection is None:
            missing.append(f"{component}:{role}")
            continue
        if selection.startswith("zone:"):
            zone_ref, slash, label = selection[len("zone:"):].partition("/")
            zone = zones.get(zone_ref) or next((row for row in zones.values() if row["suffix"] == zone_ref), None)
            if zone is None or not slash or not label:
                raise ValueError(f"{component}:{role} needs zone:ZONE_ID_OR_SUFFIX/LABEL with a zone reserved to this tenant")
            plan.append((component, role, {"zone_id": str(zone["id"]), "label": label}, f"{label}.{zone['suffix']}"))
            continue
        try:
            domain_id = str(uuid.UUID(selection))
        except ValueError:
            raise ValueError(f"domain for {component}:{role} must be a reserved domain UUID or zone:SUFFIX/LABEL") from None
        if domain_id not in hosts:
            raise ValueError(f"domain {domain_id} for {component}:{role} is not an available domain reserved to this tenant")
        plan.append((component, role, {"managed_domain_id": domain_id}, hosts[domain_id]["host"]))
    if missing:
        offered = [f"{row['id']} ({row['host']})" for row in hosts.values()]
        offered += [f"zone:{row['suffix']}/LABEL" for row in zones.values()]
        raise ValueError(
            "select a domain for " + ", ".join(missing) + ". Tenant options: "
            + (", ".join(offered) or "none; ask the platform operator to reserve a domain or zone for this tenant")
        )
    return plan


def _bind_tenant_domains(
    api_request: RequestJson, base_url: str, token: str, deployment_id: str,
    plan: list[tuple[str, str, dict[str, str], str]],
) -> list[dict[str, Any]]:
    bound = []
    for component, role, selection, host in plan:
        try:
            binding = _result(api_request(
                base_url, f"/tenant/applications/deployments/{deployment_id}/domains", token, "POST",
                {"component_name": component, "route_role": role, **selection},
            ))
        except RuntimeError:
            raise RuntimeError(
                f"deployment {deployment_id} was created, but binding {component}:{role} to {host} failed; "
                "finish the route in the tenant Console"
            ) from None
        bound.append({"component_name": component, "route_role": role, "host": host,
                      "binding": binding if isinstance(binding, dict) else None})
    return bound


def wait_for_tenant_deployment(
    api_request: RequestJson, base_url: str, token: str, deployment_id: str, *,
    timeout: float, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Poll until the deployment and every component are ready, or fail on a terminal error."""
    deadline = clock() + timeout
    while True:
        detail = _result(api_request(base_url, f"/tenant/applications/deployments/{deployment_id}", token, "GET", None))
        deployment = detail.get("deployment") if isinstance(detail, dict) else None
        if not isinstance(deployment, dict):
            raise RuntimeError("deployment detail returned an unsupported response")
        status = deployment.get("status")
        components = [row for row in detail.get("components") or [] if isinstance(row, dict)]
        if status == "failed":
            raise RuntimeError(f"deployment {deployment_id} failed: {deployment.get('last_error') or 'no detail'}")
        if status == "deployed" and components and all(row.get("status") == "ready" for row in components):
            return detail
        if clock() >= deadline:
            states = ", ".join(f"{row.get('name')}={row.get('status')}" for row in components) or "no components yet"
            raise RuntimeError(f"deployment {deployment_id} is {status} ({states}) after {int(timeout)} s")
        sleep(5)


def install_deployment(
    *,
    base_url: str,
    tenant: str,
    project_tenant: str,
    package_id: str,
    version_id: str,
    slug: str,
    app_version: str,
    token: str,
    auth_context: str = "tenant",
    deployment_name: str | None = None,
    routes: list[dict[str, Any]] | None = None,
    domain_bindings: dict[tuple[str, str], str] | None = None,
    manifest: dict[str, Any] | None = None,
    approved_services: list[str] | None = None,
    service_bindings: dict[str, Any] | None = None,
    approved_capabilities: list[str] | None = None,
    permission_roles: dict[str, list[str]] | None = None,
    dedicated_filesystems: list[str] | None = None,
    allow_stop_replace: bool = False,
    api_request: RequestJson = request_json,
) -> Any:
    if tenant != project_tenant:
        raise ValueError("selected tenant does not match galene-app-project.json")
    if auth_context not in {"tenant", "publisher"}:
        raise ValueError("auth_context must be tenant or publisher")
    base_url = _validated_base_url(base_url)
    domain_bindings = dict(domain_bindings or {})

    payload: dict[str, Any] = {"package_id": package_id, "version_id": version_id}
    if deployment_name:
        payload["deployment_name"] = deployment_name
    dedicated = list(dedicated_filesystems or [])
    pending = _dedicated_filesystem_bindings(manifest, dedicated, service_bindings)
    if pending:
        service_bindings = {**(service_bindings or {}), **pending}
    payload.update(_service_selections(manifest, approved_services, service_bindings))
    payload.update(_capability_selections(manifest, approved_capabilities))
    filesystem_label = (deployment_name or f"{tenant}-{slug}")[:60]
    permission_roles = dict(permission_roles or {})
    needs_roles = bool(permission_roles or _declared_permissions(manifest))
    verify_service_target(base_url, manifest, auth_context=auth_context, api_request=api_request)

    if auth_context == "tenant":
        available = api_request(base_url, "/tenant/applications/available", token, "GET", None)
        if not _matches_available(_collection(available, "available-app"), package_id, version_id, slug, app_version):
            raise RuntimeError("the selected package/version is not available to this authenticated tenant")
        paths = _target_paths(base_url, api_request)
        tenant_domain_plan = []
        if _required_domain_routes(routes) or domain_bindings:
            if not _advertises(paths, "/tenant/domains", "get") or not _advertises(
                paths, "/tenant/applications/deployments/{deployment_id}/domains", "post"
            ):
                raise ValueError(
                    "this target has no tenant domain selection API; use the publisher flow or the tenant application UI"
                )
            tenant_domain_plan = _tenant_domain_plan(api_request, base_url, token, routes, domain_bindings)
        if needs_roles:
            payload["permission_role_bindings"] = _permission_role_bindings(
                manifest, permission_roles, tenant_roles(api_request, base_url, token, auth_context="tenant"),
                require_all=True,
            )
        if _advertises(paths, TENANT_PREFLIGHT_PATH, "post"):
            preflight = {"action": "install", "package_id": package_id, "version_id": version_id}
            if deployment_name:
                preflight["deployment_name"] = deployment_name
            tenant_preflight(api_request, base_url, token, preflight, allow_stop_replace=allow_stop_replace)
            payload["allow_stop_replace"] = allow_stop_replace
        elif allow_stop_replace:
            raise ValueError("this target has no tenant capacity policy; --allow-stop-replace does not apply")
        if dedicated:
            if not _advertises(paths, DEDICATED_FILESYSTEM_PATH, "post"):
                raise ValueError("this target cannot create dedicated filesystems from the tenant; bind an existing one")
            _create_dedicated_filesystems(api_request, base_url, token, payload, dedicated,
                                          label=filesystem_label, tenant_id=None, slug=slug)
        path = "/tenant/applications/deployments"
    else:
        if allow_stop_replace:
            raise ValueError("--allow-stop-replace applies to the tenant flow only")
        tenant_id, package_id, version_id = _publisher_targets(
            api_request, base_url, token, tenant, package_id, version_id, slug, app_version
        )
        if needs_roles:
            payload["permission_role_bindings"] = _permission_role_bindings(
                manifest, permission_roles,
                tenant_roles(api_request, base_url, token, auth_context="publisher", tenant_id=tenant_id),
                require_all=True,
            )
        domain_plan = _publisher_domain_bindings(
            api_request, base_url, token, tenant_id, routes, domain_bindings
        )
        payload["package_id"] = package_id
        if dedicated:
            _create_dedicated_filesystems(api_request, base_url, token, payload, dedicated,
                                          label=filesystem_label, tenant_id=tenant_id, slug=slug)
        path = f"/controlplane/tenants/{tenant_id}/application-deployments"
    if auth_context == "tenant":
        domain_plan = []

    result = api_request(base_url, path, token, "POST", payload)
    deployment = _result(result)
    if auth_context == "tenant" and tenant_domain_plan:
        if not isinstance(deployment, dict):
            raise RuntimeError("deployment was created but the API returned no deployment object; bind its domains in the tenant Console")
        try:
            deployment_id = str(uuid.UUID(str(deployment.get("id"))))
        except ValueError:
            raise RuntimeError("deployment was created but returned an invalid ID; bind its domains in the tenant Console") from None
        deployment["domain_bindings"] = _bind_tenant_domains(api_request, base_url, token, deployment_id, tenant_domain_plan)
    if domain_plan and not isinstance(deployment, dict):
        raise RuntimeError("deployment was created but the API returned no deployment object; complete required domains in the Control Plane")
    if domain_plan and isinstance(deployment, dict):
        deployment_id = deployment.get("id")
        try:
            deployment_id = str(uuid.UUID(str(deployment_id)))
        except ValueError:
            raise RuntimeError("deployment was created but returned an invalid deployment ID; complete domain binding in the Control Plane") from None
        bound = []
        for component, role, domain_id, host in domain_plan:
            try:
                binding = _result(
                    api_request(
                        base_url,
                        f"/controlplane/application-deployments/{deployment_id}/domains",
                        token,
                        "POST",
                        {
                            "component_name": component,
                            "route_role": role,
                            "managed_domain_id": domain_id,
                        },
                    )
                )
            except RuntimeError:
                raise RuntimeError(
                    f"deployment {deployment_id} was created, but binding {component}:{role} to {host} failed; finish the route in the Control Plane"
                ) from None
            bound.append({"component_name": component, "route_role": role, "host": host, "binding": binding})
        deployment["domain_bindings"] = bound
    return deployment


def update_tenant_deployment(
    *,
    base_url: str,
    tenant: str,
    project_tenant: str,
    deployment_id: str,
    version_id: str,
    slug: str,
    app_version: str,
    token: str,
    allow_stop_replace: bool = False,
    manifest: dict[str, Any] | None = None,
    permission_roles: dict[str, list[str]] | None = None,
    api_request: RequestJson = request_json,
) -> Any:
    """Move an existing tenant deployment to a newly published immutable version.

    Existing permission bindings are kept by Core; ``permission_roles`` changes
    only the permissions it names (a permission new in this version starts with
    no role unless it is decided here).
    """
    if tenant != project_tenant:
        raise ValueError("selected tenant does not match galene-app-project.json")
    base_url = _validated_base_url(base_url)
    try:
        deployment_id = str(uuid.UUID(deployment_id))
        version_id = str(uuid.UUID(version_id))
    except ValueError:
        raise ValueError("deployment and version IDs must be UUIDs") from None
    detail = _result(api_request(base_url, f"/tenant/applications/deployments/{deployment_id}", token, "GET", None))
    deployment = detail.get("deployment") if isinstance(detail, dict) else None
    package = detail.get("package") if isinstance(detail, dict) else None
    if not isinstance(deployment, dict) or not isinstance(package, dict) or package.get("slug") != slug:
        raise RuntimeError("the selected deployment does not run this app's package")
    available = api_request(base_url, "/tenant/applications/available", token, "GET", None)
    if not _matches_available(_collection(available, "available-app"), str(package.get("id")), version_id, slug, app_version):
        raise RuntimeError("the selected version is not available to this authenticated tenant")
    body: dict[str, Any] = {"version_id": version_id}
    if permission_roles:
        body["permission_role_bindings"] = _permission_role_bindings(
            manifest, permission_roles, tenant_roles(api_request, base_url, token, auth_context="tenant"),
            require_all=False,
        )
    if _advertises(_target_paths(base_url, api_request), TENANT_PREFLIGHT_PATH, "post"):
        tenant_preflight(api_request, base_url, token, {
            "action": "update", "deployment_id": deployment_id, "version_id": version_id,
        }, allow_stop_replace=allow_stop_replace)
        body["allow_stop_replace"] = allow_stop_replace
    elif allow_stop_replace:
        raise ValueError("this target has no tenant capacity policy; --allow-stop-replace does not apply")
    return _result(api_request(base_url, f"/tenant/applications/deployments/{deployment_id}", token, "PATCH", body))


def _parse_domain_bindings(values: list[str]) -> dict[tuple[str, str], str]:
    parsed: dict[tuple[str, str], str] = {}
    for value in values:
        route_key, separator, domain_id = value.partition("=")
        component, colon, role = route_key.rpartition(":")
        if not separator or not colon or not component or not role or not domain_id:
            raise ValueError("domain binding must be COMPONENT:ROLE=MANAGED_DOMAIN_ID")
        key = (component, role)
        if key in parsed:
            raise ValueError(f"duplicate domain binding selector for {component}:{role}")
        parsed[key] = domain_id
    return parsed


def print_permission_choices(
    base_url: str, tenant: str, project_tenant: str, manifest: dict[str, Any], token: str, *,
    auth_context: str, api_request: RequestJson = request_json,
) -> None:
    """Show what the user must decide: each app permission and the tenant's roles."""
    if tenant != project_tenant:
        raise ValueError("selected tenant does not match galene-app-project.json")
    base_url = _validated_base_url(base_url)
    tenant_id = None
    if auth_context != "tenant":
        rows = _collection(api_request(base_url, "/controlplane/tenants", token, "GET", None), "tenant catalog")
        row = next((item for item in rows if item.get("slug") == tenant), None)
        if row is None:
            raise RuntimeError("selected tenant was not found in the publisher tenant catalog")
        tenant_id = str(uuid.UUID(str(row.get("id"))))
    roles = tenant_roles(api_request, base_url, token, auth_context=auth_context, tenant_id=tenant_id)
    print("Application permissions (decide with the user which roles hold each):")
    print(f"  {PERMISSION_ACCESS}: who sees and opens the app (optional; default every tenant user)")
    for item in _declared_permissions(manifest):
        print(f"  {item['name']}: {item.get('description') or ''}".rstrip())
    print("Tenant roles:")
    for role in roles:
        print(f"  {role['name']}{' (default role)' if role['is_default'] else ''}: {role['description']}".rstrip())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=Path.cwd())
    parser.add_argument("--base-url", required=True, help="Galene API origin or API base path")
    parser.add_argument("--tenant", required=True, help="explicit tenant slug selected in the blueprint")
    parser.add_argument("--auth-context", choices=("tenant", "publisher"), default="tenant")
    parser.add_argument("--app-version", required=True, help="published SemVer to install")
    parser.add_argument("--package-id", help="package to install (not used with --update-deployment)")
    parser.add_argument("--version-id", required=True)
    parser.add_argument("--deployment-name")
    parser.add_argument(
        "--update-deployment", metavar="DEPLOYMENT_ID",
        help="tenant flow: move this existing deployment to --version-id instead of installing",
    )
    parser.add_argument(
        "--allow-stop-replace", action="store_true",
        help="tenant flow: accept stopping the running revision when the tenant budget has no room for both",
    )
    parser.add_argument("--wait", action="store_true", help="tenant flow: wait until the deployment and its components are ready")
    parser.add_argument("--wait-timeout", type=int, default=900, help="seconds to wait with --wait")
    parser.add_argument(
        "--approved-service", action="append", metavar="ROLE",
        help="explicitly approve a manifest service role; repeat for each selection (no automatic grants)",
    )
    parser.add_argument(
        "--approved-capability", action="append", metavar="NAME",
        help="explicitly approve a manifest capability (core_api, identity_provider, ...); every required one must be listed",
    )
    parser.add_argument(
        "--permission-role", action="append", metavar="PERMISSION=ROLE[,ROLE...]",
        help="tenant roles that hold an application permission, decided with the user; every manifest permission "
             "needs one at installation (PERMISSION=none for no role; access=everyone keeps the app visible to all)",
    )
    parser.add_argument(
        "--dedicated-filesystem", action="append", metavar="ROLE",
        help="create a dedicated filesystem for this installation's filesystem resource ROLE and bind it",
    )
    parser.add_argument(
        "--list-roles", action="store_true",
        help="print the manifest permissions and the tenant's existing roles to choose from, then exit",
    )
    parser.add_argument(
        "--service-bindings", type=Path, metavar="JSON_FILE",
        help="JSON mapping of manifest resource roles to {resource_id: UUID, access: read|read_write}",
    )
    parser.add_argument(
        "--domain-binding",
        action="append",
        default=[],
        metavar="COMPONENT:ROLE=MANAGED_DOMAIN_ID|zone:SUFFIX/LABEL",
        help="select an offered domain for each host-required route; the tenant flow also accepts a label in a reserved zone",
    )
    args = parser.parse_args()

    try:
        project = args.project.resolve()
        context = load_json(project / "galene-app-project.json")
        errors = validate_project_context(context)
        if errors:
            raise ValueError("invalid project context: " + "; ".join(errors))
        manifest = load_json(project / "galene-app.json")
        token_name = "GALENE_TENANT_TOKEN" if args.auth_context == "tenant" else "GALENE_CONTROLPLANE_TOKEN"
        token = os.environ.get(token_name, "")
        if not token:
            raise ValueError(f"set {token_name} from the approved secret manager/environment")
        permission_roles = _parse_permission_roles(args.permission_role)
        if args.list_roles:
            print_permission_choices(
                args.base_url, args.tenant, context["tenant"]["slug"], manifest, token, auth_context=args.auth_context,
            )
            return 0
        if args.update_deployment:
            if args.auth_context != "tenant":
                raise ValueError("--update-deployment uses the tenant flow")
            result = update_tenant_deployment(
                base_url=args.base_url, tenant=args.tenant, project_tenant=context["tenant"]["slug"],
                deployment_id=args.update_deployment, version_id=args.version_id,
                slug=manifest["app"]["slug"], app_version=args.app_version, token=token,
                allow_stop_replace=args.allow_stop_replace,
                manifest=manifest,
                permission_roles=permission_roles,
            )
        else:
            if not args.package_id:
                raise ValueError("--package-id is required to install")
            result = install_deployment(
                base_url=args.base_url,
                tenant=args.tenant,
                project_tenant=context["tenant"]["slug"],
                package_id=args.package_id,
                version_id=args.version_id,
                slug=manifest["app"]["slug"],
                app_version=args.app_version,
                token=token,
                auth_context=args.auth_context,
                deployment_name=args.deployment_name,
                routes=manifest.get("routes", []),
                domain_bindings=_parse_domain_bindings(args.domain_binding),
                manifest=manifest,
                approved_services=args.approved_service,
                service_bindings=_load_service_bindings(args.service_bindings) if args.service_bindings else None,
                approved_capabilities=args.approved_capability,
                permission_roles=permission_roles,
                dedicated_filesystems=args.dedicated_filesystem,
                allow_stop_replace=args.allow_stop_replace,
            )
        if args.wait:
            if args.auth_context != "tenant":
                raise ValueError("--wait uses the tenant flow; check publisher installs in the Control Plane")
            deployment_id = result.get("id") if isinstance(result, dict) else None
            if not deployment_id:
                raise RuntimeError("the API returned no deployment ID to wait for")
            print(f"Waiting up to {args.wait_timeout} s for deployment {deployment_id}.")
            detail = wait_for_tenant_deployment(
                request_json, _validated_base_url(args.base_url), token, str(deployment_id), timeout=args.wait_timeout,
            )
            result = detail["deployment"]
            print("Deployment ready: " + ", ".join(
                f"{row.get('name')}={row.get('status')}" for row in detail.get("components") or []
            ))
    except (KeyError, ValueError, RuntimeError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    safe_fields = {
        key: result[key]
        for key in ("id", "status", "desired_status")
        if isinstance(result, dict) and key in result
    }
    action = "Update" if args.update_deployment else "Install"
    print(f"{action} requested for tenant {args.tenant}, app {args.app_version}.")
    if safe_fields:
        print(json.dumps(safe_fields, sort_keys=True))
    else:
        print("Application API accepted the install request.")
    print("Check deployment readiness and run the approved primary workflow in the tenant.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
