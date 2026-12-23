import gzip
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main


class MediaLinkTests(unittest.TestCase):
    def test_dokuwiki_hard_breaks_become_html_breaks(self):
        markdown = main._dk_to_md_regex(
            "**First**\\\\ Next line\n"
            "End of line\\\\\n",
            "members:start",
        )

        self.assertEqual(
            markdown,
            "**First**<br>Next line\n"
            "End of line<br>\n",
        )

    def test_heading_with_unbalanced_closing_equals_does_not_keep_extra_marker(self):
        markdown = main._dk_to_md_regex("===== Noter ======\n", "equipment:ms40")

        self.assertEqual(markdown, "##### Noter\n")

    def test_heading_with_leading_space_is_converted(self):
        markdown = main._dk_to_md_regex(" ====== Leverandører ======\n", "equipment:suppliers")

        self.assertEqual(markdown, "###### Leverandører\n")

    def test_dot_in_page_id_is_replaced_for_wikijs_path(self):
        self.assertEqual(main._dokuwiki_id_to_path("manual:faq.v2"), "manual/faq-v2")

    def test_danish_page_id_is_transliterated_to_wikijs_path(self):
        self.assertEqual(
            main._dokuwiki_id_to_path("infrastruktur:Kameraovervågning"),
            "infrastruktur/Kameraovervagning",
        )
        self.assertEqual(
            main._dokuwiki_id_to_path("infrastruktur:Elektronikværksted"),
            "infrastruktur/Elektronikvaerksted",
        )
        self.assertEqual(
            main._dokuwiki_id_to_path("infrastruktur:Træværksted"),
            "infrastruktur/Traevaerksted",
        )
        self.assertEqual(
            main._dokuwiki_id_to_path("infrastruktur:Metalværksted"),
            "infrastruktur/Metalvaerksted",
        )

    def test_relative_media_id_is_resolved_from_page_namespace(self):
        markdown = main._dk_to_md_regex("{{diagram.png|Diagram}}", "manual:guide:start")

        self.assertEqual(markdown, "![Diagram](../../_media/manual/guide/diagram.png)")

    def test_absolute_media_id_is_resolved_from_root(self):
        markdown = main._dk_to_md_regex("{{:shared:diagram.png}}", "manual:guide:start")

        self.assertEqual(markdown, "![](../../_media/shared/diagram.png)")

    def test_parent_namespace_media_id_is_normalized(self):
        markdown = main._dk_to_md_regex(
            "{{..:shared:diagram.png}}",
            "manual:guide:start",
        )

        self.assertEqual(markdown, "![](../../_media/manual/shared/diagram.png)")

    def test_existing_root_media_is_used_when_relative_target_is_missing(self):
        media_id = main._resolve_media_id(
            "diagram.png",
            "manual:guide:start",
            {"diagram.png"},
        )

        self.assertEqual(media_id, "diagram.png")

    def test_unique_case_insensitive_media_match_uses_stored_case(self):
        media_id = main._resolve_media_id(
            "diagram.png",
            "start",
            {"Diagram.png"},
        )

        self.assertEqual(media_id, "Diagram.png")

    def test_media_size_query_is_not_used_as_a_filename(self):
        markdown = main._dk_to_md_regex("{{diagram.png?200x100}}", "start")

        self.assertEqual(markdown, "![](_media/diagram.png)")

    def test_dokuwiki_monospace_is_converted_to_inline_code(self):
        markdown = main._dk_to_md_regex("''drillpress.hal9k.dk''", "infrastruktur:it-services:drillpress")

        self.assertEqual(markdown, "`drillpress.hal9k.dk`")

    def test_dokuwiki_footnote_becomes_markdown_reference_and_definition(self):
        markdown = main._dk_to_md_regex(
            "This machine is dangerous((This is not an exaggeration. Search for "
            "\"lathe accident\")) if used carelessly.",
            "equipment:powertools:drejebaenk-royal",
        )

        self.assertEqual(
            markdown,
            "This machine is dangerous[^1] if used carelessly.\n\n"
            "[^1]: This is not an exaggeration. Search for \"lathe accident\"\n",
        )

    def test_absolute_image_with_empty_caption_and_size_is_converted(self):
        markdown = main._dk_to_md_regex(
            "{{ :infrastruktur:it-services:netvaerk:img_4173.jpg?450 |}}",
            "infrastruktur:it-services:netvaerk:krydsfelt",
            {"infrastruktur/it-services/netvaerk/img_4173.jpg"},
        )

        self.assertEqual(
            markdown,
            "![](../../../_media/infrastruktur/it-services/netvaerk/img_4173.jpg)",
        )

    def test_pdf_attachment_is_converted_to_a_link(self):
        markdown = main._dk_to_md_regex(
            "{{ :equipment:powertools:tegninger.pdf |}}",
            "equipment:powertools:huvema",
            {"equipment/powertools/tegninger.pdf"},
        )

        self.assertEqual(
            markdown,
            "[tegninger.pdf](../../_media/equipment/powertools/tegninger.pdf)",
        )

    def test_linkonly_svg_attachment_is_converted_to_a_link(self):
        markdown = main._dk_to_md_regex(
            "{{:equipment:lasersaur:hal9k-logo-10mm.svg?linkonly|Hal9k logo, 10 mm bredt}}",
            "equipment:lasersaur:artwork",
            {"equipment/lasersaur/hal9k-logo-10mm.svg"},
        )

        self.assertEqual(
            markdown,
            "[Hal9k logo, 10 mm bredt](../../_media/equipment/lasersaur/hal9k-logo-10mm.svg)",
        )

    def test_external_image_urls_are_preserved(self):
        markdown = main._dk_to_md_regex("{{https://example.com/image.png|Remote}}", "start")

        self.assertEqual(markdown, "![Remote](https://example.com/image.png)")

    def test_dokuwiki_youtube_embed_becomes_a_wikijs_iframe(self):
        markdown = main._dk_to_md_regex(
            "{{youtube>dIbbmMW248U?}}",
            "koekken:kaffemaskine",
        )

        self.assertEqual(
            markdown,
            '<iframe width="560" height="315" '
            'src="https://www.youtube-nocookie.com/embed/dIbbmMW248U" '
            'allow="accelerometer; autoplay; clipboard-write; encrypted-media; '
            'gyroscope; picture-in-picture; web-share" allowfullscreen></iframe>',
        )

    def test_external_links_are_preserved(self):
        markdown = main._dk_to_md_regex(
            "[[http://www.skalborgpizza.dk/|Skalborg pizza]]\n"
            "[[http://sommerhack.dk|website]]\n"
            "[[https://carlsjr.dk/|Carl's Jr.]]",
            "pizza",
        )

        self.assertEqual(
            markdown,
            "[Skalborg pizza](http://www.skalborgpizza.dk/)\n"
            "[website](http://sommerhack.dk)\n"
            "[Carl's Jr.](https://carlsjr.dk/)",
        )

    def test_unlabeled_external_link_keeps_existing_text_spacing(self):
        markdown = main._dk_to_md_regex(
            "Coelostat [[http://example.com/coelostat]]",
            "members:mh",
        )

        self.assertEqual(
            markdown,
            "Coelostat [http://example.com/coelostat](http://example.com/coelostat)",
        )

    def test_internal_links_use_absolute_wikijs_paths_without_markdown_suffix(self):
        markdown = main._dk_to_md_regex(
            "[[infrastruktur:it-services:slack|Slack]]",
            "membership:start",
        )

        self.assertEqual(markdown, "[Slack](/infrastruktur/it-services/slack)")

    def test_danish_internal_link_uses_transliterated_path(self):
        markdown = main._dk_to_md_regex(
            "[[infrastruktur:Kameraovervågning|]]",
            "infrastruktur:infrastruktur",
        )

        self.assertEqual(
            markdown,
            "[infrastruktur:Kameraovervågning](/infrastruktur/Kameraovervagning)",
        )

    def test_unlabeled_absolute_internal_link_omits_leading_colon_from_label(self):
        markdown = main._dk_to_md_regex(
            "[[:equipment:powertools/baandpudser]]",
            "infrastruktur:traevaerksted",
        )

        self.assertEqual(
            markdown,
            "[equipment:powertools/baandpudser](/equipment/powertools/baandpudser)",
        )

    def test_internal_link_with_empty_label_is_converted(self):
        markdown = main._dk_to_md_regex("[[members:start|]]", "membership:start")

        self.assertEqual(markdown, "[members:start](/members/start)")

    def test_bare_email_link_becomes_url_encoded_mailto_link(self):
        markdown = main._dk_to_md_regex(
            "[[sommerhack@lists.hal9k.dk?subject=Wikibruger skriveadgang|Sommerhack-crewet]]",
            "sommerhack:frivillige",
        )

        self.assertEqual(
            markdown,
            "[Sommerhack-crewet](mailto:sommerhack@lists.hal9k.dk?subject=Wikibruger%20skriveadgang)",
        )

    def test_mailto_links_with_spaces_are_encoded(self):
        markdown = main._dk_to_md_regex(
            "[[mailto:someone@example.com?subject=Please help|Email]]",
            "start",
        )

        self.assertEqual(
            markdown,
            "[Email](mailto:someone@example.com?subject=Please%20help)",
        )

    def test_dokuwiki_table_header_gets_markdown_separator(self):
        markdown = main._dk_to_md_regex(
            "^ Navn ^ Kommentar ^\n| Pizzaland | Ostekant |",
            "pizza",
        )

        self.assertEqual(
            markdown,
            "| Navn | Kommentar |\n| --- | --- |\n| Pizzaland | Ostekant |",
        )

    def test_dokuwiki_table_header_with_trailing_ml_gets_markdown_separator(self):
        markdown = main._dk_to_md_regex(
            "^ Hostname ^ IPv4 ^ MAC address ^ML\n| router | 10.0.0.1 | aa:bb:cc |",
            "network",
        )

        self.assertEqual(
            markdown,
            "| Hostname | IPv4 | MAC address |\n"
            "| --- | --- | --- |\n"
            "| router | 10.0.0.1 | aa:bb:cc |",
        )

    def test_dokuwiki_mixed_header_rows_become_a_markdown_table(self):
        markdown = main._dk_to_md_regex(
            "^ QR-ID | HQR133 |\n"
            "^ Navn | JET Oscillerende Spindelpudser JBOS-5 |\n"
            "^ Sikkerhed | Høreværn, sikkerhedsbriller |\n",
            "equipment:spindelpudser",
        )

        self.assertEqual(
            markdown,
            "| QR-ID | HQR133 |\n"
            "| --- | --- |\n"
            "| **Navn** | JET Oscillerende Spindelpudser JBOS-5 |\n"
            "| **Sikkerhed** | Høreværn, sikkerhedsbriller |\n",
        )

    def test_dokuwiki_table_rowspan_continuations_leave_the_cell_blank(self):
        markdown = main._dk_to_md_regex(
            "^ Specifikationer | Battery capacity: 5000 mAh |\n"
            "^ ::: | Voltage: 4.2 V |\n"
            "^ ::: | Welding current: 6-800 A |\n",
            "equipment:autospotwelder",
        )

        self.assertEqual(
            markdown,
            "| Specifikationer | Battery capacity: 5000 mAh |\n"
            "| --- | --- |\n"
            "|  | Voltage: 4.2 V |\n"
            "|  | Welding current: 6-800 A |\n",
        )

    def test_pipe_table_rowspan_continuations_leave_the_cell_blank(self):
        markdown = main._dk_to_md_regex(
            "^ Materiale ^ Tykkelse ^ Indstilling ^\n"
            "| Acryl | 2 mm | 1200/100% |\n"
            "| ::: | 3 mm | 1000/100% |",
            "equipment:lasersaur:materials",
        )

        self.assertEqual(
            markdown,
            "| Materiale | Tykkelse | Indstilling |\n"
            "| --- | --- | --- |\n"
            "| Acryl | 2 mm | 1200/100% |\n"
            "|  | 3 mm | 1000/100% |",
        )

    def test_separate_dokuwiki_tables_keep_a_markdown_boundary(self):
        markdown = main._dk_to_md_regex(
            "^ QR-ID | HQR1 |\n"
            "^ Name | First tool |\n\n"
            "^ QR-ID | HQR2 |\n"
            "^ Name | Second tool |\n\n"
            "^ QR-ID | HQR3 |\n"
            "^ Name | Third tool |\n",
            "equipment:thorlabs",
        )

        self.assertEqual(markdown.count("| --- | --- |"), 3)
        self.assertEqual(markdown.count("<!-- table boundary -->"), 2)

    def test_nspages_expands_namespace_pages_using_titles_and_exclusions(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            pages = root / "pages"
            output = root / "output"
            fixtures = {
                "planning/start.txt": (
                    "====== Planning ======\n\n"
                    "<nspages planning:meetings -exclude:start -textPages=\"\">\n\n"
                    "<nspages -exclude:start -textPages=\"\">\n"
                ),
                "planning/meetings/start.txt": "====== Meetings ======\n",
                "planning/meetings/2024-01-01.txt": "====== January meeting ======\n",
                "planning/meetings/board/start.txt": "====== Board meetings ======\n",
                "planning/meetings/board/2024-02-01.txt": "====== Board meeting ======\n",
                "planning/idea.txt": "====== Project idea ======\n",
            }
            for name, content in fixtures.items():
                path = pages / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")

            with patch.object(main, "dk2md", None):
                main.convert_site(pages, output)

            markdown = (output / "planning" / "start.md").read_text(encoding="utf-8")

        self.assertNotIn("<nspages", markdown)
        self.assertIn("[January meeting](/planning/meetings/2024-01-01)", markdown)
        self.assertIn("[Project idea](/planning/idea)", markdown)
        self.assertNotIn("[Meetings](/planning/meetings/start)", markdown)
        self.assertNotIn("[Board meeting]", markdown)

    def test_dokuwiki_system_pages_are_not_converted_or_exported_to_history(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            pages = root / "data" / "pages"
            attic = root / "data" / "attic"
            meta = root / "data" / "meta"
            output = root / "markdown"
            history = root / "history"
            wiki_page = pages / "wiki" / "syntax.txt"
            start_page = pages / "start.txt"
            menu_page = pages / "menu.txt"
            sidebar_page = pages / "sidebar.txt"
            archived_system_pages = [
                attic / "wiki" / "syntax.1700000000.txt.gz",
                attic / "menu.1700000001.txt.gz",
                attic / "sidebar.1700000002.txt.gz",
            ]
            wiki_page.parent.mkdir(parents=True)
            start_page.parent.mkdir(parents=True, exist_ok=True)
            for path in archived_system_pages:
                path.parent.mkdir(parents=True, exist_ok=True)
            meta.mkdir(parents=True)
            wiki_page.write_text("====== DokuWiki syntax ======\n", encoding="utf-8")
            start_page.write_text(
                "<nspages wiki>\n\n<nspages>\n",
                encoding="utf-8",
            )
            menu_page.write_text("====== Menu ======\n", encoding="utf-8")
            sidebar_page.write_text("====== Sidebar ======\n", encoding="utf-8")
            for path in archived_system_pages:
                with gzip.open(path, "wt", encoding="utf-8") as revision:
                    revision.write("Archived DokuWiki system page")

            with patch.object(main, "dk2md", None):
                main.convert_site(
                    pages,
                    output,
                    attic_dir=attic,
                    meta_dir=meta,
                    history_dir=history,
                )

            self.assertFalse((output / "wiki" / "syntax.md").exists())
            self.assertFalse((output / "menu.md").exists())
            self.assertFalse((output / "sidebar.md").exists())
            start_markdown = (output / "start.md").read_text(encoding="utf-8")
            self.assertNotIn("[DokuWiki syntax]", start_markdown)
            self.assertNotIn("[Menu]", start_markdown)
            self.assertNotIn("[Sidebar]", start_markdown)
            records = [
                json.loads(line)
                for line in (history / "manifest.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual([record["page_id"] for record in records], ["start"])

    def test_converted_media_link_resolves_to_copied_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            pages = root / "pages"
            media = root / "media"
            output = root / "output"
            page = pages / "manual" / "guide" / "start.txt"
            media_file = media / "manual" / "guide" / "diagram.png"
            page.parent.mkdir(parents=True)
            media_file.parent.mkdir(parents=True)
            page.write_text("{{diagram.png}}", encoding="utf-8")
            media_file.write_bytes(b"image")

            with patch.object(main, "dk2md", None):
                main.convert_site(pages, output, media_dir=media)

            markdown = (output / "manual" / "guide" / "start.md").read_text(encoding="utf-8")
            self.assertIn("../../_media/manual/guide/diagram.png", markdown)
            self.assertTrue((output / "_media" / "manual" / "guide" / "diagram.png").is_file())

    def test_media_referenced_from_page_is_restored_from_latest_attic_revision(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            pages = root / "pages"
            media = root / "media"
            attic = root / "media_attic"
            output = root / "output"
            page = pages / "manual" / "start.txt"
            old_revision = attic / "manual" / "diagram.1700000000.png"
            latest_revision = attic / "manual" / "diagram.1800000000.png"
            page.parent.mkdir(parents=True)
            old_revision.parent.mkdir(parents=True)
            media.mkdir()
            page.write_text("{{diagram.png}}", encoding="utf-8")
            old_revision.write_bytes(b"old")
            latest_revision.write_bytes(b"latest")

            with patch.object(main, "dk2md", None):
                main.convert_site(
                    pages,
                    output,
                    media_dir=media,
                    media_attic_dir=attic,
                )

            markdown = (output / "manual" / "start.md").read_text(encoding="utf-8")
            restored_media = output / "_media" / "manual" / "diagram.png"
            self.assertIn("../_media/manual/diagram.png", markdown)
            self.assertEqual(restored_media.read_bytes(), b"latest")

    def test_missing_local_media_is_reported_but_external_urls_are_not(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            pages = root / "pages"
            media = root / "media"
            output = root / "output"
            page = pages / "start.txt"
            page.parent.mkdir(parents=True)
            media.mkdir()
            page.write_text(
                "{{missing.png}} {{https://example.com/image.png}} "
                "{{youtube>dIbbmMW248U?}}",
                encoding="utf-8",
            )
            stderr = io.StringIO()

            with patch.object(main, "dk2md", None), contextlib.redirect_stderr(stderr):
                main.convert_site(pages, output, media_dir=media)

            self.assertIn("Warning: 1 local media reference", stderr.getvalue())

    def test_history_sidecar_keeps_revisions_and_change_metadata(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            pages = root / "data" / "pages"
            attic = root / "data" / "attic"
            meta = root / "data" / "meta"
            output = root / "markdown"
            history = root / "history"
            current_page = pages / "manual" / "start.txt"
            archived_revision = attic / "manual" / "start.1700000000.txt.gz"
            changes = meta / "manual" / "start.changes"
            current_page.parent.mkdir(parents=True)
            archived_revision.parent.mkdir(parents=True)
            changes.parent.mkdir(parents=True)
            current_page.write_text("Current page", encoding="utf-8")
            with gzip.open(archived_revision, "wt", encoding="utf-8") as revision:
                revision.write("Old revision")
            changes.write_text(
                "1700000000\t127.0.0.1\tE\tmanual:start\talice\told edit\t\t10\n"
                "1700000100\t127.0.0.1\tE\tmanual:start\tbob\tcurrent edit\t\t5\n",
                encoding="utf-8",
            )

            with patch.object(main, "dk2md", None):
                main.convert_site(
                    pages,
                    output,
                    attic_dir=attic,
                    meta_dir=meta,
                    history_dir=history,
                )

            records = [
                json.loads(line)
                for line in (history / "manifest.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual([record["timestamp"] for record in records], [1700000000, 1700000100])
            self.assertEqual([record["author"] for record in records], ["alice", "bob"])
            self.assertEqual([record["current"] for record in records], [False, True])
            archived_markdown = history / records[0]["content_file"]
            current_markdown = history / records[1]["content_file"]
            self.assertEqual(archived_markdown.read_text(encoding="utf-8"), "Old revision")
            self.assertEqual(current_markdown.read_text(encoding="utf-8"), "Current page")


if __name__ == "__main__":
    unittest.main()
