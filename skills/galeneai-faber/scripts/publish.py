#!/usr/bin/env python3
"""Publish an app version into the authenticated tenant's private catalog.

Tenant self-service publication uses only the tenant's own token (a personal
tenant API key or a tenant bearer) and the tenant catalog API. It never uses
Control Plane credentials and never contacts another tenant's catalog.

Two delivery modes follow the project's registry choice:

* external-owner: every component pins an immutable ``image_source`` digest
  from a tenant registry source; the manifest is validated and the version is
  created directly.
* integrated: components marked ``archive_import`` are uploaded as one Docker
  save or OCI layout archive, inspected, mapped to their candidate image and
  copied by Core; the version is published only when every copy succeeded.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

from _support import SEMVER, load_json, validate_manifest, validate_project_context
from http_client import open_no_redirect
from install import RequestJson, _collection, _result, _validated_base_url, request_json

PART_SIZE_MIN = 5 * 1024 * 1024
PART_SIZE_DEFAULT = 64 * 1024 * 1024
MAX_PARTS = 10_000
IMPORT_TERMINAL = {"ready", "failed", "cancelled"}
IMPORT_WAITING_FOR_SELECTION = "awaiting_selection"

# Routes the tenant flow calls, with their HTTP methods. They are checked on the
# target's public OpenAPI before any authenticated request or mutation.
TENANT_CATALOG_ROUTES: dict[str, tuple[str, ...]] = {
    "/tenant/applications/policy": ("get",),
    "/tenant/applications/packages": ("get", "post"),
    "/tenant/applications/packages/{package_id}": ("patch",),
    "/tenant/applications/packages/{package_id}/versions": ("get", "post"),
    "/tenant/applications/packages/{package_id}/validate": ("post",),
}
TENANT_ARCHIVE_ROUTES: dict[str, tuple[str, ...]] = {
    "/tenant/applications/archive-registry": ("get",),
    "/tenant/applications/packages/{package_id}/archive-imports": ("post",),
    "/tenant/application-archive-imports/{import_id}": ("get",),
    "/tenant/application-archive-imports/{import_id}/parts/{part_number}": ("post",),
    "/tenant/application-archive-imports/{import_id}/complete": ("post",),
    "/tenant/application-archive-imports/{import_id}/select-images": ("post",),
}

UploadPart = Callable[[str, dict[str, str], bytes], str]
Sleep = Callable[[float], None]
Clock = Callable[[], float]


def verify_tenant_catalog_target(
    base_url: str, *, archive: bool, api_request: RequestJson = request_json
) -> None:
    """Fail closed unless the target advertises every tenant route this flow uses."""
    document = api_request(_validated_base_url(base_url), "/openapi.json", "", "GET", None)
    paths = document.get("paths") if isinstance(document, dict) else None
    if not isinstance(paths, dict):
        raise RuntimeError("target does not publish an OpenAPI document with paths")
    required = dict(TENANT_CATALOG_ROUTES)
    if archive:
        required.update(TENANT_ARCHIVE_ROUTES)
    missing = [
        f"{method.upper()} {path}"
        for path, methods in required.items()
        for method in methods
        if not isinstance(paths.get(path), dict) or not isinstance(paths[path].get(method), dict)
    ]
    if missing:
        raise RuntimeError(
            "target does not advertise tenant self-service publication: missing " + ", ".join(missing)
            + "; ask the platform operator for a Core release with the private tenant catalog"
        )


def _uuid(value: Any, description: str) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        raise RuntimeError(f"application API returned an invalid {description} ID") from None


def archive_components(manifest: dict[str, Any]) -> list[str]:
    return [
        component["name"]
        for component in manifest.get("components", [])
        if isinstance(component, dict) and component.get("archive_import")
    ]


def require_private_catalog(base_url: str, token: str, api_request: RequestJson) -> dict[str, Any]:
    policy = _result(api_request(base_url, "/tenant/applications/policy", token, "GET", None))
    values = policy.get("policy") if isinstance(policy, dict) else None
    if not isinstance(values, dict) or values.get("private_catalog_enabled") is not True:
        raise RuntimeError(
            "private application publication is disabled for this tenant; "
            "ask the platform operator to enable it in the tenant application policy"
        )
    return policy


def find_or_create_package(
    base_url: str, token: str, manifest: dict[str, Any], api_request: RequestJson, *, description: str | None = None
) -> tuple[dict[str, Any], bool]:
    slug = manifest["app"]["slug"]
    packages = _collection(api_request(base_url, "/tenant/applications/packages", token, "GET", None), "package catalog")
    for package in packages:
        if package.get("slug") != slug:
            continue
        if package.get("scope") != "private" and package.get("owner_tenant_id") is None:
            raise RuntimeError(
                f"slug {slug} belongs to a platform catalog package; choose another app slug for private publication"
            )
        # draft: created by an earlier publication that never got a version.
        if package.get("status") not in (None, "draft", "active"):
            raise RuntimeError(f"private package {slug} is {package.get('status')}; reactivate it before publishing")
        return package, False
    body: dict[str, Any] = {"slug": slug, "name": manifest["app"].get("name") or slug}
    if description:
        body["description"] = description
    created = _result(api_request(base_url, "/tenant/applications/packages", token, "POST", body))
    if not isinstance(created, dict):
        raise RuntimeError("application API returned no package object")
    return created, True


def activate_package(base_url: str, token: str, package: dict[str, Any], api_request: RequestJson) -> bool:
    """Make a draft private package installable once it has a published version.

    Core creates packages as draft and installs versions only of active packages.
    """
    if package.get("status") in (None, "active"):
        return False
    package_id = _uuid(package.get("id"), "package")
    updated = _result(api_request(
        base_url, f"/tenant/applications/packages/{package_id}", token, "PATCH", {"status": "active"},
    ))
    if not isinstance(updated, dict) or updated.get("status") != "active":
        raise RuntimeError(f"private package {package_id} could not be activated")
    return True


def _existing_versions(base_url: str, token: str, package_id: str, api_request: RequestJson) -> list[dict[str, Any]]:
    return _collection(
        api_request(base_url, f"/tenant/applications/packages/{package_id}/versions", token, "GET", None),
        "version catalog",
    )


def validate_on_server(
    base_url: str, token: str, package_id: str, version: str, manifest: dict[str, Any], api_request: RequestJson
) -> list[str]:
    result = _result(api_request(
        base_url, f"/tenant/applications/packages/{package_id}/validate", token, "POST",
        {"version": version, "manifest": manifest},
    ))
    if not isinstance(result, dict) or not isinstance(result.get("valid"), bool):
        raise RuntimeError("manifest validation returned an unsupported response")
    if result["valid"]:
        return [
            f"{issue.get('path', '')}: {issue.get('message', '')}".strip(": ")
            for issue in result.get("warnings") or [] if isinstance(issue, dict)
        ]
    errors = [
        f"{issue.get('path', '')}: {issue.get('message', '')}".strip(": ")
        for issue in result.get("errors") or [] if isinstance(issue, dict)
    ]
    raise RuntimeError("Core rejected the manifest: " + ("; ".join(errors) or "no detail returned"))


def publish_direct_version(
    base_url: str, token: str, package_id: str, version: str, manifest: dict[str, Any],
    api_request: RequestJson, *, release_notes: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"version": version, "manifest": manifest}
    if release_notes:
        body["release_notes"] = release_notes
    created = _result(api_request(
        base_url, f"/tenant/applications/packages/{package_id}/versions", token, "POST", body,
    ))
    if not isinstance(created, dict):
        raise RuntimeError("application API returned no version object")
    return created


def upload_presigned_part(url: str, headers: dict[str, str], data: bytes) -> str:
    """PUT one archive part to its short-lived URL; never log or return the URL."""
    request = urllib.request.Request(url, data=data, method="PUT", headers={
        **{str(key): str(value) for key, value in headers.items()}, "Content-Length": str(len(data)),
    })
    try:
        with open_no_redirect(request, timeout=300) as response:
            etag = response.headers.get("ETag")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"archive part upload returned HTTP {exc.code}") from None
    except urllib.error.URLError:
        raise RuntimeError(
            "archive part upload failed; the staging endpoint Core returned is not reachable from this machine"
        ) from None
    if not etag:
        raise RuntimeError("archive part upload returned no ETag")
    return etag


def _part_size(size: int, requested: int) -> int:
    part = max(PART_SIZE_MIN, requested)
    if math.ceil(size / part) > MAX_PARTS:
        part = math.ceil(size / MAX_PARTS)
    return part


def upload_archive(
    base_url: str, token: str, import_id: str, archive: Path, api_request: RequestJson,
    *, part_size: int = PART_SIZE_DEFAULT, upload_part: UploadPart = upload_presigned_part,
) -> dict[str, Any]:
    size = archive.stat().st_size
    if size <= 0:
        raise ValueError("image archive is empty")
    chunk = _part_size(size, part_size)
    digest = hashlib.sha256()
    parts = []
    with archive.open("rb") as handle:
        number = 1
        while True:
            data = handle.read(chunk)
            if not data:
                break
            digest.update(data)
            target = _result(api_request(
                base_url, f"/tenant/application-archive-imports/{import_id}/parts/{number}", token, "POST", None,
            ))
            if not isinstance(target, dict) or not isinstance(target.get("url"), str):
                raise RuntimeError("archive part request returned no upload target")
            headers = target.get("required_headers") or {}
            if not isinstance(headers, dict):
                raise RuntimeError("archive part request returned invalid upload headers")
            parts.append({"PartNumber": number, "ETag": upload_part(target["url"], headers, data)})
            number += 1
    return _result(api_request(
        base_url, f"/tenant/application-archive-imports/{import_id}/complete", token, "POST",
        {"archive_size_bytes": size, "archive_sha256": digest.hexdigest(), "parts": parts},
    ))


def _candidate_reference(candidate: dict[str, Any]) -> str:
    for key in ("reference", "ref", "tag", "image", "name"):
        value = candidate.get(key)
        if isinstance(value, str) and value:
            return value
    tags = candidate.get("repo_tags") or candidate.get("tags")
    if isinstance(tags, list) and tags and isinstance(tags[0], str):
        return tags[0]
    return ""


def select_candidates(record: dict[str, Any], expected_images: dict[str, str]) -> list[dict[str, str]]:
    """Map each imported component to the inspected candidate whose reference matches."""
    components = record.get("component_names") or []
    candidates = record.get("candidate_images") or []
    if not isinstance(components, list) or not isinstance(candidates, list):
        raise RuntimeError("archive import status has an unsupported shape")
    if set(expected_images) != set(components):
        raise ValueError(
            "--image must name every imported component exactly once: " + ", ".join(sorted(components))
        )
    by_reference: dict[str, str] = {}
    for candidate in candidates:
        if isinstance(candidate, dict) and isinstance(candidate.get("id"), str):
            reference = _candidate_reference(candidate)
            if reference:
                by_reference[reference] = candidate["id"]
    mappings = []
    for component in components:
        reference = expected_images[component]
        candidate_id = by_reference.get(reference)
        if candidate_id is None:
            offered = ", ".join(sorted(by_reference)) or "none"
            raise RuntimeError(f"no inspected image matches {reference} for {component}; archive offers: {offered}")
        mappings.append({"component_name": component, "candidate_id": candidate_id})
    return mappings


def wait_for_import(
    base_url: str, token: str, import_id: str, api_request: RequestJson, *,
    expected_images: dict[str, str] | None, timeout: float, sleep: Sleep = time.sleep, clock: Clock = time.monotonic,
    on_status: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    deadline = clock() + timeout
    selected = False
    last_status = None
    while True:
        record = _result(api_request(base_url, f"/tenant/application-archive-imports/{import_id}", token, "GET", None))
        if not isinstance(record, dict):
            raise RuntimeError("archive import status returned no object")
        status = record.get("status")
        if status != last_status and on_status is not None:
            on_status(str(status))
        last_status = status
        if status in IMPORT_TERMINAL:
            return record
        if status == IMPORT_WAITING_FOR_SELECTION and not selected:
            if not expected_images:
                raise RuntimeError(
                    "the archive offers several images; pass --image COMPONENT=REFERENCE for every imported component"
                )
            mappings = select_candidates(record, expected_images)
            _result(api_request(
                base_url, f"/tenant/application-archive-imports/{import_id}/select-images", token, "POST",
                {"mappings": mappings},
            ))
            selected = True
            continue
        if clock() >= deadline:
            raise RuntimeError(f"archive import {import_id} is still {status} after {int(timeout)} s; check it again later")
        sleep(5)


def publish(
    *, base_url: str, tenant: str, project_tenant: str, registry_choice: str, manifest: dict[str, Any],
    version: str, token: str, api_request: RequestJson = request_json, archive: Path | None = None,
    expected_images: dict[str, str] | None = None, release_notes: str | None = None,
    description: str | None = None, timeout: float = 1800, part_size: int = PART_SIZE_DEFAULT,
    upload_part: UploadPart = upload_presigned_part, sleep: Sleep = time.sleep, clock: Clock = time.monotonic,
    report: Callable[[str], None] = lambda message: None,
) -> dict[str, Any]:
    if tenant != project_tenant:
        raise ValueError("selected tenant does not match galene-app-project.json")
    if not SEMVER.fullmatch(version):
        raise ValueError("version must be SemVer")
    base_url = _validated_base_url(base_url)
    imported = archive_components(manifest)
    if registry_choice == "integrated" and not imported:
        raise ValueError("registry choice is integrated but no component declares archive_import")
    if registry_choice == "external-owner" and imported:
        raise ValueError("registry choice is external-owner but components declare archive_import")
    if imported and archive is None:
        raise ValueError("--archive is required for archive_import components")
    if not imported and archive is not None:
        raise ValueError("--archive is only used for archive_import components")
    errors = validate_manifest(manifest, flow="archive-import" if imported else "version", require_digests=not imported)
    if errors:
        raise ValueError("manifest is not publishable: " + "; ".join(errors))

    verify_tenant_catalog_target(base_url, archive=bool(imported), api_request=api_request)
    require_private_catalog(base_url, token, api_request)
    package, created = find_or_create_package(base_url, token, manifest, api_request, description=description)
    package_id = _uuid(package.get("id"), "package")
    report(("created" if created else "using") + f" private package {manifest['app']['slug']} ({package_id})")
    if any(row.get("version") == version for row in _existing_versions(base_url, token, package_id, api_request)):
        raise RuntimeError(f"version {version} already exists; published versions are immutable, choose a new SemVer")

    if not imported:
        for warning in validate_on_server(base_url, token, package_id, version, manifest, api_request):
            report(f"WARN: {warning}")
        created_version = publish_direct_version(
            base_url, token, package_id, version, manifest, api_request, release_notes=release_notes,
        )
        if activate_package(base_url, token, package, api_request):
            report(f"activated private package {package_id}")
        return {"package_id": package_id, "version_id": _uuid(created_version.get("id"), "version"),
                "version": version, "status": created_version.get("status")}

    target = _result(api_request(base_url, "/tenant/applications/archive-registry", token, "GET", None))
    registry_id = _uuid(target.get("id") if isinstance(target, dict) else None, "integrated registry")
    for component in manifest.get("components", []):
        spec = component.get("archive_import") if isinstance(component, dict) else None
        if spec and str(spec.get("registry_source_id")) != registry_id:
            raise ValueError(
                f"component {component.get('name')} must import into the tenant's integrated registry {registry_id}"
            )
    body: dict[str, Any] = {"version": version, "manifest": manifest, "archive_filename": archive.name}
    if release_notes:
        body["release_notes"] = release_notes
    record = _result(api_request(
        base_url, f"/tenant/applications/packages/{package_id}/archive-imports", token, "POST", body,
    ))
    import_id = _uuid(record.get("id") if isinstance(record, dict) else None, "archive import")
    report(f"archive import {import_id} created; uploading {archive.stat().st_size} bytes")
    upload_archive(base_url, token, import_id, archive, api_request, part_size=part_size, upload_part=upload_part)
    final = wait_for_import(
        base_url, token, import_id, api_request, expected_images=expected_images, timeout=timeout,
        sleep=sleep, clock=clock, on_status=lambda status: report(f"archive import {import_id}: {status}"),
    )
    if final.get("status") != "ready":
        raise RuntimeError(
            f"archive import {import_id} ended {final.get('status')}: {final.get('error_message') or 'no detail'}; "
            "retry or cancel it from the tenant App Catalog"
        )
    if activate_package(base_url, token, package, api_request):
        report(f"activated private package {package_id}")
    return {
        "package_id": package_id, "version_id": _uuid(final.get("result_version_id"), "version"),
        "version": version, "import_id": import_id, "component_digests": final.get("component_digests") or {},
    }


def _parse_images(values: list[str]) -> dict[str, str]:
    images: dict[str, str] = {}
    for value in values:
        component, separator, reference = value.partition("=")
        if not separator or not component or not reference:
            raise ValueError("--image must be COMPONENT=IMAGE_REFERENCE")
        if component in images:
            raise ValueError(f"duplicate --image for {component}")
        images[component] = reference
    return images


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project", type=Path, default=Path.cwd())
    parser.add_argument("--base-url", required=True, help="Core API origin or API base path")
    parser.add_argument("--tenant", required=True, help="explicit tenant slug selected in the blueprint")
    parser.add_argument("--version", required=True, help="new immutable SemVer to publish")
    parser.add_argument("--archive", type=Path, help="Docker save or OCI layout archive with the imported images")
    parser.add_argument("--image", action="append", default=[], metavar="COMPONENT=IMAGE_REFERENCE",
                        help="inspected image reference for each archive_import component")
    parser.add_argument("--release-notes", type=Path, help="Markdown release notes file")
    parser.add_argument("--timeout", type=int, default=1800, help="seconds to wait for the archive import")
    parser.add_argument("--part-size-mib", type=int, default=PART_SIZE_DEFAULT // (1024 * 1024))
    args = parser.parse_args()

    try:
        project = args.project.resolve()
        context = load_json(project / "galene-app-project.json")
        errors = validate_project_context(context)
        if errors:
            raise ValueError("invalid project context: " + "; ".join(errors))
        manifest = load_json(project / "galene-app.json")
        token = os.environ.get("GALENE_TENANT_TOKEN", "")
        if not token:
            raise ValueError("set GALENE_TENANT_TOKEN from the approved secret manager/environment")
        result = publish(
            base_url=args.base_url, tenant=args.tenant, project_tenant=context["tenant"]["slug"],
            registry_choice=context["registry"]["choice"], manifest=manifest, version=args.version, token=token,
            archive=args.archive.resolve() if args.archive else None, expected_images=_parse_images(args.image),
            release_notes=args.release_notes.read_text(encoding="utf-8") if args.release_notes else None,
            timeout=args.timeout, part_size=args.part_size_mib * 1024 * 1024, report=print,
        )
    except (KeyError, ValueError, RuntimeError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    print("Published to the tenant's private catalog; install it with install.py --auth-context tenant.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
