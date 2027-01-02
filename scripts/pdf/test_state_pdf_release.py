#!/usr/bin/env python3
"""Focused regression tests for the public state-report release contract."""
from __future__ import annotations

import re
import json
import hashlib
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from generate_state_pdf import (
    ACTOR_PAGE_BUDGET_FIRST,
    ACTOR_PAGE_BUDGET_REST,
    _court_actor_card_weight,
    _paginate_court_actors,
    build_template_context,
    cover_image_for,
    state_input_hash,
    _paginate_measured_actors,
)
from actor_slides import _download, _match_actor, _attach_slide, _merge_manifests, _slide_count_matches
from actor_cover_renderer import _cover_html
import verify_state_pdf_release as release
from verify_state_pdf_release import _actor_heading_present, _cover_failures, _fragment_present


def _row(location: str, created_at: str) -> list:
    row = [""] * 32
    row[1] = location
    row[17] = 2
    row[31] = created_at
    return row


def _actor(name: str, comments: list[str]) -> dict:
    return {
        "name": name,
        "role": "Judge",
        "court_or_county": "Example County",
        "count": 3,
        "submission_count": 3,
        "comments": [
            {"note": note, "court_or_county": "Example County"}
            for note in comments
        ],
        "complaint_packet_url": "https://my.standwithmeg.com/reports/actors/example/complaint-packet",
        "complaint_agency_name": None,
    }


def _normalized(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


class StatePdfReleaseTests(unittest.TestCase):
    def test_missing_deck_still_queues_a_named_slide(self) -> None:
        actor = _attach_slide(_actor("New Actor", []), "KS", [], state_total=297)
        self.assertIn("_cover_pending", actor)
        self.assertIsNone(actor["_cover_pending"]["portrait"])
        self.assertEqual(actor["_cover_pending"]["state_total"], 297)

    def test_cover_count_check_follows_the_actual_website_renderer(self) -> None:
        spec = {"actor": {"public_family_count": 4, "actor_report_count": 5}}
        self.assertTrue(_slide_count_matches(spec, 4))
        self.assertFalse(_slide_count_matches(spec, 5))

    def test_rebuilt_cover_has_current_name_title_and_submissions_without_a_photo(self) -> None:
        actor = {**_actor("New Actor", []), "submission_count": 5, "count": 3}
        html = _cover_html(actor, "KS", {"state_total": 297}, None)
        self.assertIn('NEW<br><span class="gold">ACTOR</span>', html)
        self.assertIn('class="f1-role">Judge', html)
        self.assertIn('<b>5</b>', html)
        self.assertIn('submissions naming this person', html)
        self.assertIn('Photo not available', html)
        self.assertNotIn('{{ACTOR.IMAGE_URL}}', html)

    def test_cover_preserves_matched_online_name_and_title_with_new_count(self) -> None:
        actor = {**_actor("Allison Hibler", []), "name_aliases": ["Allison Maxwell Hibler"], "submission_count": 5}
        pending = {"spec": {"actor": {"display_name": "Allison Maxwell Hibler", "first_name": "Allison Maxwell",
                                       "last_name": "Hibler", "role": "Attorney", "public_family_count": 4}}}
        html = _cover_html(actor, "KS", pending, None)
        self.assertIn('ALLISON MAXWELL<br>', html)
        self.assertIn('class="f1-role">Attorney', html)
        self.assertIn('<b>5</b>', html)

    def test_cover_cannot_borrow_an_unmatched_persons_name_or_title(self) -> None:
        html = _cover_html(_actor("Example Actor", []), "KS",
                           {"spec": {"actor": {"display_name": "Different Person", "role": "Attorney"}}}, None)
        self.assertIn('class="f1-role">Judge', html)
        self.assertNotIn('DIFFERENT', html)

    def test_shared_cover_works_outside_kansas_and_uses_the_website_role_fallback(self) -> None:
        for state, state_name in [("FL", "FLORIDA"), ("OH", "OHIO"), ("Canada", "CANADA")]:
            html = _cover_html({**_actor("Example Actor", []), "role": "Other"}, state, {}, None)
            self.assertIn(state_name, html)
            self.assertIn('class="f1-role">Public court actor', html)

    def test_actor_heading_count_gate_rejects_a_stale_total(self) -> None:
        text = "Dan Livingston\nREUNIFICATION THERAPIST · JOCO · 4 SUBMISSIONS\nFamily report."
        self.assertTrue(_actor_heading_present("Dan Livingston", text))
        self.assertTrue(_actor_heading_present("Dan Livingston", text, 4))
        self.assertFalse(_actor_heading_present("Dan Livingston", text, 5))
        self.assertFalse(_actor_heading_present("Dan Livingston", text + "\nThe slide says 5 submissions.", 5))
        self.assertFalse(_actor_heading_present("Dan Livingston", text.replace("4 SUBMISSIONS", "14 SUBMISSIONS"), 4))

    def test_actor_count_gate_tolerates_pdf_glyph_spacing_inside_name(self) -> None:
        text = "Joann M. Woltm an\nJUDGE · JOHNSON · 3 SUBMISSIONS"
        self.assertTrue(_actor_heading_present("Joann M. Woltman", text, 3))
        self.assertFalse(_actor_heading_present("Joann M. Woltman", text, 4))

    def test_measured_layout_keeps_all_comments_on_one_page_when_they_fit(self) -> None:
        actor = {**_actor("Example Actor", ["Family experience. " * 20 for _ in range(8)]),
                 "artwork_uri": "data:image/jpeg;base64,TEST"}
        self.assertGreater(_court_actor_card_weight(actor), 2800)
        def measure(card):
            return 200 + sum(len(c["note"]) for c in card["comments"]) / 10
        pages = _paginate_measured_actors([actor], measure, 700, 800)
        self.assertEqual(len(pages), 1)
        self.assertEqual(len(pages[0][0]["comments"]), 8)
        self.assertEqual(pages[0][0]["continuation_total"], 1)

    def test_measured_layout_moves_whole_actor_instead_of_splitting_at_page_end(self) -> None:
        actors = [_actor("First Actor", ["First comment"]), _actor("Second Actor", ["Second comment"])]
        pages = _paginate_measured_actors(actors, lambda actor: 400, 700, 800)
        self.assertEqual([[a["name"] for a in page] for page in pages], [["First Actor"], ["Second Actor"]])
        self.assertTrue(all(a["continuation_total"] == 1 for page in pages for a in page))

    def test_statistics_lead_with_or_without_actors(self) -> None:
        for actors in ([], [_actor("Example Actor", ["Family report."]) ]):
            ctx = build_template_context("KS", [_row("KS", "2026-11-18")], actors, registry_total=6603,
                                         rebuilt_at=datetime(2026, 11, 18, tzinfo=timezone.utc))
            self.assertEqual([ctx[key] for key in ("glance_page_number", "financial_page_number", "who_page_number")], [2, 3, 4])
            self.assertEqual(ctx["actor_start_page"], 5 if actors else None)
            self.assertEqual(ctx["registry_total"], 6603)
            self.assertEqual(ctx["report_date"], "November 18, 2026")

    def test_artwork_pagination_preserves_long_comments_within_budget(self) -> None:
        actor = {**_actor("Photo Actor", ["Family report detail. " * 200]), "artwork_uri": "data:image/jpeg;base64,TEST"}
        pages = _paginate_court_actors([actor])
        for page in pages:
            self.assertLessEqual(sum(_court_actor_card_weight(fragment) for fragment in page), ACTOR_PAGE_BUDGET_FIRST)
        notes = [c["note"] for page in pages for fragment in page for c in fragment["comments"]]
        self.assertEqual(_normalized(" ".join(notes)), _normalized(actor["comments"][0]["note"]))

    def test_rebuilt_cover_uses_render_input_but_still_checks_content(self) -> None:
        actor = {**_actor("Example Actor", []), "artwork_source": "rebuilt",
                 "cover_html_sha256": "html", "artwork_sha256": "first"}
        def digest(**changes):
            return state_input_hash("KS", [], [{**actor, **changes}], "v1", "supabase")
        self.assertEqual(digest(), digest(artwork_sha256="repainted"))
        self.assertNotEqual(digest(), digest(cover_html_sha256="changed"))
        self.assertNotEqual(digest(), digest(artwork_photo_sha256="new"))
        self.assertNotEqual(digest(), digest(submission_count=4))
        self.assertNotEqual(digest(), digest(comments=[{"note": "Revised"}]))
        self.assertNotEqual(digest(artwork_source="published"),
                            digest(artwork_source="published", artwork_sha256="different"))

    def test_artwork_changes_invalidate_cache_without_local_file_paths(self) -> None:
        actor = _actor("Example Actor", [])
        old = state_input_hash("KS", [], [{**actor, "artwork_sha256": "old"}], "v1", "supabase")
        new = state_input_hash("KS", [], [{**actor, "artwork_sha256": "new"}], "v1", "supabase")
        self.assertNotEqual(old, new)

    def test_slide_matches_existing_bucket_alias_but_not_another_state(self) -> None:
        entry = {"state_abbr": "KS", "slug": "bud_dale", "display_name": 'Milfred "Bud" Dale', "actor_bucket_key": "bud dale|KS"}
        self.assertEqual(_match_actor({"name": "Bud Dale"}, "KS", [entry]), entry)
        self.assertIsNone(_match_actor({"name": "Bud Dale"}, "MO", [entry]))
        self.assertIsNone(_match_actor({"name": "Bud Daly"}, "KS", [entry]))

    def test_retired_slide_queues_full_cover_with_approved_portrait(self) -> None:
        from urllib.error import HTTPError
        entry = {"state_abbr": "KS", "slug": "example_actor", "display_name": "Example Actor", "photo_url": "/court-actors/ks/example_actor/image_1080.png"}
        with patch("actor_slides._download", side_effect=[(b"photo", "image/png"), HTTPError("url", 410, "Gone", {}, None)]):
            actor = _attach_slide({"name": "Example Actor"}, "KS", [entry])
        self.assertIn("_cover_pending", actor)
        self.assertTrue(actor["_cover_pending"]["portrait_url"].endswith("/example_actor/image_1080.png"))

    def test_archive_photo_is_not_hidden_by_current_manifest_null(self) -> None:
        current = {"state_abbr": "KS", "slug": "example_actor", "photo_url": None, "family_count": 4}
        archived = {**current, "photo_url": "/court-actors/ks/example_actor/image_1080.png", "family_count": 3}
        merged = _merge_manifests([current], [archived])
        self.assertEqual(merged, [{**current, "photo_url": archived["photo_url"], "_manifest_priority": 0}])
        self.assertIsNone(current["photo_url"])

    def _attach_with_photo_evidence(self, photo, timestamps=(100, 100)):
        entry = {"state_abbr": "KS", "slug": "example_actor", "display_name": "Example Actor",
                 "photo_url": "/court-actors/ks/example_actor/image_1080.png"}
        assets = [(b"approved photo", "image/png"), (b"\xff\xd8\xffslide", "image/jpeg"),
                  (json.dumps({"photo": photo, "actor": {"display_name": "Example Actor"}}).encode(), "application/json")]
        with patch("actor_slides._download", side_effect=assets), \
                patch("actor_slides._asset_timestamp", side_effect=timestamps):
            return _attach_slide({"name": "Example Actor"}, "KS", [entry])

    def test_placeholder_deck_uses_approved_photo(self) -> None:
        actor = self._attach_with_photo_evidence({"exists": False})
        self.assertIn("_cover_pending", actor)
        self.assertEqual(actor["_cover_pending"]["portrait"][0], b"approved photo")

    def test_unknown_render_evidence_uses_approved_photo(self) -> None:
        self.assertIn("_cover_pending", self._attach_with_photo_evidence(None))

    def test_verified_current_slide_keeps_original_slide(self) -> None:
        current = hashlib.sha256(b"approved photo").hexdigest()
        self.assertEqual(self._attach_with_photo_evidence({"exists": True, "content_sha256": current})["artwork_kind"], "slide")

    def test_newer_approved_photo_replaces_stale_deck(self) -> None:
        self.assertIn("_cover_pending", self._attach_with_photo_evidence({"exists": True}, (100, 200)))

    def test_rendered_photo_hash_detects_replacement_even_with_equal_timestamps(self) -> None:
        self.assertIn("_cover_pending", self._attach_with_photo_evidence({"exists": True, "content_sha256": "old"}))
        current = hashlib.sha256(b"approved photo").hexdigest()
        self.assertEqual(self._attach_with_photo_evidence({"exists": True, "content_sha256": current})["artwork_kind"], "slide")

    def test_approved_alias_portrait_fills_older_deck_without_cross_state_match(self) -> None:
        old = {"state_abbr": "KS", "slug": "jennifer_anne_passiglia", "display_name": "Jennifer Anne Passiglia"}
        photo = {**old, "slug": "jennifer_passiglia", "photo_url": "/court-actors/ks/jennifer_passiglia/image_1080.png"}
        assets = [(b"photo", "image/png"), (b"\xff\xd8\xffslide", "image/jpeg"),
                  (b'{"photo":{"exists":false}}', "application/json")]
        with patch("actor_slides._published_timestamp", side_effect=[200, 100]), \
                patch("actor_slides._download", side_effect=assets):
            actor = _attach_slide({"name": "Jennifer Anne Passiglia"}, "KS", [old, photo])
        self.assertIn("_cover_pending", actor)
        self.assertTrue(actor["_cover_pending"]["portrait_url"].endswith("/jennifer_passiglia/image_1080.png"))

    def test_portrait_url_must_match_manifest_identity(self) -> None:
        entry = {"state_abbr": "KS", "slug": "example_actor", "display_name": "Example Actor",
                 "photo_url": "/court-actors/ks/different_person/image_1080.png"}
        with self.assertRaisesRegex(ValueError, "manifest identity"):
            _attach_slide({"name": "Example Actor"}, "KS", [entry])

    def test_reviewed_source_alias_preserves_the_correct_artwork(self) -> None:
        entry = {"state_abbr": "KS", "slug": "alison_hibler", "display_name": "Allison Maxwell Hibler"}
        self.assertIsNone(_match_actor({"name": "Allison Hibler"}, "KS", [entry]))
        self.assertEqual(_match_actor({"name": "Allison Hibler", "name_aliases": ["Allison Maxwell Hibler"]}, "KS", [entry]), entry)

    def test_stale_slide_number_uses_approved_portrait(self) -> None:
        entry = {"state_abbr": "KS", "slug": "example_actor", "display_name": "Example Actor",
                 "photo_url": "/court-actors/ks/example_actor/image_1080.png"}
        assets = [(b"photo", "image/png"), (b"\xff\xd8\xffslide", "image/jpeg"),
                  (b'{"actor":{"actor_report_count":4},"photo":{"exists":true}}', "application/json")]
        with patch("actor_slides._download", side_effect=assets):
            actor = _attach_slide({"name": "Example Actor", "submission_count": 5}, "KS", [entry])
        self.assertIn("_cover_pending", actor)

    def test_stale_slide_without_portrait_cannot_publish_a_conflicting_number(self) -> None:
        entry = {"state_abbr": "KS", "slug": "example_actor", "display_name": "Example Actor"}
        assets = [(b"\xff\xd8\xffslide", "image/jpeg"),
                  (b'{"actor":{"actor_report_count":4}}', "application/json")]
        with patch("actor_slides._download", side_effect=assets):
            actor = _attach_slide({"name": "Example Actor", "submission_count": 5}, "KS", [entry])
        self.assertIn("_cover_pending", actor)
        self.assertIsNone(actor["_cover_pending"]["portrait"])

    def test_alias_versions_choose_latest_publication_not_highest_count(self) -> None:
        old = {"state_abbr": "MO", "slug": "sue_m_crane", "display_name": "Sue Crane", "family_count": 50}
        new = {"state_abbr": "MO", "slug": "sue_crane", "display_name": "Sue Crane", "family_count": 3}
        with patch("actor_slides._published_timestamp", side_effect=[100, 200]):
            self.assertEqual(_match_actor({"name": "Sue Crane"}, "MO", [old, new]), new)
        with patch("actor_slides._published_timestamp", return_value=0):
            with self.assertRaises(ValueError):
                _match_actor({"name": "Sue Crane"}, "MO", [old, new])

    def test_identical_deploy_dates_prefer_current_public_manifest_over_archive_alias(self) -> None:
        current = {"state_abbr": "MO", "slug": "sue_crane", "display_name": "Sue Crane"}
        archive = {"state_abbr": "MO", "slug": "sue_m_crane", "display_name": "Sue Crane"}
        entries = _merge_manifests([current], [archive])
        with patch("actor_slides._published_timestamp", return_value=100):
            self.assertEqual(_match_actor({"name": "Sue Crane"}, "MO", entries)["slug"], "sue_crane")
            with self.assertRaises(ValueError):
                _match_actor({"name": "Sue Crane"}, "MO", _merge_manifests([current, archive]))

    def test_same_date_approved_alias_uses_exact_current_canonical_spelling(self) -> None:
        current = {"state_abbr": "AL", "slug": "deanne_calhoun", "display_name": "DeAnne Calhoun"}
        old = {"state_abbr": "AL", "slug": "deanne_calhoon", "display_name": "DeAnne Calhoon"}
        actor = {"name": "DeAnne Calhoun", "name_aliases": ["DeAnne Calhoon"]}
        with patch("actor_slides._published_timestamp", return_value=100):
            self.assertEqual(_match_actor(actor, "AL", _merge_manifests([old, current]))["slug"], "deanne_calhoun")

    def test_same_date_exact_spelling_keeps_middle_initial(self) -> None:
        current = {"state_abbr": "AL", "slug": "jason_k_spry", "display_name": "Jason K. Spry"}
        old = {"state_abbr": "AL", "slug": "jason_spry", "display_name": "Jason Spry"}
        actor = {"name": "Jason K. Spry", "name_aliases": ["Jason Spry"]}
        with patch("actor_slides._published_timestamp", return_value=100):
            self.assertEqual(_match_actor(actor, "AL", _merge_manifests([old, current]))["slug"], "jason_k_spry")

    def test_cover_gate_checks_registry_total_and_actual_rebuild_date(self) -> None:
        text = "295 Kansas families on record 538 children impacted Registry snapshot 6,603 total surveys across the registry Report rebuilt November 18, 2026 Data as of November 16, 2026"
        self.assertEqual(_cover_failures(text, "Kansas", 295, 538, "November 16, 2026", 6603, "November 18, 2026"), [])
        self.assertEqual(_cover_failures(text, "Kansas", 295, 538, "November 16, 2026", 6604, "November 17, 2026"), ["PDF cover missing registry survey total", "PDF cover missing rebuild date"])

    def test_cover_gate_accepts_letter_spacing_from_pypdf(self) -> None:
        text = (
            "283 KANSAS FAM ILIES ON R EC OR D · 520\nC HILDR EN IM PAC TED\n"
            "DA TA A S OF\nOCTOBER 16, 2026"
        )
        self.assertEqual(_cover_failures(text, "Kansas", 283, 520, "October 16, 2026"), [])
        self.assertEqual(
            _cover_failures(text, "Kansas", 83, 20, "October 15, 2026"),
            ["PDF cover missing family headline", "PDF cover missing children headline",
             "PDF cover missing data-as-of date"],
        )

    def test_cover_gate_rejects_missing_words_and_changed_digits(self) -> None:
        text = "30 Kansas families on record · 50 children impacted · Data as of October 16, 2026"
        for damaged in (
            text.replace("families on record", "families"),
            text.replace("30 Kansas", "130 Kansas"),
            text.replace("50 children", "150 children"),
            text.replace("2026", "20260"),
        ):
            with self.subTest(damaged=damaged):
                self.assertTrue(_cover_failures(damaged, "Kansas", 30, 50, "October 16, 2026"))

    def test_release_uses_current_eligible_actor_set_after_moderation(self) -> None:
        # No historical actor is mandatory when the live source no longer
        # qualifies them. Missing PDFs must still fail the release.
        rows = [_row("FL", "2026-10-16T00:00:00Z") for _ in range(30)]
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(release, "_load_local_env"), \
                patch.object(release, "PUBLIC_STATE_REPORTS_DIR", Path(temp)), \
                patch.object(release, "PDF_CACHE_PATH", Path(temp) / ".regen-cache.json"), \
                patch.object(release, "load_rows_from_supabase", return_value=rows), \
                patch.object(release, "load_public_court_actors_from_supabase", return_value={}), \
                patch.object(release, "load_state_exclusive_sponsor", return_value=None):
            with self.assertRaises(RuntimeError) as raised:
                release.verify()
        self.assertIn("missing 30-family PDFs: FL", str(raised.exception))
        self.assertNotIn("live 3-family actor set missing", str(raised.exception))

    def test_all_threshold_actors_reach_template_context(self) -> None:
        actors = [_actor(f"Actor {idx:02d}", ["Short family report."]) for idx in range(25)]
        ctx = build_template_context("KS", [_row("KS", "2026-08-26T07:54:49Z")], actors)
        rendered_names = [actor["name"] for page in ctx["actor_pages"] for actor in page]
        self.assertEqual(rendered_names, [actor["name"] for actor in actors])

    def test_oversized_actor_is_split_without_losing_comment_text(self) -> None:
        original_comments = [
            " ".join(["first-family-detail"] * 310),
            " ".join(["second-family-detail"] * 155),
            "Short final family report.",
        ]
        actor = _actor("Oversized Actor", original_comments)
        pages = _paginate_court_actors([actor])

        self.assertGreater(len(pages), 1)
        for page_index, page in enumerate(pages):
            budget = ACTOR_PAGE_BUDGET_FIRST if page_index == 0 else ACTOR_PAGE_BUDGET_REST
            self.assertLessEqual(sum(_court_actor_card_weight(item) for item in page), budget)

        rendered_comments: dict[int, list[str]] = {}
        for page in pages:
            for fragment in page:
                for comment in fragment.get("comments", []):
                    rendered_comments.setdefault(comment["source_comment_index"], []).append(comment["note"])

        reconstructed = [
            _normalized(" ".join(rendered_comments[index]))
            for index in range(len(original_comments))
        ]
        self.assertEqual(reconstructed, [_normalized(text) for text in original_comments])

    def test_short_fractional_seconds_preserve_the_newest_utc_date(self) -> None:
        for digits in ("1", "12", "123", "1234", "12345", "123456"):
            rows = [_row("KS", "2026-12-18T12:00:00Z"), _row("KS", f"2026-12-21T23:28:31.{digits}-08:00")]
            self.assertEqual(build_template_context("KS", rows)["data_as_of_date"], "December 22, 2026")

    @patch("actor_slides.time.sleep")
    @patch("actor_slides.urlopen")
    def test_retries_interrupted_asset_reads_but_keeps_permanent_failures(self, fetch, sleep) -> None:
        response = fetch.return_value.__enter__.return_value
        response.read.side_effect = [TimeoutError(), b"complete"]
        response.headers = {"Content-Type": "image/png"}
        self.assertEqual(_download("/example"), (b"complete", "image/png"))
        self.assertEqual(fetch.call_count, 2)
        sleep.assert_called_once()
        fetch.side_effect = HTTPError("example", 404, "missing", {}, None)
        with self.assertRaises(HTTPError):
            _download("/example")
        self.assertEqual(fetch.call_count, 3)
        fetch.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            _download("/example")
        self.assertEqual(fetch.call_count, 6)

    def test_data_as_of_uses_latest_source_submission(self) -> None:
        rows = [
            _row("Austria", "2026-08-25T23:00:00Z"),
            _row("Austria", "2026-08-26T07:54:49Z"),
        ]
        ctx = build_template_context("Austria", rows)
        self.assertEqual(ctx["data_as_of_date"], "August 26, 2026")
        self.assertLess(
            datetime.fromisoformat("2026-08-26T07:54:49+00:00"),
            datetime(2026, 8, 27, tzinfo=timezone.utc),
        )

    def test_austria_uses_austrian_flag_header_asset(self) -> None:
        self.assertEqual(cover_image_for("Austria"), "cover-austria.svg")

    def test_free_text_counties_never_claim_more_than_the_state_has(self) -> None:
        rows = []
        for index in range(60):
            row = _row("CA", "2026-08-26T07:54:49Z")
            row[30] = f"Submitted County Label {index}"
            rows.append(row)
        ctx = build_template_context("CA", rows)
        self.assertEqual(ctx["subdivision_label"], "County labels reported")
        self.assertEqual(ctx["subdivision_stat"], "60 submitted")

    def test_comment_gate_tolerates_chromium_apostrophe_extraction(self) -> None:
        source = "One phone call and hasn’t spoke to me since."
        extracted = _normalized("One phone call and hasnʼt spoke to me since.")
        self.assertTrue(_fragment_present(source, extracted))

    def test_comment_gate_tolerates_only_line_wrap_hyphenation(self) -> None:
        source = "I was there to fight for intervention and placement."
        extracted = _normalized("I was there to fight for inter- vention and placement.")
        self.assertTrue(_fragment_present(source, extracted))
        self.assertFalse(
            _fragment_present(
                "I was there to fight for intervention and placement.",
                _normalized("I was there to fight for placement."),
            )
        )

    def test_actor_heading_gate_rejects_url_only_and_midword_wraps(self) -> None:
        url = "https://my.standwithmeg.com/reports/actors/fl-joanne-berthier/complaint-packet"
        broken = "Joanne\nBerthi\ner\nSupervisor · 3 submissions"
        readable = "Joanne\nBerthier\nSupervisor · 3 submissions"
        readable_then_comment = f'{readable}\n"The family filed a complaint."'
        self.assertFalse(_actor_heading_present("Joanne Berthier", broken))
        self.assertFalse(_actor_heading_present("Joanne Berthier", url))
        self.assertTrue(_actor_heading_present("Joanne Berthier", readable))
        self.assertTrue(_actor_heading_present("Joanne Berthier", readable_then_comment))

    def test_actor_heading_gate_accepts_adjacent_continuation_badge(self) -> None:
        text = "Example ActorCONTINUED 1 / 2 Judge · 3 submissions"
        self.assertTrue(_actor_heading_present("Example Actor", text))
        self.assertFalse(_actor_heading_present("Example Different", text))


if __name__ == "__main__":
    unittest.main()
