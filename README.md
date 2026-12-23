# DokuWiki to Wiki.js Converter

A Python script that converts DokuWiki pages and media into Markdown files compatible with Wiki.js. This script preserves the namespace structure, links, images, and text formatting, making it easy to import content into Wiki.js.

## Features

- **Converts DokuWiki pages** into Markdown format, with the proper headings, links, images, code blocks, bold/italic formatting, and tables.
- **Converts DokuWiki YouTube embeds** into Wiki.js iframes; target pages must grant the importer `write:scripts` permission for the embeds to render.
- **Preserves the DokuWiki namespace** hierarchy, converting `foo:bar:baz` into `foo/bar/baz.md`.
- **Skips DokuWiki's built-in pages** (`wiki:` namespace, root `menu`, and root `sidebar`) during page and revision conversion.
- **Copies media files** from DokuWiki’s `data/media` directory into a top-level `_media` folder and rewrites references relative to each Markdown page.
- **Maps media into Wiki.js-safe asset folders** that follow the source namespaces, with alphanumeric-hyphen folder names.
- **Exports page revisions** and their DokuWiki author, timestamp, and summary to a history sidecar.
- **Imports pages, media, and revisions** through the Wiki.js 3 REST API.
- **Configures page read access** from a path-to-group dictionary.
- **No external dependencies** required. If `dokuwiki2markdown` is installed, it is used when media copying is disabled; media imports use the built-in converter to rewrite image paths.

## Installation

You can use these scripts without any installation steps, as long as you have Python 3.10+ installed.

1. Clone the repository:
   ```bash
   git clone https://github.com/7go7/dokuwiki2wikijs.git
   cd <REPO>
   ```

2. (Optional) Install `dokuwiki2markdown` for enhanced conversions:

   ```bash
   pip install dokuwiki2markdown
   ```

## Usage

Run the script as follows:

```bash
python dokuwiki2wikijs.py /path/to/dokuwiki/data/pages /path/to/output/folder --media-dir /path/to/dokuwiki/data/media --verbose
```

To restore a referenced file that is no longer in `data/media`, also provide the media attic:

```bash
python dokuwiki2wikijs.py /path/to/dokuwiki/data/pages /path/to/output/folder \
    --media-dir /path/to/dokuwiki/data/media \
    --media-attic-dir /path/to/dokuwiki/data/media_attic
```

### Arguments:

* `pages_dir`: Path to the `data/pages` directory of your DokuWiki installation.
* `output_dir`: Path to the output directory where Markdown files will be stored.
* `--media-dir`: Path to the `data/media` directory for copying media files (optional).
* `--media-attic-dir`: Path to `data/media_attic`; the newest archived revision is restored only when the current media file is missing (optional).
* `--force`: Overwrite existing files in the output directory.
* `--verbose`: Show detailed output of the conversion process.

## Convert and Import to Wiki.js 3

Convert pages, media, and the revision sidecar from a DokuWiki `data` directory:

```bash
python main.py /path/to/data/pages ./wikijs-import \
    --media-dir /path/to/data/media \
    --media-attic-dir /path/to/data/media_attic \
    --attic-dir /path/to/data/attic \
    --meta-dir /path/to/data/meta \
    --history-dir ./wikijs-import-history
```

Check the generated files without contacting Wiki.js:

```bash
python import_wikijs.py ./wikijs-import ./wikijs-import-history --dry-run
```

The `PAGE_ACCESS_GROUPS` dictionary in `import_wikijs.py` maps Wiki.js path prefixes to the groups allowed to read those subtrees. It defaults to `{"sommerhack": "Sommerhack"}`. For each configured path, the importer denies page reading to other groups and grants it to the named group, scoped to the target site and locale.

The importer needs two credentials because Wiki.js requires a logged-in user for asset uploads, while group-rule updates require group-management permissions:

```bash
export WIKIJS_TOKEN='your-personal-access-token'
export WIKIJS_ACCESS_TOKEN='your-system-api-key'
python import_wikijs.py ./wikijs-import ./wikijs-import-history \
    --url https://wiki.example.com \
    --site-id 00000000-0000-0000-0000-000000000000 \
    --locale en
```

The personal access token (`WIKIJS_TOKEN`, or `--token-env`) needs page and asset write scopes for import, plus page read access for listing and resuming. The system API key (`WIKIJS_ACCESS_TOKEN`, or `--access-token-env`) is used only to update group rules; its assigned groups must grant `manage:groups` or `write:groups`. API keys cannot upload assets, and personal access token scopes do not include group management. The key inherits permissions from its assigned groups; the administrator who creates it does not automatically grant permissions to the key.

The importer writes a rollback manifest to `./wikijs-import-history/wikijs-import-<site-id>.jsonl` by default. Keep it with the export, and pass the same `--manifest` path when resuming an interrupted import.

The importer uploads assets and creates each page from its oldest revision, then updates it through the remaining non-empty revisions, including revisions whose content is identical. Wiki.js records the authenticated importer as the native revision author and uses the import time; the original DokuWiki author, timestamp, and summary are included in each change reason and retained exactly in the sidecar. Wiki.js 3 does not expose API fields to set native revision authors or timestamps.

If an import is interrupted, rerun with `--resume`. It continues only when the current Wiki.js page content and history length match the import. After page updates, the importer queues a final render for each page; Wiki.js rendering runs asynchronously and requires its browser-rendering support to be available.

### Roll Back an Import

The rollback command is a dry run unless `--apply` is supplied. It checks the manifest's site and URL, then deletes only the recorded page and asset IDs. Page deletion moves pages to the recycle bin; asset deletion removes the asset from storage. It does not change other Wiki.js configuration or purge the recycle bin.

```bash
MANIFEST=./wikijs-import-history/wikijs-import-00000000-0000-0000-0000-000000000000.jsonl
python rollback_wikijs.py "$MANIFEST" \
    --url https://wiki.example.com \
    --site-id 00000000-0000-0000-0000-000000000000
```

Review the listed IDs and paths, then add `--apply` to perform the rollback. The token must also be allowed to delete pages and manage assets. Rollback does not revert group access rules applied by the importer. Keep a backup of the Wiki.js database and asset storage as a recovery precaution. A new import after rollback needs a new manifest path; rollback records make the old manifest non-resumable.

## License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## Contributions

Feel free to fork the repo, submit issues, or send pull requests! All contributions are welcome.
