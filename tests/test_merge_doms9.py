import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import merge_doms9 as mod


class MergeDoms9Test(unittest.TestCase):
    def test_parses_headers_and_filters_mpd(self) -> None:
        raw = "\n".join(
            [
                "#EXTM3U",
                '#EXTINF:-1 tvg-id="Soccer.Dummy.us" tvg-logo="https://img.example/epl.png" group-title="Live Events",[Premier League] Aston Villa vs Liverpool | ESPN (STRMXHD)',
                "#EXTVLCOPT:http-referrer=https://ref.example/",
                "#EXTVLCOPT:http-user-agent=Agent/1.0",
                "#KODIPROP:inputstream.adaptive.license_type=org.w3.clearkey",
                "https://cdn.example/live/espn.m3u8?token=abc",
                '#EXTINF:-1 tvg-id="Bad" group-title="Live Events",[Soccer] Foo vs Bar (SRC)',
                "https://cdn.example/live/drm.mpd",
            ]
        )
        entries = mod.parse_m3u(raw)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].headers["Referer"], "https://ref.example/")
        self.assertEqual(entries[0].headers["User-Agent"], "Agent/1.0")
        self.assertEqual(entries[0].logo_url, "https://img.example/epl.png")

    def test_groups_mirrors_and_merges_with_headers_idempotently(self) -> None:
        raw = "\n".join(
            [
                "#EXTM3U",
                '#EXTINF:-1 tvg-id="Soccer.Dummy.us" tvg-logo="https://img.example/epl.png",[Premier League] Aston Villa FC vs Liverpool | ESPN (STRMXHD)',
                "#EXTVLCOPT:http-referrer=https://ref1.example/",
                "https://cdn.example/espn.m3u8?token=1",
                '#EXTINF:-1 tvg-id="Soccer.Dummy.us",[Premier League] Aston Villa vs Liverpool 1 (STRM85X)',
                "#EXTVLCOPT:http-referrer=https://ref2.example/",
                "https://cdn.example/feed1.m3u8?token=2",
                '#EXTINF:-1 tvg-id="NBA.Basketball.Dummy.us",[NBA] Boston Celtics vs Chicago Bulls | NBA LP 3 (STRMXHD)',
                "#EXTVLCOPT:http-user-agent=Agent/2.0",
                "https://cdn.example/nba.m3u8?token=3",
                '#EXTINF:-1 tvg-id="Darts.Dummy.us",[Darts] PDC World Championship (FAWA)',
                "https://cdn.example/darts.m3u8",
                '#EXTINF:-1 tvg-id="Soccer.Dummy.us",[American Football] Louisville Cardinals at Auburn Tigers 1 (FAWA)',
                "https://cdn.example/cfb1.m3u8",
                '#EXTINF:-1 tvg-id="Soccer.Dummy.us",[American Football] Louisville Cardinals at Auburn Tigers 2 (FAWA)',
                "https://cdn.example/cfb2.m3u8",
            ]
        )
        grouped = mod.group_events(mod.parse_m3u(raw))
        self.assertEqual(len(grouped), 4)
        epl = next(g for g in grouped if g.category == "Football")
        self.assertEqual(len(epl.streams), 2)
        cfb = next(g for g in grouped if g.league == "American Football")
        self.assertEqual(cfb.category, "Other Sports")
        self.assertEqual(len(cfb.streams), 2)

        now_ms = 1_700_000_000_000
        existing = [
            {
                "id": "fb_1",
                "category": "Football",
                "event_name": "English Premier League",
                "team1": "Liverpool",
                "team2": "Aston Villa",
                "start_timestamp_ms": now_ms - 10 * 60 * 1000,
                "meta_keywords": "LIVE",
                "stream_ads": [
                    {"title": "Sky Sports", "quality": "HD", "type": "m3u8", "url": "https://old.example/sky.m3u8"},
                ],
            },
            # Different sport with same team names must NOT merge.
            {
                "id": "cr_1",
                "category": "Cricket",
                "event_name": "Other",
                "team1": "Boston Celtics",
                "team2": "Chicago Bulls",
                "start_timestamp_ms": now_ms,
                "meta_keywords": "LIVE",
                "stream_ads": [],
            },
            # Outside +/- 6h window must NOT merge.
            {
                "id": "fb_far",
                "category": "Football",
                "event_name": "Next Week",
                "team1": "Aston Villa",
                "team2": "Liverpool",
                "start_timestamp_ms": now_ms + 8 * 60 * 60 * 1000,
                "meta_keywords": "UPCOMING",
                "stream_ads": [],
            },
        ]

        merged1, m_cnt1, s_cnt1 = mod.merge_events_into_matches(existing, grouped, now_ms)
        self.assertEqual(m_cnt1, 1)
        self.assertEqual(s_cnt1, 3)
        nba = next(m for m in merged1 if m["category"] == "Basketball")
        self.assertIsNone(nba["logo1"])
        self.assertIsNone(nba["logo2"])
        fb = next(m for m in merged1 if m["id"] == "fb_1")
        self.assertEqual(len(fb["stream_ads"]), 3)
        self.assertEqual(fb["stream_ads"][0]["title"], "ESPN")
        self.assertEqual(fb["stream_ads"][0]["headers"]["Referer"], "https://ref1.example/")
        self.assertEqual(fb["stream_ads"][1]["title"], "Feed 1")
        self.assertEqual(fb["stream_ads"][2]["title"], "Sky Sports")
        # Running again is strictly idempotent.
        merged2, m_cnt2, s_cnt2 = mod.merge_events_into_matches(merged1, grouped, now_ms)
        self.assertEqual(m_cnt2, 1)
        self.assertEqual(s_cnt2, 3)
        self.assertEqual(len(merged2), len(merged1))

    def test_espn_index_drops_finished_and_sets_upcoming_with_logos(self) -> None:
        raw = "\n".join(
            [
                "#EXTM3U",
                '#EXTINF:-1 tvg-id="Soccer.Dummy.us",[Premier League] Everton vs Manchester City 1 (STP)',
                "https://cdn.example/everton.m3u8",
                '#EXTINF:-1 tvg-id="NBA.Basketball.Dummy.us",[NBA] Boston Celtics vs Chicago Bulls | LP (STRMXHD)',
                "https://cdn.example/celtics.m3u8",
                '#EXTINF:-1 tvg-id="Live.Event.us",[NHL] Capitals vs Islanders (SRC)',
                "https://cdn.example/nhl.m3u8",
                '#EXTINF:-1 tvg-id="NBA.Basketball.Dummy.us",[NBA] Los Angeles Clippers vs Indiana Pacers (SRC)',
                "https://cdn.example/lac.m3u8",
                '#EXTINF:-1 tvg-id="Live.Event.us",[Cricket] Australia vs New Zealand (SRC)',
                "https://cdn.example/crk.m3u8",
                '#EXTINF:-1 tvg-id="Live.Event.us",[Liga Nacional de Básquet] San Martín vs Regatas Corrientes (SRC)',
                "https://cdn.example/lnb.m3u8",
            ]
        )
        grouped = mod.group_events(mod.parse_m3u(raw))
        self.assertEqual(next(g for g in grouped if g.team1 == "Australia").category, "Cricket")
        self.assertEqual(next(g for g in grouped if g.team1 == "San Martín").category, "Basketball")
        espn_index = {}
        mod.index_espn_events(
            "Football",
            {
                "events": [
                    {
                        "date": "2026-12-29T20:15Z",
                        "status": {"type": {"state": "post", "completed": True, "shortDetail": "FT"}},
                        "competitions": [
                            {
                                "competitors": [
                                    {"team": {"displayName": "Everton", "logo": "https://img.example/eve.png"}},
                                    {"team": {"displayName": "Manchester City", "logo": "https://img.example/mci.png"}},
                                ]
                            }
                        ],
                    }
                ]
            },
            espn_index,
        )
        mod.index_espn_events(
            "Basketball",
            {
                "events": [
                    {
                        "date": "2026-12-31T01:00Z",
                        "status": {"type": {"state": "pre", "completed": False, "shortDetail": "8:00 PM EST"}},
                        "competitions": [
                            {
                                "competitors": [
                                    {"team": {"displayName": "Boston Celtics", "logo": "https://img.example/bos.png"}},
                                    {"team": {"displayName": "Chicago Bulls", "logo": "https://img.example/chi.png"}},
                                ]
                            }
                        ],
                    },
                    {
                        "date": "2026-12-30T00:00Z",
                        "status": {"type": {"state": "post", "completed": True, "shortDetail": "Final"}},
                        "competitions": [
                            {
                                "competitors": [
                                    {"team": {"displayName": "LA Clippers", "logo": "https://img.example/lac.png"}},
                                    {"team": {"displayName": "Indiana Pacers", "logo": "https://img.example/ind.png"}},
                                ]
                            }
                        ],
                    },
                ]
            },
            espn_index,
        )
        mod.index_espn_events(
            "Other Sports",
            {
                "events": [
                    {
                        "date": "2026-12-30T21:00Z",
                        "status": {"type": {"state": "in", "completed": False, "shortDetail": "2nd 12:34"}},
                        "competitions": [
                            {
                                "competitors": [
                                    {
                                        "team": {
                                            "displayName": "Washington Capitals",
                                            "shortDisplayName": "Capitals",
                                            "logo": "https://img.example/cap.png",
                                        }
                                    },
                                    {
                                        "team": {
                                            "displayName": "New York Islanders",
                                            "shortDisplayName": "Islanders",
                                            "logo": "https://img.example/nyi.png",
                                        }
                                    },
                                ]
                            }
                        ],
                    }
                ]
            },
            espn_index,
        )
        merged, m_cnt, s_cnt = mod.merge_events_into_matches([], grouped, 1_798_651_000_000, espn_index=espn_index)
        self.assertEqual(m_cnt, 0)
        self.assertEqual(s_cnt, 4)
        self.assertFalse(any("Everton" in m["team1"] for m in merged))
        self.assertFalse(any("Clippers" in m["team1"] for m in merged))

        nba = next(m for m in merged if m["team1"] == "Boston Celtics")
        self.assertEqual(nba["meta_keywords"], "UPCOMING")
        self.assertIsNotNone(nba["start_timestamp_ms"])
        self.assertEqual(nba["logo1"], "https://img.example/bos.png")
        self.assertEqual(nba["logo2"], "https://img.example/chi.png")

        nhl = next(m for m in merged if m["category"] == "Other Sports")
        self.assertEqual(nhl["meta_keywords"], "LIVE")
        self.assertEqual(nhl["logo1"], "https://img.example/cap.png")
        self.assertEqual(nhl["logo2"], "https://img.example/nyi.png")
        self.assertEqual(nhl["description"], "2nd 12:34")

    def test_m3u_merge_dedupes_and_is_idempotent(self) -> None:
        existing = "\n".join(
            [
                "#EXTM3U",
                '#EXTINF:-1 group-title="Football",Dup Channel',
                "https://cdn.example/dup.m3u8?a=1",
                "",
            ]
        )
        base_raw = "\n".join(
            [
                "#EXTM3U",
                '#EXTINF:-1 group-title="TV",Dup Channel',
                "https://CDN.EXAMPLE/dup.m3u8?a=1",
                '#EXTINF:-1 group-title="TV",News 24',
                "https://cdn.example/news.m3u8",
                '#EXTINF:-1 group-title="TV",ESPN',
                "#EXTVLCOPT:http-user-agent=Agent/3.0",
                "https://cdn.example/espn.m3u8",
            ]
        )
        entries = mod.parse_m3u(base_raw)
        merged1, added1 = mod.merge_channels_into_m3u(existing, entries)
        self.assertEqual(added1, 2)
        self.assertLess(merged1.index("ESPN"), merged1.index("News 24"))
        self.assertIn('group-title="Featured TV"', merged1)
        self.assertIn("#EXTVLCOPT:http-user-agent=Agent/3.0", merged1)

        merged2, added2 = mod.merge_channels_into_m3u(merged1, entries)
        self.assertEqual(added2, 2)
        self.assertEqual(merged2, merged1)


if __name__ == "__main__":
    unittest.main()
