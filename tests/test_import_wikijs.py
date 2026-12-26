import argparse
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse
from urllib.error import HTTPError

import import_wikijs
import rollback_wikijs


class FakeResponse:
    def __init__(self, data: bytes):
        self.data = data

    def read(self) -> bytes:
        return self.data

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class FakeImportClient:
    def __init__(self, existing_pages=None):
        self.api_url = "https://wiki.example.com/_api"
        self.site_id = "site-uuid"
        self.existing_pages = existing_pages or {}
        self.groups = [
            {
                "id": "users-group-id",
                "name": "Users",
                "rules": [{
                    "id": "users-default-rule",
                    "name": "Default Rule",
                    "roles": ["read:pages"],
                    "match": "START",
                    "mode": "ALLOW",
                    "path": "",
                    "tags": [],
                    "locales": [],
                    "sites": [],
                }],
            },
            {"id": "sommerhack-group-id", "name": "Sommerhack", "rules": []},
            {"id": "guests-group-id", "name": "Guests", "rules": []},
        ]
        self.group_updates = []
        self.updates = []
        self.created = []
        self.rendered = []
        self.deleted_pages = []
        self.deleted_assets = []
        self.uploaded = []

    def list_existing(self, _locale):
        return self.existing_pages, {}

    def list_groups(self):
        return [{"id": group["id"], "name": group["name"]} for group in self.groups]

    def get_group(self, group_id):
        group = next(group for group in self.groups if group["id"] == group_id)
        return json.loads(json.dumps(group))

    def update_group_rules(self, group_id, rules):
        group = next(group for group in self.groups if group["id"] == group_id)
        group["rules"] = json.loads(json.dumps(rules))
        self.group_updates.append((group_id, rules))

    def create_page(self, path, _locale, state):
        self.created.append((path, state))
        return "new-page-id"

    def update_page(self, page_id, state):
        self.updates.append((page_id, state))

    def page_state(self, _page_id, _locale):
        raise AssertionError("Unexpected page state lookup")

    def queue_render(self, page_id):
        self.rendered.append(page_id)

    def upload_asset(self, path, folder_path, filename, _locale):
        self.uploaded.append(path)
        return {
            "id": "new-asset-id",
            "folderPath": folder_path,
            "fileName": filename,
            "fileSize": path.stat().st_size,
        }

    def delete_page(self, page_id):
        self.deleted_pages.append(page_id)

    def delete_asset(self, asset_id):
        self.deleted_assets.append(asset_id)


class ImportClientTests(unittest.TestCase):
    def test_group_api_uses_v3_endpoints_and_preserves_rule_payload(self):
        client = import_wikijs.WikiJsClient(
            "https://wiki.example.com",
            "personal-token",
            "site-uuid",
        )
        rule = {
            "id": "rule-uuid",
            "name": "Sommerhack access",
            "roles": ["read:pages"],
            "match": "SUBTREE",
            "mode": "DENY",
            "path": "sommerhack",
            "tags": [],
            "locales": ["en"],
            "sites": ["site-uuid"],
        }
        requests = []

        def fake_urlopen(request, timeout):
            requests.append(request)
            if request.full_url.endswith("/groups"):
                return FakeResponse(json.dumps([{"id": "group-uuid", "name": "Users"}]).encode())
            if request.method == "GET":
                return FakeResponse(json.dumps({
                    "id": "group-uuid",
                    "name": "Users",
                    "rules": [rule],
                }).encode())
            return FakeResponse(json.dumps({"ok": True}).encode())

        with patch("import_wikijs.urllib.request.urlopen", side_effect=fake_urlopen):
            self.assertEqual(client.list_groups(), [{"id": "group-uuid", "name": "Users"}])
            self.assertEqual(client.get_group("group-uuid")["rules"], [rule])
            client.update_group_rules("group-uuid", [rule])

        self.assertEqual(
            [(request.method, request.full_url) for request in requests],
            [
                ("GET", "https://wiki.example.com/_api/groups"),
                ("GET", "https://wiki.example.com/_api/groups/group-uuid"),
                ("PUT", "https://wiki.example.com/_api/groups/group-uuid"),
            ],
        )
        self.assertEqual(json.loads(requests[2].data), {"rules": [rule]})

    def test_page_access_rules_deny_other_groups_and_allow_configured_group(self):
        client = FakeImportClient()

        import_wikijs.configure_page_access(
            client,
            {"sommerhack": "Sommerhack"},
            "en",
        )

        rules_by_group = {
            group["name"]: group["rules"]
            for group in client.groups
        }
        managed_name = "Importer page access: sommerhack [site-uuid:en]"
        self.assertEqual(len(rules_by_group["Users"]), 2)
        self.assertEqual(rules_by_group["Users"][0]["name"], "Default Rule")
        for group_name in ("Users", "Guests"):
            rule = next(rule for rule in rules_by_group[group_name] if rule["name"] == managed_name)
            self.assertEqual(rule["mode"], "DENY")
            self.assertEqual(rule["path"], "sommerhack")
            self.assertEqual(rule["match"], "SUBTREE")
            self.assertEqual(rule["roles"], ["read:pages"])
            self.assertEqual(rule["locales"], ["en"])
            self.assertEqual(rule["sites"], ["site-uuid"])
        target_rule = next(
            rule
            for rule in rules_by_group["Sommerhack"]
            if rule["name"] == managed_name
        )
        self.assertEqual(target_rule["mode"], "FORCEALLOW")

        update_count = len(client.group_updates)
        import_wikijs.configure_page_access(
            client,
            {"sommerhack": "Sommerhack"},
            "en",
        )
        self.assertEqual(len(client.group_updates), update_count)

    def test_page_access_rules_are_kept_separate_for_each_locale(self):
        client = FakeImportClient()

        for locale in ("en", "da"):
            import_wikijs.configure_page_access(
                client,
                {"sommerhack": "Sommerhack"},
                locale,
            )

        target_rules = next(
            group["rules"]
            for group in client.groups
            if group["name"] == "Sommerhack"
        )
        self.assertEqual(
            {rule["locales"][0] for rule in target_rules},
            {"en", "da"},
        )

        import_wikijs.configure_page_access(client, {}, "en")

        target_rules = next(
            group["rules"]
            for group in client.groups
            if group["name"] == "Sommerhack"
        )
        self.assertEqual(
            {rule["locales"][0] for rule in target_rules},
            {"da"},
        )

    def test_page_access_configuration_requires_existing_group_before_updates(self):
        client = FakeImportClient()

        with self.assertRaisesRegex(ValueError, "does not exist: Missing"):
            import_wikijs.configure_page_access(
                client,
                {"sommerhack": "Missing"},
                "en",
            )

        self.assertEqual(client.group_updates, [])

    def test_create_and_update_use_v3_page_rest_endpoints(self):
        client = import_wikijs.WikiJsClient(
            "https://wiki.example.com",
            "personal-token",
            "site-uuid",
        )
        state = {
            "title": "Start",
            "content": "# Start",
            "reason": "DokuWiki import (2023-11-14T22:13:20Z by alice): First",
        }
        requests = []

        def fake_urlopen(request, timeout):
            requests.append(request)
            if request.method == "POST":
                return FakeResponse(json.dumps({"page": {"id": "page-uuid"}}).encode())
            return FakeResponse(json.dumps({"ok": True}).encode())

        with patch("import_wikijs.urllib.request.urlopen", side_effect=fake_urlopen):
            page_id = client.create_page("manual/start", "en", state)
            client.update_page(page_id, state)

        self.assertEqual(page_id, "page-uuid")
        self.assertEqual(
            [request.full_url for request in requests],
            [
                "https://wiki.example.com/_api/sites/site-uuid/pages",
                "https://wiki.example.com/_api/sites/site-uuid/pages/page-uuid",
            ],
        )
        self.assertEqual([request.method for request in requests], ["POST", "PATCH"])
        self.assertEqual(
            json.loads(requests[0].data)["reasonForChange"],
            state["reason"],
        )
        self.assertEqual(
            requests[0].get_header("Authorization"),
            "Bearer personal-token",
        )

    def test_rollback_uses_site_scoped_delete_endpoints(self):
        client = import_wikijs.WikiJsClient(
            "https://wiki.example.com",
            "personal-token",
            "site-uuid",
        )
        requests = []

        def fake_urlopen(request, timeout):
            requests.append(request)
            return FakeResponse(b"")

        with patch("import_wikijs.urllib.request.urlopen", side_effect=fake_urlopen):
            client.delete_page("page-uuid")
            client.delete_asset("asset-uuid")

        self.assertEqual([request.method for request in requests], ["DELETE", "DELETE"])
        self.assertEqual(
            [request.full_url for request in requests],
            [
                "https://wiki.example.com/_api/sites/site-uuid/pages/page-uuid",
                "https://wiki.example.com/_api/sites/site-uuid/assets/asset-uuid",
            ],
        )

    def test_rollback_treats_already_missing_resources_as_complete(self):
        client = import_wikijs.WikiJsClient(
            "https://wiki.example.com",
            "personal-token",
            "site-uuid",
        )

        def fake_urlopen(request, timeout):
            raise HTTPError(request.full_url, 404, "Not Found", {}, io.BytesIO(b"missing"))

        with patch("import_wikijs.urllib.request.urlopen", side_effect=fake_urlopen):
            client.delete_page("page-uuid")
            client.delete_asset("asset-uuid")

    def test_site_id_parser_requires_a_uuid(self):
        self.assertEqual(
            import_wikijs.parse_site_id("00000000-0000-0000-0000-000000000000"),
            "00000000-0000-0000-0000-000000000000",
        )
        with self.assertRaisesRegex(argparse.ArgumentTypeError, "must be a UUID"):
            import_wikijs.parse_site_id("not-a-uuid")

    def test_asset_upload_posts_raw_bytes_and_returns_asset_metadata(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            asset_path = Path(temp_dir) / "photo.png"
            asset_path.write_bytes(b"image-bytes")
            response_body = json.dumps({
                "asset": {
                    "fileName": "photo.png",
                    "folderPath": "media",
                    "fileSize": 11,
                }
            }).encode()
            client = import_wikijs.WikiJsClient(
                "https://wiki.example.com",
                "personal-token",
                "site-uuid",
            )

            def fake_urlopen(request, timeout):
                self.assertEqual(request.method, "POST")
                self.assertIn("/_api/sites/site-uuid/assets?", request.full_url)
                self.assertEqual(
                    parse_qs(urlparse(request.full_url).query),
                    {"fileName": ["photo.png"], "folderPath": ["media"], "locale": ["en"]},
                )
                self.assertEqual(request.get_header("Authorization"), "Bearer personal-token")
                self.assertEqual(request.get_header("Content-type"), "image/png")
                self.assertEqual(request.data, b"image-bytes")
                self.assertEqual(timeout, 60)
                return FakeResponse(response_body)

            with patch("import_wikijs.urllib.request.urlopen", side_effect=fake_urlopen):
                asset = client.upload_asset(asset_path, "media", "photo.png", "en")

            self.assertEqual(asset["folderPath"], "media")
            self.assertEqual(import_wikijs._asset_url(asset), "/media/photo.png")

    def test_media_upload_error_includes_locale(self):
        class FailingClient:
            def upload_asset(self, *_args):
                raise RuntimeError('Wiki.js API returned HTTP 400: {"error":"localeNotActive"}')

        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            (media / "photo.png").write_bytes(b"image-bytes")

            with self.assertRaisesRegex(RuntimeError, "using locale 'en'"):
                import_wikijs.upload_media(
                    FailingClient(),
                    media,
                    "en",
                    {},
                    None,
                    resume=False,
                )

    def test_media_folder_paths_use_wikijs_safe_segments(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            nested = media / "Equipment Manuals" / "powertools_v2" / "drill press.pdf"
            nested.parent.mkdir(parents=True)
            nested.write_bytes(b"manual")

            files = import_wikijs._media_files(media)

        self.assertEqual(
            files[0][2],
            ("equipment-manuals", "powertools-v2", "drill_press.pdf"),
        )

    def test_colliding_sanitized_media_folders_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            for folder in ("tool_room", "tool room"):
                path = media / folder / "manual.pdf"
                path.parent.mkdir()
                path.write_bytes(b"manual")

            with self.assertRaisesRegex(ValueError, "Multiple media files map"):
                import_wikijs._media_files(media)

    def test_tree_listing_finds_pages_in_nested_folders(self):
        client = import_wikijs.WikiJsClient(
            "https://wiki.example.com/_api",
            "token",
            "site-uuid",
        )

        def fake_urlopen(request, timeout):
            query = parse_qs(urlparse(request.full_url).query)
            if query.get("parentPath") == ["manual"]:
                entries = [{
                    "id": "page-uuid",
                    "type": "page",
                    "folderPath": "manual",
                    "fileName": "start",
                }]
            else:
                entries = [{
                    "id": "folder-uuid",
                    "type": "folder",
                    "folderPath": "",
                    "fileName": "manual",
                }]
            return FakeResponse(json.dumps(entries).encode())

        with patch("import_wikijs.urllib.request.urlopen", side_effect=fake_urlopen):
            pages, assets = client.list_existing("en")

        self.assertEqual(pages, {"manual/start": "page-uuid"})
        self.assertEqual(assets, {})

    def test_resume_uses_latest_existing_state_and_adds_remaining_revision(self):
        class ResumeClient(FakeImportClient):
            def page_state(self, _page_id, _locale):
                return {"content": "first", "title": "First", "history_count": 1}

        client = ResumeClient()
        page = {
            "path": "manual/start",
            "states": [
                {"content": "first", "title": "First", "reason": "old"},
                {"content": "second", "title": "Second", "reason": "new"},
            ],
        }

        page_id = import_wikijs.replay_page(
            client,
            page,
            "en",
            "existing-id",
            resume=True,
        )

        self.assertEqual(page_id, "existing-id")
        self.assertEqual(client.updates, [("existing-id", page["states"][1])])

    def test_resume_does_not_add_versions_when_import_is_already_complete(self):
        class CompleteClient(FakeImportClient):
            def page_state(self, _page_id, _locale):
                return {"content": "second", "title": "Second", "history_count": 2}

        client = CompleteClient()
        page = {
            "path": "manual/start",
            "states": [
                {"content": "first", "title": "First", "reason": "old"},
                {"content": "second", "title": "Second", "reason": "new"},
            ],
        }

        import_wikijs.replay_page(
            client,
            page,
            "en",
            "existing-id",
            resume=True,
        )

        self.assertEqual(client.updates, [])

    def test_media_references_are_rewritten_to_wikijs_asset_urls(self):
        markdown = "![Diagram](../../_media/manual/diagram.png)"
        rewritten = import_wikijs.rewrite_media_links(
            markdown,
            "manual/guide/start",
            {"manual/diagram.png": "/_media/manual/diagram.png"},
        )

        self.assertEqual(rewritten, "![Diagram](/_media/manual/diagram.png)")

    def test_attachment_links_are_rewritten_to_wikijs_asset_urls(self):
        markdown = "[Wiring diagrams](../../_media/equipment/powertools/tegninger.pdf)"
        rewritten = import_wikijs.rewrite_media_links(
            markdown,
            "equipment/powertools/huvema",
            {"equipment/powertools/tegninger.pdf": "/_media/equipment/powertools/tegninger.pdf"},
        )

        self.assertEqual(
            rewritten,
            "[Wiring diagrams](/_media/equipment/powertools/tegninger.pdf)",
        )

    def test_revision_reason_carries_original_metadata(self):
        reason = import_wikijs._revision_reason(1700000000, "alice", "Updated page")

        self.assertEqual(
            reason,
            "DokuWiki import (2023-11-14T22:13:20Z by alice): Updated page",
        )

    def test_identical_source_revisions_are_not_dropped(self):
        page = {
            "path": "start",
            "versions": [
                {
                    "content": "Same content",
                    "title": "Start",
                    "timestamp": 1700000000,
                    "author": "alice",
                    "summary": "First save",
                },
                {
                    "content": "Same content",
                    "title": "Start",
                    "timestamp": 1700000100,
                    "author": "bob",
                    "summary": "Second save",
                },
            ],
        }

        states = import_wikijs._api_states(page, {})

        self.assertEqual(len(states), 2)
        self.assertIn("alice", states[0]["reason"])
        self.assertIn("bob", states[1]["reason"])

    def test_import_replays_versions_then_queues_final_render(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            history = root / "history"
            history.mkdir()
            revisions = [
                {"timestamp": 1700000000, "author": "alice", "summary": "Old", "current": False,
                 "content_file": "revisions/manual/start/old.md"},
                {"timestamp": 1700000100, "author": "bob", "summary": "Current", "current": True,
                 "content_file": "revisions/manual/start/current.md"},
            ]
            revision_dir = history / "revisions" / "manual" / "start"
            revision_dir.mkdir(parents=True)
            (revision_dir / "old.md").write_text(
                "# First\n\n![Photo](../_media/photo.png)\n",
                encoding="utf-8",
            )
            (revision_dir / "current.md").write_text(
                "# Second\n\n![Photo](../_media/photo.png)\n",
                encoding="utf-8",
            )
            manifest = [
                {
                    "page_id": "start",
                    "path": "manual/start",
                    **revision,
                }
                for revision in revisions
            ]
            (history / "manifest.jsonl").write_text(
                "".join(json.dumps(record) + "\n" for record in manifest),
                encoding="utf-8",
            )
            media = root / "_media"
            media.mkdir()
            (media / "photo.png").write_bytes(b"photo")
            client = FakeImportClient()
            page_access_client = FakeImportClient()

            result = import_wikijs.import_history(
                client,
                history,
                media,
                "en",
                page_access_client=page_access_client,
            )
            run_manifest = history / "wikijs-import-site-uuid.jsonl"
            manifest_header, records, _ = import_wikijs.read_import_manifest(run_manifest)

        self.assertEqual(result, (1, 2))
        self.assertEqual(client.group_updates, [])
        self.assertTrue(page_access_client.group_updates)
        self.assertEqual([state["title"] for _, state in client.created], ["First"])
        self.assertIn("/photo.png", client.created[0][1]["content"])
        self.assertEqual([state["title"] for _, state in client.updates], ["Second"])
        self.assertEqual(client.rendered, ["new-page-id"])
        self.assertEqual(manifest_header["site_id"], "site-uuid")
        self.assertEqual([(record["kind"], record["id"]) for record in records], [
            ("asset", "new-asset-id"),
            ("page", "new-page-id"),
        ])

    def test_import_manifest_requires_resume_and_matching_site(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "run.jsonl"
            journal = import_wikijs.ImportJournal(
                path,
                site_id="site-uuid",
                api_url="https://wiki.example.com/_api",
                locale="en",
                resume=False,
            )
            journal.record_resource("page", "page-uuid", "manual/start")

            with self.assertRaises(FileExistsError):
                import_wikijs.ImportJournal(
                    path,
                    site_id="site-uuid",
                    api_url="https://wiki.example.com/_api",
                    locale="en",
                    resume=False,
                )
            with self.assertRaisesRegex(ValueError, "different site"):
                import_wikijs.ImportJournal(
                    path,
                    site_id="other-site",
                    api_url="https://wiki.example.com/_api",
                    locale="en",
                    resume=True,
                )

    def test_resume_refuses_existing_content_without_its_manifest(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            history = root / "history"
            history.mkdir()
            revision_dir = history / "revisions" / "start"
            revision_dir.mkdir(parents=True)
            (revision_dir / "current.md").write_text("# Start\n", encoding="utf-8")
            (history / "manifest.jsonl").write_text(
                json.dumps({
                    "page_id": "start",
                    "path": "start",
                    "timestamp": 1700000000,
                    "author": "alice",
                    "summary": "Current",
                    "current": True,
                    "content_file": "revisions/start/current.md",
                }) + "\n",
                encoding="utf-8",
            )
            media = root / "_media"
            media.mkdir()
            client = FakeImportClient({"start": "untracked-page-id"})

            with self.assertRaisesRegex(ValueError, "no rollback manifest"):
                import_wikijs.import_history(
                    client,
                    history,
                    media,
                    "en",
                    resume=True,
                )

            self.assertEqual(client.created, [])
            self.assertEqual(client.updates, [])


class RollbackTests(unittest.TestCase):
    class FakeRollbackClient:
        api_url = "https://wiki.example.com/_api"
        site_id = "site-uuid"

        def __init__(self):
            self.deleted = []

        def delete_page(self, page_id):
            self.deleted.append(("page", page_id))

        def delete_asset(self, asset_id):
            self.deleted.append(("asset", asset_id))

    def test_rollback_deletes_only_recorded_resources_and_is_resumable(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            manifest = Path(temp_dir) / "run.jsonl"
            journal = import_wikijs.ImportJournal(
                manifest,
                site_id="site-uuid",
                api_url="https://wiki.example.com/_api",
                locale="en",
                resume=False,
            )
            journal.record_resource("asset", "asset-uuid", "media/photo.png")
            journal.record_resource("page", "page-uuid", "manual/start")
            client = self.FakeRollbackClient()

            result = rollback_wikijs.rollback_import(client, manifest)
            second_result = rollback_wikijs.rollback_import(client, manifest)

            _header, _resources, rolled_back = import_wikijs.read_import_manifest(manifest)

        self.assertEqual(result, (1, 1))
        self.assertEqual(second_result, (0, 0))
        self.assertEqual(
            client.deleted,
            [("page", "page-uuid"), ("asset", "asset-uuid")],
        )
        self.assertEqual(
            rolled_back,
            {("page", "page-uuid"), ("asset", "asset-uuid")},
        )

    def test_rollback_refuses_a_different_target_site(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            manifest = Path(temp_dir) / "run.jsonl"
            import_wikijs.ImportJournal(
                manifest,
                site_id="site-uuid",
                api_url="https://wiki.example.com/_api",
                locale="en",
                resume=False,
            )
            client = self.FakeRollbackClient()
            client.site_id = "other-site"

            with self.assertRaisesRegex(ValueError, "does not match"):
                rollback_wikijs.rollback_import(client, manifest)

            self.assertEqual(client.deleted, [])


if __name__ == "__main__":
    unittest.main()
