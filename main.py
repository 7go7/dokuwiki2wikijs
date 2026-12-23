#!/usr/bin/env python3
"""dokuwiki2wikijs.py

A **self‑contained** converter that walks a DokuWiki data folder (the one that
contains your ``pages`` sub‑tree) and produces a parallel folder tree with
Markdown (*.md*) files and copied media assets that Wiki.js can import via the
*Administration → Imports → Markdown* wizard or by pointing a Git sync
repository to the generated directory.

Features
========
* Converts headings (``=`` to ``#``), bold, italic, internal links, images,
  lists, code blocks and tables that follow the most common DokuWiki syntax.
* Preserves the namespace hierarchy: ``foo:bar:baz`` becomes ``foo/bar/baz.md``.
* Copies media files from the specified ``data/media`` directory into an
  ``_media`` folder next to their referencing Markdown page and rewrites the
  links accordingly.
* Designed to run with **no external dependencies**, but transparently uses the
  *dokuwiki2markdown* PyPI package if you already have it – this gives better
  edge‑case coverage without changing the command line.

Usage
-----
```bash
python dokuwiki2wikijs.py /srv/dokuwiki/data/pages ./wikijs-import \
    --media-dir /srv/dokuwiki/data/media --verbose
```

Then in Wiki.js (v2.5+):
1. Log in as an administrator → *Import*.
2. Pick *Markdown Folder* as the source and select *wikijs-import*.
3. Review the preview and import.

The script never touches your source wiki; it only reads files.
"""
from __future__ import annotations

import argparse
import gzip
import json
import posixpath
import re
import shutil
import sys
import unicodedata
from pathlib import Path
from typing import Iterable, Tuple
from urllib.parse import quote

# ---------------------------------------------------------------------------
# Optional best‑effort import of a richer converter.
try:
    from dokuwiki2markdown import convert as dk2md  # type: ignore
except ImportError:  # pragma: no cover
    dk2md = None  # fall back to regex converter below


def debug(enabled: bool, *msg: object) -> None:
    """Cheap debug printer controlled by --verbose."""
    if enabled:
        print("[dokuwiki2wikijs]", *msg)


# ---------------------------------------------------------------------------
# Primitive regex‑based converter (good enough for most clean pages)
_HEADING_RE = re.compile(r"^[ \t]*(={2,6})\s*(.*?)\s*={2,}[ \t]*$", re.MULTILINE)
_BOLD_ITALIC_REPLACEMENTS: Tuple[Tuple[str, str], ...] = (
    (r"\*\*([^*]+)\*\*", r"**\1**"),  # bold stays bold but normalise spacing
    (r"//([^/\n]+)//", r"*\1*"),      # italic → *italic*
)
_MONOSPACE_RE = re.compile(r"''([^'\n]+)''")
_FOOTNOTE_RE = re.compile(r"\(\((?P<content>.*?)\)\)", re.S)
_LINK_RE = re.compile(r"\[\[(?P<target>[^]|]+)(?:\|(?P<label>[^]]*))?]]")
_IMAGE_RE = re.compile(r"{{(?P<target>[^}|]+)(?:\|(?P<alt>[^}]*))?}}")
_YOUTUBE_RE = re.compile(
    r"{{youtube>(?P<video_id>[A-Za-z0-9_-]{11})(?:\?[^}|]*)?(?:\|[^}]*)?}}",
    re.IGNORECASE,
)
_ROWSPAN_CELL_RE = re.compile(r"(?<=\|)[ \t]*:::[ \t]*(?=\|)")
_CODEBLOCK_RE = re.compile(r"<code(?: [^>]*)?>\n?(.*?)\n?</code>", re.S)
_NOWIKI_RE = re.compile(r"<nowiki>(.*?)</nowiki>", re.S)
_TABLE_HEADER_RE = re.compile(r"^\^(.*)\^(?:ML)?\r?\n?", re.M)
_MIXED_TABLE_RE = re.compile(r"^(?:\^[^\r\n]*\|[^\r\n]*\|[ \t]*\r?\n?)+", re.M)
_NSPAGES_RE = re.compile(r"<nspages\b(?P<arguments>[^>]*)>", re.I)
_LINEBREAK_RE = re.compile(r"\\\\[ \t]*(?=\r?$)", re.M)
_INLINE_LINEBREAK_RE = re.compile(r"\\\\[ \t]+")


def _expand_nspages(
    source: str,
    page_ns: str,
    page_titles: dict[str, str] | None,
) -> str:
    if page_titles is None:
        return source

    def replace(match: re.Match[str]) -> str:
        arguments = match.group("arguments").strip()
        namespace_match = re.match(r"(\S+)", arguments)
        if namespace_match and not namespace_match.group(1).startswith("-"):
            namespace = namespace_match.group(1).strip(":/").replace("/", ":")
        else:
            namespace = page_ns.rpartition(":")[0]

        excluded = set(re.findall(r"(?:^|\s)-exclude:([^\s]+)", arguments))
        children = []
        for page_id, title in page_titles.items():
            parent, _, name = page_id.rpartition(":")
            if parent == namespace and name not in excluded:
                children.append((page_id, title or name.replace("_", " ")))

        lines = []
        for page_id, title in sorted(children, key=lambda item: item[0].casefold()):
            label = title.replace("[", r"\[").replace("]", r"\]")
            path = _dokuwiki_id_to_path(page_id)
            lines.append(f"* [{label}](/{path})")
        return "\n".join(lines)

    return _NSPAGES_RE.sub(replace, source)


def _dk_to_md_regex(
    source: str,
    page_ns: str,
    available_media: set[str] | None = None,
    page_titles: dict[str, str] | None = None,
) -> str:
    """Very small DokuWiki → Markdown subset using regexes."""

    source = _INLINE_LINEBREAK_RE.sub("<br>", source)
    source = _LINEBREAK_RE.sub("<br>", source)

    def heading(m: re.Match[str]) -> str:  # noqa: D401
        level = len(m.group(1))
        return f"{'#' * level} {m.group(2)}"

    footnotes = []

    def footnote(match: re.Match[str]) -> str:
        footnotes.append(match.group("content"))
        return f"[^{len(footnotes)}]"

    txt = _FOOTNOTE_RE.sub(footnote, source)
    if footnotes:
        definitions = []
        for index, content in enumerate(footnotes, 1):
            indented_content = content.replace("\n", "\n    ")
            definitions.append(f"[^{index}]: {indented_content}")
        definitions_text = "\n".join(definitions)
        txt = f"{txt.rstrip()}\n\n{definitions_text}\n"

    txt = _expand_nspages(txt, page_ns, page_titles)
    txt = _HEADING_RE.sub(heading, txt)

    # Bold / italic replacements
    for pattern, repl in _BOLD_ITALIC_REPLACEMENTS:
        txt = re.sub(pattern, repl, txt)

    txt = _MONOSPACE_RE.sub(r"`\1`", txt)

    # Code blocks
    txt = _CODEBLOCK_RE.sub(lambda m: f"```\n{m.group(1).rstrip()}\n```", txt)
    txt = _NOWIKI_RE.sub(lambda m: f"```\n{m.group(1).rstrip()}\n```", txt)

    def youtube_embed(match: re.Match[str]) -> str:
        return (
            '<iframe width="560" height="315" '
            f'src="https://www.youtube-nocookie.com/embed/{match.group("video_id")}" '
            'allow="accelerometer; autoplay; clipboard-write; encrypted-media; '
            'gyroscope; picture-in-picture; web-share" allowfullscreen></iframe>'
        )

    txt = _YOUTUBE_RE.sub(youtube_embed, txt)

    # Images – rewrite to Markdown syntax and path
    txt = _IMAGE_RE.sub(
        lambda m: _replace_media(m, page_ns, available_media, embed=True),
        txt,
    )

    # Links
    txt = _LINK_RE.sub(lambda m: _replace_links(m, page_ns), txt)

    def mixed_table(match: re.Match[str]) -> str:
        rows = [
            [cell.strip() for cell in line.strip()[1:-1].split("|")]
            for line in match.group(0).splitlines()
        ]
        column_count = max(len(row) for row in rows)
        rows = [row + [""] * (column_count - len(row)) for row in rows]
        markdown_rows = [
            "| " + " | ".join(rows[0]) + " |",
            "| " + " | ".join("---" for _ in range(column_count)) + " |",
        ]
        for row in rows[1:]:
            if row[0] == ":::":
                row[0] = ""
            elif row[0]:
                row[0] = f"**{row[0]}**"
            markdown_rows.append("| " + " | ".join(row) + " |")
        result = "\n".join(markdown_rows)
        result += "\n" if match.group(0).endswith("\n") else ""
        if re.match(r"[ \t]*\r?\n[ \t]*\^", txt[match.end():]):
            result += "\n<!-- table boundary -->\n"
        return result

    txt = _MIXED_TABLE_RE.sub(mixed_table, txt)

    def table_header(match: re.Match[str]) -> str:
        cells = [cell.strip() for cell in match.group(1).split("^")]
        row = "| " + " | ".join(cells) + " |"
        separator = "| " + " | ".join("---" for _ in cells) + " |"
        return f"{row}\n{separator}\n"

    txt = _TABLE_HEADER_RE.sub(table_header, txt)
    txt = _ROWSPAN_CELL_RE.sub("  ", txt)

    return txt


def _replace_media(
    match: re.Match[str],
    page_ns: str,
    available_media: set[str] | None = None,
    embed: bool = False,
) -> str:
    target = match.group("target")
    alt = match.groupdict().get("alt") or ""
    query = target.partition("?")[2]
    link_only = "linkonly" in query.split("&")
    if re.match(r"^(?:https?:|data:|//)", target, re.IGNORECASE):
        md_path = target
        filename = posixpath.basename(target.split("?", 1)[0].strip())
    else:
        media_id = _resolve_media_id(target, page_ns, available_media)
        filename = posixpath.basename(media_id)
        page_path = _dokuwiki_id_to_path(page_ns, suffix=".md")
        media_path = posixpath.join("_media", media_id)
        md_path = quote(
            posixpath.relpath(media_path, start=posixpath.dirname(page_path) or "."),
            safe="/",
        )
    if embed and not link_only:
        if Path(target.split("?", 1)[0].strip()).suffix.lower() in {
            ".avif", ".bmp", ".gif", ".jpeg", ".jpg", ".png", ".svg", ".tif", ".tiff", ".webp",
        }:
            return f"![{alt}]({md_path})"
        return f"[{alt or filename}]({md_path})"
    return f"[{alt}]({md_path})"


def _replace_links(match: re.Match[str], page_ns: str) -> str:
    target = match.group("target")
    label = match.group("label") or target.lstrip(":")
    if re.match(r"^(?:https?:|mailto:|ftp:|//)", target, re.IGNORECASE):
        if target.lower().startswith("mailto:"):
            target = quote(target, safe=":@?=&%+.-_#")
        return f"[{label}]({target})"
    address, separator, query = target.partition("?")
    if re.fullmatch(r"[^@\s]+@[^@\s]+", address):
        mailto = "mailto:" + quote(address, safe="@.+-_")
        if separator:
            mailto += "?" + quote(query, safe="=&%+.-_#")
        return f"[{label}]({mailto})"
    page_id = target.lstrip(":")
    page_path = _dokuwiki_id_to_path(page_id)
    return f"[{label}](/{page_path})"


# ---------------------------------------------------------------------------
# Helpers

COLON = ":"
_WIKIJS_PATH_TRANSLATION = str.maketrans({"æ": "ae", "Æ": "Ae", "ø": "o", "Ø": "O"})


def _dokuwiki_id_to_path(doku_id: str, *, suffix: str = "", is_media: bool = False) -> str:
    """Convert ``foo:bar.baz`` → ``foo/bar-baz{suffix}`` for Wiki.js paths."""
    parts = []
    for part in doku_id.split(COLON):
        transliterated = unicodedata.normalize(
            "NFKD",
            part.translate(_WIKIJS_PATH_TRANSLATION),
        )
        normalized = "".join(
            character
            for character in transliterated
            if not unicodedata.combining(character)
        )
        parts.append(normalized.replace(".", "-"))
    return "/".join(parts) + suffix


def _media_id_candidates(target: str, page_id: str) -> list[str]:
    target = target.split("?", 1)[0].strip().replace("\\", "/")
    absolute = target.startswith(":") or target.startswith("/")
    media_parts = [part for part in re.split(r"[:/]", target.lstrip(":/")) if part]
    namespaces = [[]] if absolute else [page_id.split(COLON)[:-1], []]
    candidates = []

    for base in namespaces:
        parts = base.copy()
        for part in media_parts:
            if part == ".":
                continue
            if part == "..":
                if parts:
                    parts.pop()
                continue
            parts.append(part)
        candidate = "/".join(parts)
        if candidate not in candidates:
            candidates.append(candidate)

    return candidates


def _resolve_media_id(
    target: str,
    page_id: str,
    available_media: set[str] | None = None,
) -> str:
    """Resolve a DokuWiki media ID relative to its page namespace."""
    candidates = _media_id_candidates(target, page_id)
    if available_media:
        for candidate in candidates:
            if candidate in available_media:
                return candidate

        casefolded = {}
        ambiguous = set()
        for media_id in available_media:
            key = media_id.casefold()
            if key in casefolded:
                ambiguous.add(key)
            else:
                casefolded[key] = media_id
        for candidate in candidates:
            match = casefolded.get(candidate.casefold())
            if match and candidate.casefold() not in ambiguous:
                return match

    return candidates[0] if candidates else ""


def _iter_txt_files(root: Path) -> Iterable[Path]:
    for p in root.rglob("*.txt"):
        yield p


def _write_file(path: Path, content: str, force: bool = False) -> None:
    if path.exists() and not force:
        raise FileExistsError(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _load_change_logs(meta_dir: Path) -> dict[str, dict[int, dict[str, str | int]]]:
    changes = {}
    for path in sorted(meta_dir.rglob("*.changes")):
        for line in path.read_text(encoding="utf-8").splitlines():
            fields = line.split("\t")
            if len(fields) < 4:
                continue
            try:
                timestamp = int(fields[0])
            except ValueError:
                continue
            page_id = fields[3]
            changes.setdefault(page_id, {})[timestamp] = {
                "timestamp": timestamp,
                "type": fields[2],
                "author": fields[4] if len(fields) > 4 else "",
                "summary": fields[5] if len(fields) > 5 else "",
            }
    return changes


def _iter_attic_revisions(attic_dir: Path) -> Iterable[tuple[str, int, str]]:
    for path in sorted(attic_dir.rglob("*")):
        if not path.is_file():
            continue
        rel_path = path.relative_to(attic_dir).as_posix()
        match = re.fullmatch(r"(.+)\.(\d{10})\.txt(\.gz)?", rel_path)
        if not match:
            continue
        page_id = match.group(1).replace("/", COLON)
        timestamp = int(match.group(2))
        if match.group(3):
            with gzip.open(path, "rt", encoding="utf-8") as revision_file:
                content = revision_file.read()
        else:
            content = path.read_text(encoding="utf-8")
        yield page_id, timestamp, content


def _is_dokuwiki_system_page(page_id: str) -> bool:
    normalized_id = page_id.casefold()
    namespace, separator, _ = normalized_id.partition(COLON)
    return normalized_id in {"menu", "sidebar"} or (
        bool(separator) and namespace == "wiki"
    )


def _write_history(
    history_dir: Path,
    attic_dir: Path,
    meta_dir: Path,
    current_pages: dict[str, str],
    available_media: set[str],
    page_titles: dict[str, str],
    *,
    force: bool,
    verbose: bool,
) -> None:
    if history_dir.exists() and not force and any(history_dir.iterdir()):
        raise FileExistsError(history_dir)

    changes = _load_change_logs(meta_dir)
    revisions: dict[str, list[dict[str, object]]] = {}
    for page_id, timestamp, content in _iter_attic_revisions(attic_dir):
        if _is_dokuwiki_system_page(page_id):
            continue
        metadata = changes.get(page_id, {}).get(timestamp, {})
        revisions.setdefault(page_id, []).append({
            "timestamp": timestamp,
            "author": metadata.get("author", ""),
            "summary": metadata.get("summary", ""),
            "type": metadata.get("type", ""),
            "markdown": _dk_to_md_regex(content, page_id, available_media, page_titles),
            "current": False,
        })

    for page_id, markdown in current_pages.items():
        page_changes = changes.get(page_id, {})
        metadata = max(page_changes.values(), key=lambda change: change["timestamp"], default={})
        revisions.setdefault(page_id, []).append({
            "timestamp": metadata.get("timestamp"),
            "author": metadata.get("author", ""),
            "summary": metadata.get("summary", ""),
            "type": metadata.get("type", ""),
            "markdown": markdown,
            "current": True,
        })

    history_dir.mkdir(parents=True, exist_ok=True)
    manifest = []
    for page_id in sorted(revisions):
        page_versions = sorted(
            revisions[page_id],
            key=lambda version: (
                version["timestamp"] is None,
                version["timestamp"] or 0,
                version["current"],
            ),
        )
        page_path = Path(_dokuwiki_id_to_path(page_id))
        for index, version in enumerate(page_versions):
            timestamp = version["timestamp"]
            revision_name = f"{timestamp if timestamp is not None else 'unknown'}-{index:04d}.md"
            content_path = Path("revisions") / page_path / revision_name
            _write_file(
                history_dir / content_path,
                version["markdown"],
                force=force,
            )
            manifest.append({
                "page_id": page_id,
                "path": page_path.as_posix(),
                "timestamp": timestamp,
                "author": version["author"],
                "summary": version["summary"],
                "type": version["type"],
                "current": version["current"],
                "content_file": content_path.as_posix(),
            })

    manifest_path = history_dir / "manifest.jsonl"
    if manifest_path.exists() and not force:
        raise FileExistsError(manifest_path)
    manifest_path.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in manifest),
        encoding="utf-8",
    )
    debug(verbose, f"Wrote {len(manifest)} page revisions to {history_dir}")


# ---------------------------------------------------------------------------
# Main conversion driver

def convert_site(pages_dir: Path, output_dir: Path, *, media_dir: Path | None = None,
                 media_attic_dir: Path | None = None, force: bool = False,
                 verbose: bool = False, attic_dir: Path | None = None,
                 meta_dir: Path | None = None, history_dir: Path | None = None) -> None:
    """Convert a complete DokuWiki *pages* tree into Markdown."""

    if not pages_dir.is_dir():
        raise NotADirectoryError(pages_dir)
    if media_dir is not None and not media_dir.is_dir():
        raise NotADirectoryError(media_dir)
    if media_attic_dir is not None and not media_attic_dir.is_dir():
        raise NotADirectoryError(media_attic_dir)
    if attic_dir is not None and not attic_dir.is_dir():
        raise NotADirectoryError(attic_dir)
    if meta_dir is not None and not meta_dir.is_dir():
        raise NotADirectoryError(meta_dir)
    if attic_dir is None and (meta_dir is not None or history_dir is not None):
        raise ValueError("--meta-dir and --history-dir require --attic-dir")
    if attic_dir is not None:
        meta_dir = meta_dir or attic_dir.parent / "meta"
        if not meta_dir.is_dir():
            raise NotADirectoryError(meta_dir)
        history_dir = history_dir or output_dir.with_name(f"{output_dir.name}-history")

    page_titles = {}
    for txt_path in _iter_txt_files(pages_dir):
        rel_ns = txt_path.relative_to(pages_dir).with_suffix("")
        page_id = COLON.join(rel_ns.parts)
        if _is_dokuwiki_system_page(page_id):
            continue
        source = txt_path.read_text(encoding="utf-8")
        title_match = _HEADING_RE.search(source)
        page_titles[page_id] = (
            title_match.group(2).strip()
            if title_match
            else page_id.rsplit(COLON, 1)[-1].replace("_", " ")
        )

    available_media = set()
    if media_dir:
        available_media = _copy_media(
            media_dir,
            output_dir,
            media_attic_dir=media_attic_dir,
            force=force,
            verbose=verbose,
        )

    missing_media_count = 0
    current_pages = {}
    for txt_path in _iter_txt_files(pages_dir):
        rel_ns = txt_path.relative_to(pages_dir).with_suffix("")  # remove .txt
        page_id = COLON.join(rel_ns.parts)
        if _is_dokuwiki_system_page(page_id):
            continue
        md_rel_path = Path(_dokuwiki_id_to_path(page_id, suffix=".md"))
        md_abs_path = output_dir / md_rel_path

        debug(verbose, "Converting", page_id, "→", md_rel_path)

        src_text = txt_path.read_text(encoding="utf-8")
        if dk2md and not media_dir and not _NSPAGES_RE.search(src_text):
            md_text = dk2md(src_text, page_id)
        else:
            md_text = _dk_to_md_regex(
                src_text,
                page_id,
                available_media,
                page_titles,
            )
            if media_dir:
                for match in _IMAGE_RE.finditer(src_text):
                    target = match.group("target").strip()
                    if _YOUTUBE_RE.fullmatch(match.group(0)):
                        continue
                    if re.match(r"^(?:https?:|data:|//)", target, re.IGNORECASE):
                        continue
                    if _resolve_media_id(target, page_id, available_media) not in available_media:
                        missing_media_count += 1
        _write_file(md_abs_path, md_text, force=force)
        current_pages[page_id] = md_text

    if missing_media_count:
        print(
            f"Warning: {missing_media_count} local media reference(s) did not match files in the media directories.",
            file=sys.stderr,
        )

    if attic_dir and meta_dir and history_dir:
        _write_history(
            history_dir,
            attic_dir,
            meta_dir,
            current_pages,
            available_media,
            page_titles,
            force=force,
            verbose=verbose,
        )


# ---------------------------------------------------------------------------
# Media handling

def _copy_media(
    media_root: Path,
    dest_root: Path,
    *,
    media_attic_dir: Path | None,
    force: bool,
    verbose: bool,
) -> set[str]:
    debug(verbose, "Copying media…")
    media_ids = set()

    for media_path in media_root.rglob("*"):
        if media_path.is_file():
            media_id = media_path.relative_to(media_root).as_posix()
            media_ids.add(media_id)
            dest_path = dest_root / "_media" / media_id
            if dest_path.exists() and not force:
                continue
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(media_path, dest_path)
            debug(verbose, "  ↳", media_id)

    if media_attic_dir:
        archived_media = {}
        for archived_path in media_attic_dir.rglob("*"):
            if not archived_path.is_file():
                continue
            rel_path = archived_path.relative_to(media_attic_dir).as_posix()
            match = re.fullmatch(r"(.+)\.(\d{10})\.([^.]+)", rel_path)
            if not match:
                continue
            media_id = f"{match.group(1)}.{match.group(3)}"
            revision = int(match.group(2))
            if media_id not in archived_media or revision > archived_media[media_id][0]:
                archived_media[media_id] = (revision, archived_path)

        for media_id, (_, archived_path) in archived_media.items():
            if media_id in media_ids:
                continue
            dest_path = dest_root / "_media" / media_id
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(archived_path, dest_path)
            media_ids.add(media_id)
            debug(verbose, "  ↳ restored from attic:", media_id)

    return media_ids


# ---------------------------------------------------------------------------
# Entry point

def main() -> None:  # pragma: no cover
    ap = argparse.ArgumentParser(description="Convert DokuWiki syntax & filesystem to Markdown for Wiki.js import.")
    ap.add_argument("pages_dir", type=Path, help="Path to DokuWiki data/pages directory")
    ap.add_argument("output_dir", type=Path, help="Destination root for Markdown files")
    ap.add_argument("--media-dir", type=Path, dest="media_dir", help="Path to DokuWiki data/media directory")
    ap.add_argument("--media-attic-dir", type=Path, help="Path to DokuWiki data/media_attic directory")
    ap.add_argument("--attic-dir", type=Path, help="Path to DokuWiki data/attic; enables revision archive output")
    ap.add_argument("--meta-dir", type=Path, help="Path to DokuWiki data/meta (defaults beside attic-dir)")
    ap.add_argument("--history-dir", type=Path, help="Output directory for revision archive (defaults beside output_dir)")
    ap.add_argument("--force", action="store_true", help="Overwrite existing files in output")
    ap.add_argument("--verbose", action="store_true", help="Show converted pages & media")
    args = ap.parse_args()

    convert_site(args.pages_dir, args.output_dir, media_dir=args.media_dir,
                 media_attic_dir=args.media_attic_dir, force=args.force,
                 verbose=args.verbose, attic_dir=args.attic_dir,
                 meta_dir=args.meta_dir, history_dir=args.history_dir)


if __name__ == "__main__":
    main()
