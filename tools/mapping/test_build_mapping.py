"""Run: python -I tools/mapping/test_build_mapping.py"""
import importlib.util
import sys
import unittest
from datetime import date
from pathlib import Path

spec = importlib.util.spec_from_file_location("build_mapping", Path(__file__).with_name("build_mapping.py"))
bm = importlib.util.module_from_spec(spec)
sys.modules["build_mapping"] = bm
spec.loader.exec_module(bm)


class SeasonsTest(unittest.TestCase):
    def test_runs_from_the_first_season_to_the_next_one(self):
        self.assertEqual(
            bm.anilist_seasons(date(2027, 1, 1)),
            [("SPRING", 2026), ("SUMMER", 2026), ("FALL", 2026), ("WINTER", 2027), ("SPRING", 2027)])

    def test_next_season_crosses_the_year(self):
        self.assertEqual(bm.anilist_seasons(date(2026, 12, 31))[-1], ("WINTER", 2027))


class MergeTest(unittest.TestCase):
    def test_adds_a_new_show_with_its_english_title_first(self):
        m = {"id": 9, "title": {"romaji": "Atarashii Anime", "english": "A New Show With A Long Name"},
             "synonyms": ["ANS", "\u65b0\u3057\u3044"], "format": "TV_SHORT", "seasonYear": 2027, "averageScore": None}
        self.assertEqual(bm.merge_anilist([], [m]),
                         [(9, "TV", "2027", "", "Atarashii Anime", ["A New Show With A Long Name", "ANS"])])

    def test_existing_row_keeps_its_data_and_gains_what_is_missing(self):
        row = (5, "TV", "", "80", "Known", ["KN"])
        m = {"id": 5, "title": {"romaji": "Other", "english": None}, "synonyms": [], "format": "MOVIE",
             "seasonYear": 2027, "averageScore": 60}
        self.assertEqual(bm.merge_anilist([row], [m]), [(5, "TV", "2027", "80", "Known", ["KN", "Other"])])

    def test_skips_adult_music_and_untitled(self):
        base = {"title": {"romaji": "X"}, "synonyms": [], "format": "TV"}
        media = [{**base, "id": 1, "isAdult": True}, {**base, "id": 2, "format": "MUSIC"},
                 {**base, "id": 3, "title": {"romaji": None, "english": None}}]
        self.assertEqual(bm.merge_anilist([], media), [])


class CarryOverTest(unittest.TestCase):
    old = {1: bm.Mapping(1, 11, 0, "tt0012345", 2, 12, True), 2: bm.Mapping(2, 22)}

    def test_tsv_round_trip(self):
        back = bm.read_tsv(bm.to_tsv(self.old))
        self.assertEqual(bm.to_tsv(back), bm.to_tsv(self.old))
        self.assertEqual((back[1].imdb_id, back[1].tvdb_season, back[1].is_movie), ("tt0012345", 2, True))

    def test_keeps_what_the_sources_dropped_but_not_their_changes(self):
        index = {1: bm.Mapping(1, 99)}
        self.assertEqual(bm.carry_over(index, self.old, {}), 1)
        self.assertEqual((index[1].kitsu_id, index[2].kitsu_id), (99, 22))

    def test_null_override_removes_for_good(self):
        index = bm.build_index({2: (22, False)}, {}, {"2": None})
        self.assertEqual(bm.carry_over(index, self.old, {"2": None}), 1)
        self.assertEqual(sorted(index), [1])


if __name__ == "__main__":
    unittest.main()
