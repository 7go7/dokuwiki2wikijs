#!/usr/bin/env python3
"""Remove only the pages and assets recorded by a Wiki.js 3 import manifest."""
from __future__ import annotations

import argparse
import os
from pathlib import Path

from import_wikijs import (
    WikiJsClient,
    _append_manifest_record,
    _normalize_api_url,
    parse_site_id,
    read_import_manifest,
)


def rollback_import(client: WikiJsClient, manifest_path: Path) -> tuple[int, int]:
    header, resources, rolled_back = read_import_manifest(manifest_path)
    if header["site_id"] != client.site_id or header["api_url"] != client.api_url:
        raise ValueError("Import manifest does not match the requested Wiki.js site and URL")

    deleted_pages = 0
    deleted_assets = 0
    for kind in ("page", "asset"):
        for resource in resources:
            key = (kind, resource["id"])
            if resource["kind"] != kind or key in rolled_back:
                continue
            if kind == "page":
                client.delete_page(resource["id"])
                deleted_pages += 1
            else:
                client.delete_asset(resource["id"])
                deleted_assets += 1
            _append_manifest_record(
                manifest_path,
                {
                    "kind": "rollback",
                    "resource_type": kind,
                    "id": resource["id"],
                },
            )
            rolled_back.add(key)
            print(f"Deleted imported {kind}: {resource['path']} ({resource['id']})")
    return deleted_pages, deleted_assets


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Dry-run by default; with --apply, delete only the pages and assets "
            "recorded in a Wiki.js 3 import manifest."
        )
    )
    parser.add_argument("manifest", type=Path, help="Import manifest JSONL path")
    parser.add_argument("--url", required=True, help="Wiki.js base URL")
    parser.add_argument("--site-id", required=True, type=parse_site_id, help="Wiki.js site UUID")
    parser.add_argument(
        "--token-env",
        default="WIKIJS_TOKEN",
        help="Environment variable holding a Wiki.js personal access token",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Perform the deletions; without this flag only show the rollback plan",
    )
    args = parser.parse_args()

    header, resources, rolled_back = read_import_manifest(args.manifest)
    api_url = _normalize_api_url(args.url)
    if header["site_id"] != args.site_id or header["api_url"] != api_url:
        parser.error("The manifest does not match the supplied Wiki.js URL and site ID")

    pending = [
        resource
        for resource in resources
        if (resource["kind"], resource["id"]) not in rolled_back
    ]
    page_count = sum(resource["kind"] == "page" for resource in pending)
    asset_count = sum(resource["kind"] == "asset" for resource in pending)
    print(
        f"{'Rollback' if args.apply else 'Dry run'} for site {args.site_id}: "
        f"{page_count} page(s), {asset_count} asset(s)."
    )
    for resource in pending:
        print(f"  {resource['kind']}: {resource['path']} ({resource['id']})")

    if not args.apply:
        print("No changes made. Pass --apply to delete these imported resources.")
        return

    token = os.environ.get(args.token_env)
    if not token:
        parser.error(f"Set environment variable {args.token_env} with a Wiki.js personal access token")
    client = WikiJsClient(args.url, token, args.site_id)
    deleted_pages, deleted_assets = rollback_import(client, args.manifest)
    print(f"Rollback complete: {deleted_pages} page(s), {deleted_assets} asset(s).")


if __name__ == "__main__":
    main()
