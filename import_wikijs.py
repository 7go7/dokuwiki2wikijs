#!/usr/bin/env python3
"""Import converted DokuWiki revisions into Wiki.js 3."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import mimetypes
import os
import posixpath
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
import unicodedata
from pathlib import Path, PurePosixPath

_MEDIA_LINK_RE = re.compile(r"(?P<image>!)?\[(?P<label>[^]]*)\]\((?P<url>[^)]+)\)")
_IMPORT_MANIFEST_VERSION = 1
PAGE_ACCESS_GROUPS = {"planning/sommerhack": "Sommerhack"}
_MANAGED_ACCESS_RULE_PREFIX = "Importer page access: "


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


def _sanitize_asset_folder_segment(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    ascii_name = normalized.encode("ascii", "ignore").decode("ascii").lower()
    segment = re.sub(r"[^a-z0-9]+", "-", ascii_name).strip("-")
    segment = segment[:240].rstrip("-")
    if not segment:
        raise ValueError(f"Cannot map media folder to a Wiki.js-safe name: {value!r}")
    return segment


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
        folders = (
            *(_sanitize_asset_folder_segment(part) for part in relative.parts[:-1]),
        )
        filename = _sanitize_asset_segment(relative.name)
        remote_path = "/".join((*folders, filename))
        if remote_path in remote_paths:
            raise ValueError(f"Multiple media files map to Wiki.js asset path {remote_path!r}")
        remote_paths.add(remote_path)
        files.append((path, relative.as_posix(), (*folders, filename)))
    return files


def _append_manifest_record(path: Path, record: dict) -> None:
    with path.open("a", encoding="utf-8") as manifest:
        manifest.write(json.dumps(record, ensure_ascii=False) + "\n")
        manifest.flush()
        os.fsync(manifest.fileno())


def read_import_manifest(path: Path) -> tuple[dict, list[dict], set[tuple[str, str]]]:
    if not path.is_file():
        raise FileNotFoundError(path)

    header = None
    resources = {}
    rolled_back = set()
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid import manifest at line {line_number}") from exc
        if not isinstance(record, dict):
            raise ValueError(f"Invalid import manifest record at line {line_number}")
        if line_number == 1:
            if (
                record.get("kind") != "run"
                or record.get("version") != _IMPORT_MANIFEST_VERSION
                or not isinstance(record.get("site_id"), str)
                or not isinstance(record.get("api_url"), str)
                or not isinstance(record.get("locale"), str)
            ):
                raise ValueError("Unsupported or incomplete import manifest header")
            header = record
            continue

        kind = record.get("kind")
        if not isinstance(kind, str):
            raise ValueError(f"Invalid record type at manifest line {line_number}")
        if kind in {"page", "asset"}:
            resource_id = record.get("id")
            resource_path = record.get("path")
            if not isinstance(resource_id, str) or not resource_id:
                raise ValueError(f"Missing resource ID at manifest line {line_number}")
            if not isinstance(resource_path, str) or not resource_path:
                raise ValueError(f"Missing resource path at manifest line {line_number}")
            key = (kind, resource_id)
            existing = resources.get(key)
            if existing and existing["path"] != resource_path:
                raise ValueError(f"Conflicting resource paths at manifest line {line_number}")
            resources[key] = record
        elif kind == "rollback":
            resource_type = record.get("resource_type")
            resource_id = record.get("id")
            if (
                not isinstance(resource_type, str)
                or resource_type not in {"page", "asset"}
                or not isinstance(resource_id, str)
                or not resource_id
            ):
                raise ValueError(f"Invalid rollback record at manifest line {line_number}")
            key = (resource_type, resource_id)
            if key not in resources:
                raise ValueError(f"Rollback record has no matching resource at line {line_number}")
            rolled_back.add(key)
        else:
            raise ValueError(f"Unknown import manifest record at line {line_number}")

    if header is None:
        raise ValueError("Import manifest is empty")
    return header, list(resources.values()), rolled_back


class ImportJournal:
    def __init__(
        self,
        path: Path,
        *,
        site_id: str,
        api_url: str,
        locale: str,
        resume: bool,
    ):
        self.path = path
        if path.exists():
            if not resume:
                raise FileExistsError(
                    f"Import manifest already exists: {path}; use --resume with the same manifest"
                )
            header, resources, rolled_back = read_import_manifest(path)
            expected = (site_id, api_url, locale)
            actual = (header["site_id"], header["api_url"], header["locale"])
            if actual != expected:
                raise ValueError("Import manifest belongs to a different site, URL, or locale")
            if rolled_back:
                raise ValueError("This import manifest has rollback records; use a new manifest")
            self.resources = {
                (record["kind"], record["id"]): record for record in resources
            }
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            header = {
                "kind": "run",
                "version": _IMPORT_MANIFEST_VERSION,
                "site_id": site_id,
                "api_url": api_url,
                "locale": locale,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            with path.open("x", encoding="utf-8") as manifest:
                manifest.write(json.dumps(header) + "\n")
                manifest.flush()
                os.fsync(manifest.fileno())
            self.resources = {}

    def has_resource(self, kind: str, resource_id: str) -> bool:
        return (kind, resource_id) in self.resources

    def record_resource(self, kind: str, resource_id: str, resource_path: str) -> None:
        if kind not in {"page", "asset"}:
            raise ValueError(f"Unsupported import resource type: {kind}")
        if not isinstance(resource_id, str) or not resource_id:
            raise ValueError(f"Missing Wiki.js ID for imported {kind}")
        key = (kind, resource_id)
        existing = self.resources.get(key)
        if existing:
            if existing["path"] != resource_path:
                raise ValueError(f"Resource {resource_id} was recorded at a different path")
            return
        record = {"kind": kind, "id": resource_id, "path": resource_path}
        _append_manifest_record(self.path, record)
        self.resources[key] = record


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
        image = match.group("image") or ""
        return f"{image}[{match.group('label')}]({media_url})"

    return _MEDIA_LINK_RE.sub(replace, content)


def _normalize_api_url(base_url: str) -> str:
    base_url = base_url.rstrip("/")
    parsed = urllib.parse.urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("--url must be an absolute HTTP(S) URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("--url must not contain embedded credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("--url must not contain a query string or fragment")
    if base_url.endswith("/graphql"):
        raise ValueError("--url must be the Wiki.js base URL, not a GraphQL endpoint")
    return base_url if base_url.endswith("/_api") else f"{base_url}/_api"


def parse_site_id(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("--site-id must be a UUID") from exc


class WikiJsClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        site_id: str,
        timeout: int = 60,
    ):
        self.api_url = _normalize_api_url(base_url)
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
        allow_not_found: bool = False,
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
            if allow_not_found and exc.code == 404:
                exc.close()
                return b""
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

    def list_groups(self) -> list[dict]:
        groups = self._request_json("GET", "/groups")
        if not isinstance(groups, list):
            raise RuntimeError("Wiki.js groups API returned an unexpected response")
        return groups

    def get_group(self, group_id: str) -> dict:
        group_id = urllib.parse.quote(group_id, safe="")
        group = self._request_json("GET", f"/groups/{group_id}")
        if not isinstance(group, dict):
            raise RuntimeError("Wiki.js group API returned an unexpected response")
        return group

    def update_group_rules(self, group_id: str, rules: list[dict]) -> None:
        group_id = urllib.parse.quote(group_id, safe="")
        self._request_json(
            "PUT",
            f"/groups/{group_id}",
            payload={"rules": rules},
        )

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

    def delete_page(self, page_id: str) -> None:
        site_id = urllib.parse.quote(self.site_id, safe="")
        page_id = urllib.parse.quote(page_id, safe="")
        self._request(
            "DELETE",
            f"/sites/{site_id}/pages/{page_id}",
            allow_not_found=True,
        )

    def delete_asset(self, asset_id: str) -> None:
        site_id = urllib.parse.quote(self.site_id, safe="")
        asset_id = urllib.parse.quote(asset_id, safe="")
        self._request(
            "DELETE",
            f"/sites/{site_id}/assets/{asset_id}",
            allow_not_found=True,
        )


def _asset_url(asset: dict) -> str:
    path = posixpath.join(asset.get("folderPath") or "", asset["fileName"])
    return "/" + urllib.parse.quote(path, safe="/")


def upload_media(
    client: WikiJsClient,
    media_dir: Path,
    locale: str,
    existing_assets: dict[str, dict],
    journal: ImportJournal,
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
            folder_path = "/".join(remote_parts[:-1])
            try:
                asset = client.upload_asset(
                    path,
                    folder_path,
                    remote_parts[-1],
                    locale,
                )
            except RuntimeError as exc:
                raise RuntimeError(
                    f"Failed to upload media {relative!r} to Wiki.js folder "
                    f"{folder_path!r} using locale {locale!r}: {exc}"
                ) from exc
            actual_path = posixpath.join(
                asset.get("folderPath") or "",
                asset["fileName"],
            )
            journal.record_resource("asset", asset["id"], actual_path)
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


def _normalize_access_path(path: str) -> str:
    normalized = unicodedata.normalize(
        "NFC",
        re.sub(r"\s+", "-", path.strip().strip("/").lower()),
    )
    if not normalized or any(part in {"", ".", ".."} for part in normalized.split("/")):
        raise ValueError(f"Invalid page access path: {path!r}")
    return normalized


def _managed_access_rule_name(path: str, site_id: str, locale: str) -> str:
    suffix = f" [{site_id}:{locale}]"
    name = f"{_MANAGED_ACCESS_RULE_PREFIX}{path}{suffix}"
    if len(name) > 255:
        path_hash = hashlib.sha256(path.encode("utf-8")).hexdigest()
        name = f"{_MANAGED_ACCESS_RULE_PREFIX}{path_hash}{suffix}"
    if len(name) > 255:
        raise ValueError("Site ID and locale are too long for a managed access rule name")
    return name


def _page_access_rules(
    group: dict,
    access_groups: dict[str, str],
    assigned_paths: set[str],
    site_id: str,
    locale: str,
    *,
    preserve_assigned: bool = False,
) -> list[dict]:
    existing_rules = group.get("rules")
    if not isinstance(existing_rules, list) or not all(
        isinstance(rule, dict) for rule in existing_rules
    ):
        raise RuntimeError(f"Wiki.js group {group.get('name')!r} has invalid page rules")

    scope_suffix = f" [{site_id}:{locale}]"
    managed_by_name = {
        rule["name"]: rule
        for rule in existing_rules
        if isinstance(rule.get("name"), str)
        and rule["name"].startswith(_MANAGED_ACCESS_RULE_PREFIX)
        and rule["name"].endswith(scope_suffix)
    }
    rules = [
        rule
        for rule in existing_rules
        if rule.get("name") not in managed_by_name
    ]
    for path in access_groups:
        name = _managed_access_rule_name(path, site_id, locale)
        previous = managed_by_name.get(name, {})
        if preserve_assigned and path in assigned_paths:
            if previous:
                rules.append(previous)
            continue
        rules.append({
            "id": previous.get("id") or str(uuid.uuid4()),
            "name": name,
            "roles": ["read:pages"],
            "match": "SUBTREE",
            "mode": "FORCEALLOW" if path in assigned_paths else "DENY",
            "path": path,
            "tags": [],
            "locales": [locale],
            "sites": [site_id],
        })
    return rules


def configure_page_access(
    client: WikiJsClient,
    access_groups: dict[str, str],
    locale: str,
) -> None:
    normalized_access_groups = {}
    for path, group_name in access_groups.items():
        if (
            not isinstance(path, str)
            or not isinstance(group_name, str)
            or not group_name.strip()
        ):
            raise ValueError("Page access configuration must map paths to non-empty group names")
        normalized_path = _normalize_access_path(path)
        if normalized_path in normalized_access_groups:
            raise ValueError(f"Duplicate page access path: {normalized_path}")
        normalized_access_groups[normalized_path] = group_name.strip()

    groups = client.list_groups()
    group_ids = {}
    for item in groups:
        if not isinstance(item, dict):
            raise RuntimeError("Wiki.js groups API returned an invalid group")
        group_id = item.get("id")
        group_name = item.get("name")
        if not isinstance(group_id, str) or not group_id or not isinstance(group_name, str):
            raise RuntimeError("Wiki.js groups API returned a group without an ID or name")
        key = group_name.casefold()
        if key in group_ids:
            raise RuntimeError(f"Wiki.js has multiple groups named {group_name!r}")
        group_ids[key] = group_id

    assigned_group_ids = {}
    for path, group_name in normalized_access_groups.items():
        group_id = group_ids.get(group_name.casefold())
        if group_id is None:
            raise ValueError(f"Configured Wiki.js group does not exist: {group_name}")
        assigned_group_ids[path] = group_id

    group_details = []
    for group_id in group_ids.values():
        group = client.get_group(group_id)
        if (
            not isinstance(group, dict)
            or group.get("id") != group_id
            or not isinstance(group.get("name"), str)
        ):
            raise RuntimeError(f"Wiki.js returned unexpected details for group {group_id}")
        group_details.append(group)

    # Close configured subtrees for other groups before granting the target groups.
    for group in group_details:
        assigned_paths = {
            path
            for path, group_id in assigned_group_ids.items()
            if group_id == group["id"]
        }
        rules = _page_access_rules(
            group,
            normalized_access_groups,
            assigned_paths,
            client.site_id,
            locale,
            preserve_assigned=True,
        )
        if rules != group["rules"]:
            client.update_group_rules(group["id"], rules)
            group["rules"] = rules

    # Then grant the configured group(s); Wiki.js FORCEALLOW rules override the matching DENYs.
    for group in group_details:
        assigned_paths = {
            path
            for path, group_id in assigned_group_ids.items()
            if group_id == group["id"]
        }
        if not assigned_paths:
            continue
        rules = _page_access_rules(
            group,
            normalized_access_groups,
            assigned_paths,
            client.site_id,
            locale,
        )
        if rules != group["rules"]:
            client.update_group_rules(group["id"], rules)


def replay_page(
    client: WikiJsClient,
    page: dict,
    locale: str,
    existing_id: str | None,
    journal: ImportJournal | None = None,
    *,
    resume: bool,
) -> str:
    states = page["states"]
    if not states:
        raise ValueError(f"No non-empty versions are available for {page['path']}")
    if existing_id is None:
        page_id = client.create_page(page["path"], locale, states[0])
        if journal:
            journal.record_resource("page", page_id, page["path"])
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
    manifest_path: Path | None = None,
    page_access_groups: dict[str, str] | None = None,
    page_access_client: WikiJsClient | None = None,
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
    media_files = _media_files(media_dir)
    asset_paths = {"/".join(remote_parts) for _, _, remote_parts in media_files}
    existing_asset_paths = asset_paths.intersection(existing_assets)
    if existing_asset_paths and not resume:
        raise ValueError(
            f"{len(existing_asset_paths)} target asset(s) already exist; "
            "use --resume only for a prior import"
        )

    replay_pages = []
    total_versions = 0
    for page in pages:
        page["states"] = _api_states(page, {})
        if not page["states"]:
            raise ValueError(f"No non-empty versions are available for {page['path']}")
        replay_pages.append(page)
        total_versions += len(page["states"])

    manifest_path = manifest_path or (
        history_dir / f"wikijs-import-{client.site_id}.jsonl"
    )
    if resume and not manifest_path.exists() and (conflicts or existing_asset_paths):
        raise ValueError(
            "Existing import content has no rollback manifest; refusing to resume safely"
        )
    journal = ImportJournal(
        manifest_path,
        site_id=client.site_id,
        api_url=client.api_url,
        locale=locale,
        resume=resume,
    )
    if resume:
        for path in conflicts:
            if not journal.has_resource("page", existing_pages[path]):
                raise ValueError(f"Existing page is not owned by this import: {path}")
        for path in existing_asset_paths:
            if not journal.has_resource("asset", existing_assets[path]["id"]):
                raise ValueError(f"Existing asset is not owned by this import: {path}")

    configure_page_access(
        page_access_client or client,
        PAGE_ACCESS_GROUPS if page_access_groups is None else page_access_groups,
        locale,
    )

    media_urls = upload_media(
        client,
        media_dir,
        locale,
        existing_assets,
        journal,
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
            journal,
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
    parser.add_argument("--site-id", type=parse_site_id, help="Wiki.js site UUID")
    parser.add_argument(
        "--manifest",
        type=Path,
        help="Import/rollback journal (default: history-dir/wikijs-import-<site-id>.jsonl)",
    )
    parser.add_argument("--locale", default="en", help="Wiki.js locale (default: en)")
    parser.add_argument(
        "--token-env",
        default="WIKIJS_TOKEN",
        help="Environment variable holding the Wiki.js personal access token for page and asset operations",
    )
    parser.add_argument(
        "--access-token-env",
        default="WIKIJS_ACCESS_TOKEN",
        help="Environment variable holding a Wiki.js system API key for group access rules",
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
        parser.error(
            f"Set environment variable {args.token_env} with a Wiki.js personal access token"
        )
    access_token = os.environ.get(args.access_token_env)
    if PAGE_ACCESS_GROUPS and not access_token:
        parser.error(
            f"Set environment variable {args.access_token_env} with a Wiki.js system API key "
            "that can manage groups"
        )

    client = WikiJsClient(args.url, token, args.site_id)
    page_access_client = (
        WikiJsClient(args.url, access_token, args.site_id)
        if access_token
        else None
    )
    page_count, version_count = import_history(
        client,
        args.history_dir,
        args.markdown_dir / "_media",
        args.locale,
        resume=args.resume,
        manifest_path=args.manifest,
        page_access_client=page_access_client,
    )
    print(f"Import finished: {page_count} pages and {version_count} revisions.")
    manifest_path = args.manifest or (
        args.history_dir / f"wikijs-import-{args.site_id}.jsonl"
    )
    print(f"Rollback manifest: {manifest_path}")
    print("Final page renders have been queued in Wiki.js.")


if __name__ == "__main__":
    main()
