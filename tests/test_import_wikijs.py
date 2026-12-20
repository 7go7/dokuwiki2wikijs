import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import import_wikijs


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
        self.existing_pages = existing_pages or {}
        self.updates = []
        self.created = []
        self.rendered = []

    def list_existing(self, _locale):
        return self.existing_pages, {}

    def create_page(self, path, _locale, state):
        self.created.append((path, state))
        return "new-page-id"

    def update_page(self, page_id, state):
        self.updates.append((page_id, state))

    def page_state(self, _page_id, _locale):
        raise AssertionError("Unexpected page state lookup")

    def queue_render(self, page_id):
        self.rendered.append(page_id)


class ImportClientTests(unittest.TestCase):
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

    def test_asset_upload_posts_raw_bytes_and_returns_asset_metadata(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            asset_path = Path(temp_dir) / "photo.png"
            asset_path.write_bytes(b"image-bytes")
            response_body = json.dumps({
                "asset": {
                    "fileName": "photo.png",
                    "folderPath": "_media",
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
                    {"fileName": ["photo.png"], "folderPath": ["_media"], "locale": ["en"]},
                )
                self.assertEqual(request.get_header("Authorization"), "Bearer personal-token")
                self.assertEqual(request.get_header("Content-type"), "image/png")
                self.assertEqual(request.data, b"image-bytes")
                self.assertEqual(timeout, 60)
                return FakeResponse(response_body)

            with patch("import_wikijs.urllib.request.urlopen", side_effect=fake_urlopen):
                asset = client.upload_asset(asset_path, "_media", "photo.png", "en")

            self.assertEqual(asset["folderPath"], "_media")
            self.assertEqual(import_wikijs._asset_url(asset), "/_media/photo.png")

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
                 "content_file": "revisions/start/old.md"},
                {"timestamp": 1700000100, "author": "bob", "summary": "Current", "current": True,
                 "content_file": "revisions/start/current.md"},
            ]
            (history / "revisions" / "start").mkdir(parents=True)
            (history / "revisions" / "start" / "old.md").write_text("# First\n", encoding="utf-8")
            (history / "revisions" / "start" / "current.md").write_text("# Second\n", encoding="utf-8")
            manifest = [
                {
                    "page_id": "start",
                    "path": "start",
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
            client = FakeImportClient()

            result = import_wikijs.import_history(client, history, media, "en")

        self.assertEqual(result, (1, 2))
        self.assertEqual([state["title"] for _, state in client.created], ["First"])
        self.assertEqual([state["title"] for _, state in client.updates], ["Second"])
        self.assertEqual(client.rendered, ["new-page-id"])


if __name__ == "__main__":
    unittest.main()
