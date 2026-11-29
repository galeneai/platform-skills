"""Tenant self-service publication and installation tooling; no stack required."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = SKILL_ROOT / "scripts"
EXAMPLES = SKILL_ROOT / "references" / "contracts" / "examples"
sys.path.insert(0, str(SCRIPTS))

import publish  # noqa: E402
import install  # noqa: E402
from install import _capability_selections, _parse_permission_roles, install_deployment, update_tenant_deployment, wait_for_tenant_deployment  # noqa: E402

PACKAGE_ID = "22222222-2222-4222-8222-222222222222"
VERSION_ID = "33333333-3333-4333-8333-333333333333"
IMPORT_ID = "44444444-4444-4444-8444-444444444444"
REGISTRY_ID = "88888888-8888-4888-8888-888888888888"
DEPLOYMENT_ID = "55555555-5555-4555-8555-555555555555"
DOMAIN_ID = "66666666-6666-4666-8666-666666666666"
ZONE_ID = "77777777-7777-4777-8777-777777777777"


def manifest(name: str) -> dict:
    return json.loads((EXAMPLES / name).read_text(encoding="utf-8"))


def openapi(*routes: dict) -> dict:
    paths: dict = {}
    for group in routes:
        for path, methods in group.items():
            paths.setdefault(path, {}).update({method: {} for method in methods})
    return {"openapi": "3.1.0", "paths": paths}


class FakeApi:
    """Route-keyed fake of the public API: records calls, answers from a table."""

    def __init__(self, answers: dict):
        self.answers = answers
        self.calls: list[tuple[str, str, object]] = []

    def __call__(self, base, path, token, method, payload):
        self.calls.append((method, path, payload))
        answer = self.answers.get((method, path))
        if answer is None:
            raise AssertionError(f"unexpected call {method} {path}")
        if callable(answer):
            return answer(payload)
        if isinstance(answer, list) and answer and isinstance(answer[0], dict) and "__seq__" in answer[0]:
            return answer.pop(0)["__seq__"]
        return answer

    def mutations(self):
        return [(method, path) for method, path, _ in self.calls if method != "GET"]


def ok(result):
    return {"success": True, "result": result}


CATALOG = openapi(publish.TENANT_CATALOG_ROUTES)
CATALOG_AND_ARCHIVE = openapi(publish.TENANT_CATALOG_ROUTES, publish.TENANT_ARCHIVE_ROUTES)
POLICY_ON = ok({"policy": {"private_catalog_enabled": True}})


def direct_answers(overrides=None):
    answers = {
        ("GET", "/openapi.json"): CATALOG,
        ("GET", "/tenant/applications/policy"): POLICY_ON,
        ("GET", "/tenant/applications/packages"): ok([]),
        ("POST", "/tenant/applications/packages"): ok({"id": PACKAGE_ID, "slug": "team-notes", "scope": "private"}),
        ("GET", f"/tenant/applications/packages/{PACKAGE_ID}/versions"): ok([]),
        ("POST", f"/tenant/applications/packages/{PACKAGE_ID}/validate"): ok({"valid": True, "errors": [], "warnings": []}),
        ("POST", f"/tenant/applications/packages/{PACKAGE_ID}/versions"): ok({"id": VERSION_ID, "status": "active"}),
    }
    answers.update(overrides or {})
    return answers


def run_publish(api, **kwargs):
    defaults = dict(
        base_url="https://core.example", tenant="acme-test", project_tenant="acme-test",
        registry_choice="external-owner", manifest=manifest("team-notes-manifest.json"),
        version="1.2.0", token="test-only-token", api_request=api,
        sleep=lambda _seconds: None,
    )
    defaults.update(kwargs)
    return publish.publish(**defaults)


class TenantPublicationTests(unittest.TestCase):
    def test_external_registry_version_is_validated_then_created_in_a_new_private_package(self):
        api = FakeApi(direct_answers())
        result = run_publish(api)
        self.assertEqual(result["version_id"], VERSION_ID)
        self.assertEqual(api.mutations(), [
            ("POST", "/tenant/applications/packages"),
            ("POST", f"/tenant/applications/packages/{PACKAGE_ID}/validate"),
            ("POST", f"/tenant/applications/packages/{PACKAGE_ID}/versions"),
        ])
        created = next(payload for method, path, payload in api.calls if (method, path) == ("POST", "/tenant/applications/packages"))
        self.assertEqual(created, {"slug": "team-notes", "name": "Team Notes"})

    def test_a_new_draft_package_is_activated_after_its_first_version(self):
        api = FakeApi(direct_answers({
            ("POST", "/tenant/applications/packages"): ok({"id": PACKAGE_ID, "slug": "team-notes", "status": "draft"}),
            ("PATCH", f"/tenant/applications/packages/{PACKAGE_ID}"): ok({"id": PACKAGE_ID, "status": "active"}),
        }))
        run_publish(api)
        self.assertEqual(api.mutations()[-2:], [
            ("POST", f"/tenant/applications/packages/{PACKAGE_ID}/versions"),
            ("PATCH", f"/tenant/applications/packages/{PACKAGE_ID}"),
        ])
        self.assertEqual(api.calls[-1][2], {"status": "active"})

    def test_a_draft_package_left_by_an_earlier_run_is_reused_and_a_suspended_one_refused(self):
        draft = FakeApi(direct_answers({
            ("GET", "/tenant/applications/packages"): ok([{"id": PACKAGE_ID, "slug": "team-notes", "scope": "private", "status": "draft"}]),
            ("PATCH", f"/tenant/applications/packages/{PACKAGE_ID}"): ok({"id": PACKAGE_ID, "status": "active"}),
        }))
        run_publish(draft)
        self.assertNotIn(("POST", "/tenant/applications/packages"), draft.mutations())
        self.assertIn(("PATCH", f"/tenant/applications/packages/{PACKAGE_ID}"), draft.mutations())
        suspended = FakeApi(direct_answers({
            ("GET", "/tenant/applications/packages"): ok([{"id": PACKAGE_ID, "slug": "team-notes", "scope": "private", "status": "suspended"}]),
        }))
        with self.assertRaisesRegex(RuntimeError, "is suspended"):
            run_publish(suspended)
        self.assertEqual(suspended.mutations(), [])

    def test_missing_tenant_routes_stop_before_any_authenticated_request(self):
        api = FakeApi({("GET", "/openapi.json"): openapi({"/tenant/applications/policy": ("get",)})})
        with self.assertRaisesRegex(RuntimeError, "does not advertise tenant self-service publication"):
            run_publish(api)
        self.assertEqual([path for _, path, _ in api.calls], ["/openapi.json"])

    def test_disabled_private_catalog_stops_before_package_creation(self):
        api = FakeApi(direct_answers({("GET", "/tenant/applications/policy"): ok({"policy": {"private_catalog_enabled": False}})}))
        with self.assertRaisesRegex(RuntimeError, "publication is disabled"):
            run_publish(api)
        self.assertEqual(api.mutations(), [])

    def test_platform_package_slug_and_existing_version_are_refused(self):
        platform = FakeApi(direct_answers({("GET", "/tenant/applications/packages"): ok([
            {"id": PACKAGE_ID, "slug": "team-notes", "scope": "global", "owner_tenant_id": None},
        ])}))
        with self.assertRaisesRegex(RuntimeError, "platform catalog package"):
            run_publish(platform)
        existing = FakeApi(direct_answers({
            ("GET", "/tenant/applications/packages"): ok([{"id": PACKAGE_ID, "slug": "team-notes", "scope": "private"}]),
            ("GET", f"/tenant/applications/packages/{PACKAGE_ID}/versions"): ok([{"id": VERSION_ID, "version": "1.2.0"}]),
        }))
        with self.assertRaisesRegex(RuntimeError, "immutable"):
            run_publish(existing)
        self.assertEqual(platform.mutations() + existing.mutations(), [])

    def test_core_rejection_is_reported_without_creating_the_version(self):
        api = FakeApi(direct_answers({("POST", f"/tenant/applications/packages/{PACKAGE_ID}/validate"): ok({
            "valid": False, "errors": [{"path": "components.0.image_source", "message": "unknown registry source"}],
        })}))
        with self.assertRaisesRegex(RuntimeError, "unknown registry source"):
            run_publish(api)
        self.assertNotIn(("POST", f"/tenant/applications/packages/{PACKAGE_ID}/versions"), api.mutations())

    def test_tenant_and_registry_choice_must_match_the_project(self):
        with self.assertRaisesRegex(ValueError, "does not match"):
            run_publish(FakeApi({}), tenant="other")
        with self.assertRaisesRegex(ValueError, "integrated but no component"):
            run_publish(FakeApi({}), registry_choice="integrated")


class TenantArchiveImportTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.archive = Path(self.directory.name) / "release-images.tar"
        self.archive.write_bytes(b"x" * 1024)
        self.uploads: list[tuple[str, dict, int]] = []

    def tearDown(self):
        self.directory.cleanup()

    def upload(self, url, headers, data):
        self.uploads.append((url, headers, len(data)))
        return '"etag-1"'

    def answers(self, statuses):
        sequence = [{"__seq__": ok(status)} for status in statuses]
        return direct_answers({
            ("GET", "/openapi.json"): CATALOG_AND_ARCHIVE,
            ("GET", "/tenant/applications/archive-registry"): ok({"id": REGISTRY_ID, "name": "Integrated", "endpoint": "registry"}),
            ("POST", f"/tenant/applications/packages/{PACKAGE_ID}/archive-imports"): ok({"id": IMPORT_ID, "status": "uploading"}),
            ("POST", f"/tenant/application-archive-imports/{IMPORT_ID}/parts/1"): ok({
                "url": "https://staging.example/part?X-Amz-Signature=secret", "expires_at": "later",
                "required_headers": {"Content-Type": "application/octet-stream"},
            }),
            ("POST", f"/tenant/application-archive-imports/{IMPORT_ID}/complete"): ok({"id": IMPORT_ID, "status": "queued"}),
            ("GET", f"/tenant/application-archive-imports/{IMPORT_ID}"): sequence,
            ("POST", f"/tenant/application-archive-imports/{IMPORT_ID}/select-images"): ok({"id": IMPORT_ID}),
        })

    def test_multi_image_archive_is_uploaded_mapped_by_reference_and_published(self):
        awaiting = {"status": "awaiting_selection", "component_names": ["web", "api"], "candidate_images": [
            {"id": "docker-0", "reference": "acme/team-notes-api:1.2.0"},
            {"id": "docker-1", "reference": "acme/team-notes-web:1.2.0"},
        ]}
        ready = {"status": "ready", "result_version_id": VERSION_ID, "component_digests": {"web": "sha256:a", "api": "sha256:b"}}
        api = FakeApi(self.answers([{"status": "validating"}, awaiting, {"status": "importing"}, ready]))
        result = run_publish(
            api, registry_choice="integrated", manifest=manifest("multi-component-archive-import-manifest.json"),
            archive=self.archive, upload_part=self.upload,
            expected_images={"web": "acme/team-notes-web:1.2.0", "api": "acme/team-notes-api:1.2.0"},
        )
        self.assertEqual(result["version_id"], VERSION_ID)
        self.assertEqual(self.uploads, [("https://staging.example/part?X-Amz-Signature=secret",
                                         {"Content-Type": "application/octet-stream"}, 1024)])
        complete = next(payload for method, path, payload in api.calls if path.endswith("/complete"))
        self.assertEqual(complete["archive_size_bytes"], 1024)
        self.assertEqual(complete["parts"], [{"PartNumber": 1, "ETag": '"etag-1"'}])
        mapping = next(payload for method, path, payload in api.calls if path.endswith("/select-images"))
        self.assertEqual(mapping, {"mappings": [
            {"component_name": "web", "candidate_id": "docker-1"},
            {"component_name": "api", "candidate_id": "docker-0"},
        ]})
        self.assertNotIn(("POST", f"/tenant/applications/packages/{PACKAGE_ID}/versions"), api.mutations())

    def test_failed_import_reports_its_error_and_publishes_nothing(self):
        api = FakeApi(self.answers([{"status": "failed", "error_message": "image copy failed"}]))
        with self.assertRaisesRegex(RuntimeError, "ended failed: image copy failed"):
            run_publish(api, registry_choice="integrated", manifest=manifest("multi-component-archive-import-manifest.json"),
                        archive=self.archive, upload_part=self.upload)

    def test_archive_component_outside_the_tenant_integrated_registry_is_refused(self):
        api = FakeApi(self.answers([]))
        api.answers[("GET", "/tenant/applications/archive-registry")] = ok({"id": PACKAGE_ID})
        with self.assertRaisesRegex(ValueError, "integrated registry"):
            run_publish(api, registry_choice="integrated", manifest=manifest("multi-component-archive-import-manifest.json"),
                        archive=self.archive, upload_part=self.upload)
        self.assertNotIn(("POST", f"/tenant/applications/packages/{PACKAGE_ID}/archive-imports"), api.mutations())

    def test_mapping_must_cover_every_component_and_match_an_inspected_reference(self):
        record = {"component_names": ["web", "api"], "candidate_images": [{"id": "docker-0", "reference": "acme/web:1"}]}
        with self.assertRaisesRegex(ValueError, "every imported component"):
            publish.select_candidates(record, {"web": "acme/web:1"})
        with self.assertRaisesRegex(RuntimeError, "no inspected image matches acme/api:1"):
            publish.select_candidates(record, {"web": "acme/web:1", "api": "acme/api:1"})

    def test_large_archives_keep_within_the_part_limit(self):
        self.assertEqual(publish._part_size(10, 1), publish.PART_SIZE_MIN)
        size = publish.PART_SIZE_MIN * publish.MAX_PARTS * 2
        self.assertLessEqual(-(-size // publish._part_size(size, publish.PART_SIZE_MIN)), publish.MAX_PARTS)


TENANT_INSTALL_ROUTES = {
    "/tenant/applications/preflight": ("post",),
    "/tenant/domains": ("get",),
    "/tenant/applications/deployments/{deployment_id}/domains": ("post",),
}
AVAILABLE = ok([{"package": {"id": PACKAGE_ID, "slug": "team-notes"}, "version": {"id": VERSION_ID, "version": "1.2.0"}}])


def install_answers(overrides=None):
    answers = {
        ("GET", "/openapi.json"): openapi(TENANT_INSTALL_ROUTES),
        ("GET", "/tenant/applications/available"): AVAILABLE,
        ("POST", "/tenant/applications/preflight"): ok({"eligible": True, "requires_stop_replace": False, "reasons": []}),
        ("GET", "/tenant/domains?available_only=true"): ok([{"id": DOMAIN_ID, "host": "notes.acme.example"}]),
        ("GET", "/tenant/domain-zones"): ok([{"id": ZONE_ID, "suffix": "apps.acme.example", "enabled": True}]),
        ("POST", "/tenant/applications/deployments"): ok({"id": DEPLOYMENT_ID, "status": "pending"}),
        ("POST", f"/tenant/applications/deployments/{DEPLOYMENT_ID}/domains"): ok({"id": "binding"}),
    }
    answers.update(overrides or {})
    return answers


def run_install(api, **kwargs):
    defaults = dict(
        base_url="https://core.example", tenant="acme-test", project_tenant="acme-test", package_id=PACKAGE_ID,
        version_id=VERSION_ID, slug="team-notes", app_version="1.2.0", token="test-only-token",
        routes=manifest("team-notes-manifest.json")["routes"], api_request=api,
    )
    defaults.update(kwargs)
    return install_deployment(**defaults)


class TenantInstallTests(unittest.TestCase):
    def test_reserved_host_and_zone_label_are_bound_after_an_eligible_preflight(self):
        for selection, expected in (
            (DOMAIN_ID, {"managed_domain_id": DOMAIN_ID}),
            ("zone:apps.acme.example/notes", {"zone_id": ZONE_ID, "label": "notes"}),
        ):
            with self.subTest(selection=selection):
                api = FakeApi(install_answers())
                result = run_install(api, domain_bindings={("web", "frontend"): selection})
                self.assertEqual(api.mutations(), [
                    ("POST", "/tenant/applications/preflight"),
                    ("POST", "/tenant/applications/deployments"),
                    ("POST", f"/tenant/applications/deployments/{DEPLOYMENT_ID}/domains"),
                ])
                binding = api.calls[-1][2]
                self.assertEqual(binding, {"component_name": "web", "route_role": "frontend", **expected})
                self.assertEqual(result["domain_bindings"][0]["route_role"], "frontend")
                install = next(payload for method, path, payload in api.calls if path == "/tenant/applications/deployments")
                self.assertIs(install["allow_stop_replace"], False)

    def test_missing_or_foreign_domain_stops_before_the_deployment_is_created(self):
        for selections, message in (
            ({}, "select a domain for web:frontend"),
            ({("web", "frontend"): "99999999-9999-4999-8999-999999999999"}, "not an available domain"),
            ({("web", "frontend"): "zone:other.example/notes"}, "zone reserved to this tenant"),
        ):
            with self.subTest(message=message):
                api = FakeApi(install_answers())
                with self.assertRaisesRegex(ValueError, message):
                    run_install(api, domain_bindings=selections)
                self.assertEqual(api.mutations(), [])

    def test_refused_preflight_explains_stop_replace_and_creates_nothing(self):
        api = FakeApi(install_answers({("POST", "/tenant/applications/preflight"): ok({
            "eligible": False, "requires_stop_replace": True,
            "reasons": [{"code": "stop_replace_required", "message": "The update requires stopping the current revision"}],
        })}))
        with self.assertRaisesRegex(RuntimeError, "--allow-stop-replace"):
            run_install(api, domain_bindings={("web", "frontend"): DOMAIN_ID})
        self.assertEqual(api.mutations(), [("POST", "/tenant/applications/preflight")])

    def test_update_quotes_the_new_version_then_patches_only_the_version(self):
        api = FakeApi(install_answers({
            ("GET", f"/tenant/applications/deployments/{DEPLOYMENT_ID}"): ok({
                "deployment": {"id": DEPLOYMENT_ID}, "package": {"id": PACKAGE_ID, "slug": "team-notes"},
            }),
            ("PATCH", f"/tenant/applications/deployments/{DEPLOYMENT_ID}"): ok({"id": DEPLOYMENT_ID, "status": "updating"}),
        }))
        result = update_tenant_deployment(
            base_url="https://core.example", tenant="acme-test", project_tenant="acme-test", deployment_id=DEPLOYMENT_ID,
            version_id=VERSION_ID, slug="team-notes", app_version="1.2.0", token="test-only-token",
            allow_stop_replace=True, api_request=api,
        )
        self.assertEqual(result["status"], "updating")
        preflight = next(payload for method, path, payload in api.calls if path == "/tenant/applications/preflight")
        self.assertEqual(preflight, {"action": "update", "deployment_id": DEPLOYMENT_ID, "version_id": VERSION_ID,
                                     "allow_stop_replace": True})
        self.assertEqual(api.calls[-1][2], {"version_id": VERSION_ID, "allow_stop_replace": True})

    def test_update_refuses_a_deployment_of_another_package(self):
        api = FakeApi(install_answers({("GET", f"/tenant/applications/deployments/{DEPLOYMENT_ID}"): ok({
            "deployment": {"id": DEPLOYMENT_ID}, "package": {"id": PACKAGE_ID, "slug": "other-app"},
        })}))
        with self.assertRaisesRegex(RuntimeError, "does not run this app"):
            update_tenant_deployment(
                base_url="https://core.example", tenant="acme-test", project_tenant="acme-test",
                deployment_id=DEPLOYMENT_ID, version_id=VERSION_ID, slug="team-notes", app_version="1.2.0",
                token="test-only-token", api_request=api,
            )
        self.assertEqual(api.mutations(), [])


class TenantReadinessTests(unittest.TestCase):
    def detail(self, status, components):
        return {"__seq__": ok({"deployment": {"id": DEPLOYMENT_ID, "status": status, "last_error": "pull failed"},
                               "components": [{"name": name, "status": state} for name, state in components]})}

    def wait(self, sequence, timeout=60):
        clock = iter(range(0, 10_000, 5))
        api = FakeApi({("GET", f"/tenant/applications/deployments/{DEPLOYMENT_ID}"): sequence})
        return wait_for_tenant_deployment(api, "https://core.example", "test-only-token", DEPLOYMENT_ID,
                                          timeout=timeout, sleep=lambda _s: None, clock=lambda: next(clock))

    def test_waits_until_every_component_is_ready(self):
        detail = self.wait([
            self.detail("installing", [("web", "pending")]),
            self.detail("deployed", [("web", "ready"), ("api", "reconciling")]),
            self.detail("deployed", [("web", "ready"), ("api", "ready")]),
        ])
        self.assertEqual(detail["deployment"]["status"], "deployed")

    def test_failure_and_timeout_are_reported(self):
        with self.assertRaisesRegex(RuntimeError, "failed: pull failed"):
            self.wait([self.detail("failed", [("web", "failed")])])
        with self.assertRaisesRegex(RuntimeError, r"is installing \(web=pending\) after 10 s"):
            self.wait([self.detail("installing", [("web", "pending")]) for _ in range(5)], timeout=10)


if __name__ == "__main__":
    unittest.main()


class CapabilityApprovalTests(unittest.TestCase):
    def test_required_capabilities_must_be_approved_explicitly(self):
        team_notes = manifest("team-notes-manifest.json")
        self.assertEqual(
            _capability_selections(team_notes, ["core_api", "identity_provider"]),
            {"approved_capabilities": ["core_api", "identity_provider"]},
        )
        for approved, message in (
            (None, "core_api, identity_provider"),
            (["core_api"], "identity_provider"),
            (["core_api", "identity_provider", "queue"], "not declared by the manifest: queue"),
            (["core_api", "core_api", "identity_provider"], "approve each capability once"),
        ):
            with self.subTest(approved=approved):
                with self.assertRaisesRegex(ValueError, message):
                    _capability_selections(team_notes, approved)
        self.assertEqual(_capability_selections({"capabilities": []}, None), {})


ROLE_ADMIN = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
ROLE_USER = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
ROLES = ok([
    {"id": ROLE_ADMIN, "name": "admin", "description": "Tenant administrator"},
    {"id": ROLE_USER, "name": "user", "description": "Tenant user", "is_default": True},
])
PERMISSION_MANIFEST = {"app": {"slug": "team-notes", "name": "Team Notes"}, "permissions": [
    {"name": "notes.edit", "description": "Edit notes"}, {"name": "notes.admin", "description": "Manage notes"},
]}


class PermissionRoleTests(unittest.TestCase):
    def install(self, decisions, **kwargs):
        api = FakeApi(install_answers({("GET", "/tenant/roles"): ROLES}))
        result = run_install(api, routes=[], manifest=PERMISSION_MANIFEST,
                             permission_roles=_parse_permission_roles(decisions), **kwargs)
        payload = next(body for method, path, body in api.calls if (method, path) == ("POST", "/tenant/applications/deployments"))
        return api, result, payload

    def test_every_manifest_permission_needs_a_role_decision_before_anything_is_created(self):
        api = FakeApi(install_answers({("GET", "/tenant/roles"): ROLES}))
        with self.assertRaisesRegex(ValueError, r"notes\.admin; tenant roles: admin, user \(default role\)"):
            run_install(api, routes=[], manifest=PERMISSION_MANIFEST,
                        permission_roles=_parse_permission_roles(["notes.edit=user"]))
        self.assertEqual(api.mutations(), [])

    def test_roles_are_resolved_by_name_or_id_and_none_and_everyone_are_explicit(self):
        _, _, payload = self.install(["notes.edit=user,admin", f"notes.admin={ROLE_ADMIN}", "access=everyone"])
        self.assertEqual(payload["permission_role_bindings"], {
            "notes.edit": [ROLE_USER, ROLE_ADMIN], "notes.admin": [ROLE_ADMIN], "access": [],
        })
        _, _, payload = self.install(["notes.edit=user", "notes.admin=none", "access=admin"])
        self.assertEqual(payload["permission_role_bindings"]["notes.admin"], [])
        self.assertEqual(payload["permission_role_bindings"]["access"], [ROLE_ADMIN])

    def test_unknown_roles_undeclared_permissions_and_misused_keywords_are_refused(self):
        for decisions, message in (
            (["notes.edit=editors", "notes.admin=admin"], "editors is not a role of this tenant; tenant roles: admin"),
            (["notes.edit=user", "notes.admin=admin", "notes.delete=admin"], "not declared by the manifest: notes.delete"),
            (["notes.edit=user", "notes.admin=admin", "access=none"], "access takes access=everyone alone"),
            (["notes.edit=everyone", "notes.admin=admin"], "notes.edit takes notes.edit=none alone"),
            (["notes.edit=user,user", "notes.admin=admin"], "lists the role user twice"),
        ):
            with self.subTest(decisions=decisions):
                with self.assertRaisesRegex(ValueError, message):
                    self.install(decisions)
        with self.assertRaisesRegex(ValueError, "once"):
            _parse_permission_roles(["access=admin", "access=user"])
        with self.assertRaisesRegex(ValueError, "PERMISSION=ROLE"):
            _parse_permission_roles(["notes.edit="])

    def test_apps_without_permissions_do_not_read_the_roles(self):
        api = FakeApi(install_answers())
        run_install(api, routes=[], manifest={"app": {"slug": "team-notes"}})
        self.assertNotIn(("GET", "/tenant/roles"), [(method, path) for method, path, _ in api.calls])

    def test_update_sends_only_the_decided_permissions(self):
        api = FakeApi(install_answers({
            ("GET", "/tenant/roles"): ROLES,
            ("GET", f"/tenant/applications/deployments/{DEPLOYMENT_ID}"): ok({
                "deployment": {"id": DEPLOYMENT_ID}, "package": {"id": PACKAGE_ID, "slug": "team-notes"},
            }),
            ("PATCH", f"/tenant/applications/deployments/{DEPLOYMENT_ID}"): ok({"id": DEPLOYMENT_ID}),
        }))
        update_tenant_deployment(
            base_url="https://core.example", tenant="acme-test", project_tenant="acme-test",
            deployment_id=DEPLOYMENT_ID, version_id=VERSION_ID, slug="team-notes", app_version="1.2.0",
            token="test-only-token", manifest=PERMISSION_MANIFEST,
            permission_roles=_parse_permission_roles(["notes.admin=admin"]), api_request=api,
        )
        patch = api.calls[-1][2]
        self.assertEqual(patch["permission_role_bindings"], {"notes.admin": [ROLE_ADMIN]})


FILESYSTEM_ID = "99999999-9999-4999-8999-999999999999"
FILESYSTEM_MANIFEST = {"app": {"slug": "team-notes", "name": "Team Notes"}, "resource_requirements": [
    {"role": "workspace", "kind": "filesystem", "access": "read_write", "required": True},
    {"role": "owner", "kind": "notification_recipient", "required": False},
]}


class DedicatedFilesystemTests(unittest.TestCase):
    def setUp(self):
        # The service-contract check of the target is covered elsewhere.
        self.original = install.verify_service_target
        install.verify_service_target = lambda *args, **kwargs: None

    def tearDown(self):
        install.verify_service_target = self.original

    def test_tenant_flow_creates_the_filesystem_then_binds_it_in_the_deployment(self):
        api = FakeApi(install_answers({
            ("GET", "/openapi.json"): openapi(TENANT_INSTALL_ROUTES, {install.DEDICATED_FILESYSTEM_PATH: ("post",)}),
            ("POST", install.DEDICATED_FILESYSTEM_PATH): ok({"filesystem_id": FILESYSTEM_ID}),
        }))
        run_install(api, routes=[], manifest=FILESYSTEM_MANIFEST, deployment_name="notes-team-a",
                    dedicated_filesystems=["workspace"])
        self.assertEqual(api.mutations(), [
            ("POST", "/tenant/applications/preflight"),
            ("POST", install.DEDICATED_FILESYSTEM_PATH),
            ("POST", "/tenant/applications/deployments"),
        ])
        created = next(body for method, path, body in api.calls if path == install.DEDICATED_FILESYSTEM_PATH)
        self.assertEqual(created, {"package_id": PACKAGE_ID, "version_id": VERSION_ID,
                                   "resource_name": "workspace", "instance_label": "notes-team-a"})
        payload = api.calls[-1][2]
        self.assertEqual(payload["service_bindings"], {"workspace": {"resource_id": FILESYSTEM_ID, "access": "read_write"}})

    def test_role_must_be_a_declared_filesystem_bound_once_and_the_route_advertised(self):
        for roles, bindings, message in (
            (["owner"], None, "must name a filesystem resource role"),
            (["missing"], None, "must name a filesystem resource role"),
            (["workspace"], {"workspace": {"resource_id": FILESYSTEM_ID, "access": "read"}}, "bound twice"),
        ):
            with self.subTest(roles=roles):
                with self.assertRaisesRegex(ValueError, message):
                    install._dedicated_filesystem_bindings(FILESYSTEM_MANIFEST, roles, bindings)
        api = FakeApi(install_answers())
        with self.assertRaisesRegex(ValueError, "cannot create dedicated filesystems"):
            run_install(api, routes=[], manifest=FILESYSTEM_MANIFEST, dedicated_filesystems=["workspace"])
        self.assertNotIn(("POST", "/tenant/applications/deployments"), api.mutations())


class AuthorizationSchemeTests(unittest.TestCase):
    def test_control_plane_api_keys_use_the_apikey_scheme_and_other_tokens_bearer(self):
        seen = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self):
                return b"{}"

        def fake_open(request, timeout):
            seen.append(request.get_header("Authorization"))
            return Response()

        original = install.open_no_redirect
        install.open_no_redirect = fake_open
        try:
            for token in ("gln_cp_0123456789abcdef_secret", "gln_tenant_acme_0123456789abcdef_secret", "eyJhbGciOi"):
                install.request_json("https://core.example", "/openapi.json", token)
        finally:
            install.open_no_redirect = original
        self.assertEqual(seen, [
            "ApiKey gln_cp_0123456789abcdef_secret",
            "Bearer gln_tenant_acme_0123456789abcdef_secret",
            "Bearer eyJhbGciOi",
        ])


class ServiceBindingListTests(unittest.TestCase):
    """Core accepts one binding per role, or a list for roles declared multiple: true."""

    def manifest(self):
        return {"resource_requirements": [
            {"role": "workspace", "kind": "filesystem", "access": "read_write", "required": False},
            {"role": "sources", "kind": "filesystem", "access": "read", "multiple": True, "required": False},
        ], "service_requirements": [
            {"role": "files", "service": "filesystem", "operations": ["read"], "resource_roles": ["workspace", "sources"]},
        ]}

    def test_list_only_for_multiple_roles_without_duplicates(self):
        from install import _service_selections
        first = "00000000-0000-4000-8000-000000000101"
        second = "00000000-0000-4000-8000-000000000102"
        selected = _service_selections(self.manifest(), ["files"], {
            "workspace": {"resource_id": first, "access": "read_write"},
            "sources": [{"resource_id": first, "access": "read"}, {"resource_id": second, "access": "read"}],
        })
        self.assertEqual(len(selected["service_bindings"]["sources"]), 2)
        with self.assertRaisesRegex(ValueError, "takes one binding"):
            _service_selections(self.manifest(), ["files"], {"workspace": [{"resource_id": first, "access": "read"}],
                                                              "sources": [{"resource_id": first, "access": "read"}]})
        with self.assertRaisesRegex(ValueError, "same resource twice"):
            _service_selections(self.manifest(), ["files"], {"workspace": {"resource_id": first, "access": "read"},
                                                              "sources": [{"resource_id": second, "access": "read"}] * 2})
