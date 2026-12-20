#!/usr/bin/env python3
"""Import converted DokuWiki revisions into Wiki.js 3."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import mimetypes
import os
import posixpath
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath

_IMAGE_LINK_RE = re.compile(r"!\[(?P<alt>[^]]*)\]\((?P<url>[^)]+)\)")


def _title_from_markdown(content: str, fallback_path: str) -> str:
    for line in content.splitlines():
        match = re.match(r"^#{1,6}\s+(.+?)\s*#*\s*$", line)
        if match:
            return match.group(1).strip()
    return PurePosixPath(fallback_path).name.replace("-", " ").replace("_", " ")


def _revision_reason(timestamp: int | None, author: str, summary: str) -> str:
    details = []
    if timestamp is not None:
        try:
            date = datetime.fromtimestamp(int(timestamp), tz=timezone.utc)
            details.append(date.strftime("%Y-%m-%dT%H:%M:%SZ"))
        except (OverflowError, OSError, TypeError, ValueError):
            details.append(str(timestamp))
    if author:
        details.append(f"by {author}")

    reason = "DokuWiki import"
    if details:
        reason += " (" + " ".join(details) + ")"
    if summary:
        reason += f": {summary}"
    return reason[:255]


def load_history(history_dir: Path) -> list[dict]:
    manifest_path = history_dir / "manifest.jsonl"
    if not manifest_path.is_file():
        raise FileNotFoundError(manifest_path)

    grouped = {}
    root = history_dir.resolve()
    for line_number, line in enumerate(manifest_path.read_text(encoding="utf-8").splitlines(), 1):
        record = json.loads(line)
        content_file = PurePosixPath(record["content_file"])
        if content_file.is_absolute() or ".." in content_file.parts:
            raise ValueError(f"Unsafe history content path on manifest line {line_number}")
        content_path = (root / Path(*content_file.parts)).resolve()
        try:
            content_path.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"History content escapes the archive on line {line_number}") from exc

        content = content_path.read_text(encoding="utf-8")
        version = {
            "timestamp": record.get("timestamp"),
            "author": record.get("author", ""),
            "summary": record.get("summary", ""),
            "current": bool(record["current"]),
            "content": content,
            "title": _title_from_markdown(content, record["path"]),
        }
        grouped.setdefault(record["page_id"], {
            "page_id": record["page_id"],
            "path": record["path"],
            "versions": [],
        })["versions"].append(version)

    pages = []
    for page in grouped.values():
        current_versions = [version for version in page["versions"] if version["current"]]
        if not current_versions:
            continue
        if len(current_versions) != 1:
            raise ValueError(f"Expected one current version for {page['page_id']}")
        archived_versions = sorted(
            (version for version in page["versions"] if not version["current"]),
            key=lambda version: version["timestamp"] or 0,
        )
        versions = archived_versions + current_versions

        states = []
        for version in versions:
            content = version["content"]
            if not content.strip():
                if version["current"]:
                    raise ValueError(f"Current version is empty for {page['page_id']}")
                continue
            state = {
                "content": content,
                "title": version["title"],
                "reason": _revision_reason(
                    version["timestamp"],
                    version["author"],
                    version["summary"],
                ),
            }
            states.append(state)
        if not states:
            continue
        page["states"] = states
        pages.append(page)

    return sorted(pages, key=lambda page: page["path"])


def _sanitize_asset_segment(value: str) -> str:
    value = re.sub(r"[\s,;#]+", "_", value.lower())
    value = re.sub(r"[\x00-\x1f\x80-\x9f<>:\"/\\|?*]", "", value)
    value = value.rstrip(". ")
    if not value or value in {".", ".."}:
        raise ValueError(f"Cannot safely import asset path segment: {value!r}")
    return value


def _media_files(media_dir: Path) -> list[tuple[Path, str, tuple[str, ...]]]:
    if not media_dir.exists():
        return []
    if not media_dir.is_dir():
        raise NotADirectoryError(media_dir)

    files = []
    remote_paths = set()
    for path in sorted(media_dir.rglob("*")):
        if not path.is_file():
            continue
        relative = PurePosixPath(path.relative_to(media_dir).as_posix())
        folders = ("_media", *(_sanitize_asset_segment(part) for part in relative.parts[:-1]))
        filename = _sanitize_asset_segment(relative.name)
        remote_path = "/".join((*folders, filename))
        if remote_path in remote_paths:
            raise ValueError(f"Multiple media files map to Wiki.js asset path {remote_path!r}")
        remote_paths.add(remote_path)
        files.append((path, relative.as_posix(), (*folders, filename)))
    return files


def rewrite_media_links(content: str, page_path: str, media_urls: dict[str, str]) -> str:
    def replace(match: re.Match[str]) -> str:
        url = match.group("url")
        if re.match(r"^(?:https?:|data:|//)", url, re.IGNORECASE):
            return match.group(0)

        decoded_url = urllib.parse.unquote(url)
        media_path = posixpath.normpath(
            posixpath.join(posixpath.dirname(page_path), decoded_url)
        )
        if not media_path.startswith("_media/"):
            return match.group(0)
        media_url = media_urls.get(media_path[len("_media/"):])
        if not media_url:
            return match.group(0)
        return f"![{match.group('alt')}]({media_url})"

    return _IMAGE_LINK_RE.sub(replace, content)


class WikiJsClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        site_id: str,
        timeout: int = 60,
    ):
        base_url = base_url.rstrip("/")
        if base_url.endswith("/graphql"):
            raise ValueError("--url must be the Wiki.js base URL, not a GraphQL endpoint")
        self.api_url = base_url if base_url.endswith("/_api") else f"{base_url}/_api"
        self.token = token
        self.site_id = site_id
        self.timeout = timeout

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, str | int] | None = None,
        body: bytes | None = None,
        content_type: str | None = None,
    ) -> bytes:
        url = f"{self.api_url}{path}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }
        if content_type:
            headers["Content-Type"] = content_type
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            raise RuntimeError(f"Wiki.js API returned HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Could not reach Wiki.js API: {exc.reason}") from exc

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, str | int] | None = None,
        payload: dict | None = None,
        body: bytes | None = None,
        content_type: str | None = None,
    ) -> dict | list:
        if payload is not None and body is not None:
            raise ValueError("Provide either a JSON payload or a raw request body")
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
        response = self._request(
            method,
            path,
            query=query,
            body=body,
            content_type=content_type or ("application/json" if payload is not None else None),
        )
        return json.loads(response) if response else {}

    def list_existing(
        self,
        locale: str,
    ) -> tuple[dict[str, str], dict[str, dict]]:
        pages = {}
        assets = {}
        pending_folders = [""]
        visited_folders = set()
        site_id = urllib.parse.quote(self.site_id, safe="")

        while pending_folders:
            parent_path = pending_folders.pop()
            if parent_path in visited_folders:
                continue
            visited_folders.add(parent_path)
            offset = 0
            while True:
                query = {
                    "types": "folder,page,asset",
                    "locale": locale,
                    "depth": 1,
                    "limit": 1000,
                    "offset": offset,
                }
                if parent_path:
                    query["parentPath"] = parent_path
                entries = self._request_json(
                    "GET",
                    f"/sites/{site_id}/tree",
                    query=query,
                )
                if not isinstance(entries, list):
                    raise RuntimeError("Wiki.js tree API returned an unexpected response")
                for entry in entries:
                    entry_path = posixpath.join(
                        entry.get("folderPath") or "",
                        entry["fileName"],
                    )
                    if entry["type"] == "folder":
                        pending_folders.append(entry_path)
                    elif entry["type"] == "page":
                        pages[entry_path] = entry["id"]
                    elif entry["type"] == "asset":
                        assets[entry_path] = entry
                if len(entries) < 1000:
                    break
                offset += len(entries)
        return pages, assets

    def create_page(self, path: str, locale: str, state: dict) -> str:
        site_id = urllib.parse.quote(self.site_id, safe="")
        response = self._request_json(
            "POST",
            f"/sites/{site_id}/pages",
            payload={
                "path": path,
                "title": state["title"],
                "editor": "markdown",
                "content": state["content"],
                "locale": locale,
                "reasonForChange": state["reason"],
            },
        )
        return response["page"]["id"]

    def update_page(self, page_id: str, state: dict) -> None:
        site_id = urllib.parse.quote(self.site_id, safe="")
        page_id = urllib.parse.quote(page_id, safe="")
        self._request_json(
            "PATCH",
            f"/sites/{site_id}/pages/{page_id}",
            payload={
                "title": state["title"],
                "editor": "markdown",
                "content": state["content"],
                "reasonForChange": state["reason"],
            },
        )

    def page_state(self, page_id: str, locale: str) -> dict:
        site_id = urllib.parse.quote(self.site_id, safe="")
        page_id = urllib.parse.quote(page_id, safe="")
        page = self._request_json(
            "GET",
            f"/sites/{site_id}/pages/{page_id}",
            query={"withContent": "true", "locale": locale},
        )
        history = self._request_json(
            "GET",
            f"/sites/{site_id}/pages/{page_id}/history",
        )
        if not isinstance(history, list):
            raise RuntimeError("Wiki.js history API returned an unexpected response")
        return {
            "content": page.get("content"),
            "title": page.get("title"),
            "history_count": len(history),
        }

    def upload_asset(self, path: Path, folder_path: str, filename: str, locale: str) -> dict:
        site_id = urllib.parse.quote(self.site_id, safe="")
        mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        response = self._request_json(
            "POST",
            f"/sites/{site_id}/assets",
            query={
                "fileName": filename,
                "folderPath": folder_path,
                "locale": locale,
            },
            body=path.read_bytes(),
            content_type=mime_type,
        )
        return response["asset"]

    def queue_render(self, page_id: str) -> None:
        site_id = urllib.parse.quote(self.site_id, safe="")
        page_id = urllib.parse.quote(page_id, safe="")
        self._request(
            "POST",
            f"/sites/{site_id}/pages/{page_id}/render",
        )


def _asset_url(asset: dict) -> str:
    path = posixpath.join(asset.get("folderPath") or "", asset["fileName"])
    return "/" + urllib.parse.quote(path, safe="/")


def upload_media(
    client: WikiJsClient,
    media_dir: Path,
    locale: str,
    existing_assets: dict[str, dict],
    *,
    resume: bool,
) -> dict[str, str]:
    files = _media_files(media_dir)
    for path, _relative, remote_parts in files:
        remote_path = "/".join(remote_parts)
        existing = existing_assets.get(remote_path)
        if existing and not resume:
            raise ValueError(f"Wiki.js asset already exists: {remote_path}")
        if existing and existing.get("fileSize") != path.stat().st_size:
            raise ValueError(f"Existing Wiki.js asset size differs from import: {remote_path}")

    media_urls = {}
    for path, relative, remote_parts in files:
        remote_path = "/".join(remote_parts)
        existing = existing_assets.get(remote_path)
        if existing:
            asset = existing
        else:
            asset = client.upload_asset(
                path,
                "/".join(remote_parts[:-1]),
                remote_parts[-1],
                locale,
            )
            actual_path = posixpath.join(
                asset.get("folderPath") or "",
                asset["fileName"],
            )
            existing_assets[actual_path] = asset
        media_urls[relative] = _asset_url(asset)
    return media_urls


def _api_states(page: dict, media_urls: dict[str, str]) -> list[dict]:
    states = []
    for version in page["versions"]:
        content = rewrite_media_links(version["content"], page["path"], media_urls)
        state = {
            "content": content,
            "title": version["title"],
            "reason": _revision_reason(
                version["timestamp"],
                version["author"],
                version["summary"],
            ),
        }
        if not content.strip():
            continue
        states.append(state)
    return states


def replay_page(
    client: WikiJsClient,
    page: dict,
    locale: str,
    existing_id: str | None,
    *,
    resume: bool,
) -> str:
    states = page["states"]
    if not states:
        raise ValueError(f"No non-empty versions are available for {page['path']}")
    if existing_id is None:
        page_id = client.create_page(page["path"], locale, states[0])
        next_state = 1
    else:
        if not resume:
            raise ValueError(f"Wiki.js page already exists: {page['path']}")
        current = client.page_state(existing_id, locale)
        history_count = current["history_count"]
        if not 1 <= history_count <= len(states):
            raise ValueError(f"Wiki.js history length does not match the import for {page['path']}")
        latest_state = states[history_count - 1]
        if (
            current["content"] != latest_state["content"]
            or current["title"] != latest_state["title"]
        ):
            raise ValueError(f"Wiki.js page state does not match the import at {page['path']}")
        page_id = existing_id
        next_state = history_count

    for state in states[next_state:]:
        client.update_page(page_id, state)
    return page_id


def import_history(
    client: WikiJsClient,
    history_dir: Path,
    media_dir: Path,
    locale: str,
    *,
    resume: bool = False,
) -> tuple[int, int]:
    pages = load_history(history_dir)
    if len({page["path"] for page in pages}) != len(pages):
        raise ValueError("Multiple DokuWiki pages map to the same Wiki.js path")

    existing_pages, existing_assets = client.list_existing(locale)
    conflicts = {page["path"] for page in pages}.intersection(existing_pages)
    if conflicts and not resume:
        raise ValueError(
            f"{len(conflicts)} target page(s) already exist; use --resume only for a prior import"
        )

    replay_pages = []
    total_versions = 0
    for page in pages:
        page["states"] = _api_states(page, {})
        if not page["states"]:
            raise ValueError(f"No non-empty versions are available for {page['path']}")
        replay_pages.append(page)
        total_versions += len(page["states"])

    media_urls = upload_media(
        client,
        media_dir,
        locale,
        existing_assets,
        resume=resume,
    )
    page_ids = []
    for index, page in enumerate(replay_pages, 1):
        page["states"] = _api_states(page, media_urls)
        page_id = replay_page(
            client,
            page,
            locale,
            existing_pages.get(page["path"]),
            resume=resume,
        )
        page_ids.append(page_id)
        print(f"[{index}/{len(replay_pages)}] Imported {page['path']}")

    for page_id in page_ids:
        client.queue_render(page_id)
    return len(replay_pages), total_versions


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Upload converted media and replay DokuWiki revisions into Wiki.js 3."
    )
    parser.add_argument(
        "markdown_dir",
        type=Path,
        help="Converted Markdown directory containing _media",
    )
    parser.add_argument("history_dir", type=Path, help="Revision sidecar directory")
    parser.add_argument("--url", help="Wiki.js base URL, e.g. https://wiki.example.com")
    parser.add_argument("--site-id", help="Wiki.js site UUID")
    parser.add_argument("--locale", default="en", help="Wiki.js locale (default: en)")
    parser.add_argument(
        "--token-env",
        default="WIKIJS_TOKEN",
        help="Environment variable holding a Wiki.js personal access token",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Resume pages whose current history matches this import",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and count the import without contacting Wiki.js",
    )
    args = parser.parse_args()

    pages = load_history(args.history_dir)
    media_files = _media_files(args.markdown_dir / "_media")
    revision_count = sum(len(page["versions"]) for page in pages)
    if args.dry_run:
        print(
            f"Would upload {len(media_files)} media files and replay "
            f"{revision_count} revisions across {len(pages)} pages."
        )
        return
    if not args.url:
        parser.error("--url is required unless --dry-run is used")
    if not args.site_id:
        parser.error("--site-id is required unless --dry-run is used")
    token = os.environ.get(args.token_env)
    if not token:
        parser.error(f"Set environment variable {args.token_env} with a Wiki.js personal access token")

    client = WikiJsClient(args.url, token, args.site_id)
    page_count, version_count = import_history(
        client,
        args.history_dir,
        args.markdown_dir / "_media",
        args.locale,
        resume=args.resume,
    )
    print(f"Import finished: {page_count} pages and {version_count} revisions.")
    print("Final page renders have been queued in Wiki.js.")


if __name__ == "__main__":
    main()
