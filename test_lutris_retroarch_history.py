#!/usr/bin/env python3
"""Tests for lutris-retroarch-history.py (stdlib unittest, temp dirs only).

Run: python3 -m unittest test_lutris_retroarch_history -v
Optionally point RA_HISTORY_FIXTURE at a real content_history.lpl to also
exercise the script against it (read-only; all writes go to temp dirs).
"""

import importlib.util
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "lutris-retroarch-history.py"

spec = importlib.util.spec_from_file_location("lrh", SCRIPT)
lrh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lrh)

SAMPLE_ITEMS = [
    {
        "path": "/run/media/salve/writable/segacade/lastbrnx.zip",
        "label": "",
        "core_path": "/home/salve/.config/retroarch/cores/mame_libretro.so",
        "core_name": "Arcade (MAME)",
        "crc32": "",
        "db_name": "",
    },
    {
        "path": "/run/media/salve/writable/segacade/lastbrnx.zip",
        "label": "",
        "core_path": "/home/salve/.config/retroarch/cores/mame2003_plus_libretro.so",
        "core_name": "Arcade (MAME 2003-Plus)",
        "crc32": "",
        "db_name": "",
    },
    {
        "path": "/home/salve/Downloads/Sega_Rally_Revo_USA_PSP.7z#Sega_Rally_Revo_USA_PSP.iso",
        "label": "",
        "core_path": "/home/salve/.config/retroarch/cores/ppsspp_libretro.so",
        "core_name": "Sony - PlayStation Portable (PPSSPP)",
        "crc32": "",
        "db_name": "Sony - PlayStation Portable",
    },
    {
        "path": "/run/media/salve/writable/dreamcast/[CDI] Virtua Fighter 3tb (US)[RDC]/Virtua Fighter 3tb (US)[RDC].cdi",
        "label": "",
        "core_path": "/home/salve/.config/retroarch/cores/flycast_libretro.so",
        "core_name": "Sega - Dreamcast/Naomi (Flycast)",
        "crc32": "",
        "db_name": "Sega - Dreamcast|Sega - Naomi|Sega - Naomi 2|Atomiswave",
    },
    {
        "path": "/games/labelled.zip",
        "label": "My Labelled Game (1999)",
        "core_path": "/cores/test_libretro.so",
        "core_name": "Test (Core)",
        "crc32": "",
        "db_name": "",
    },
    {
        "path": "/games/no-core.zip",
        "label": "",
        "core_path": "DETECT",
        "core_name": "",
        "crc32": "",
        "db_name": "",
    },
]


def write_lpl(path: Path, items):
    path.write_text(json.dumps({"version": "1.5", "items": items}), encoding="utf-8")


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.lpl = root / "content_history.lpl"
        self.data = root / "lutris-data"
        self.config = root / "lutris-config"
        self.state = root / "state.json"
        write_lpl(self.lpl, SAMPLE_ITEMS)

    def tearDown(self):
        self.tmp.cleanup()

    def run_sync(self, *extra):
        argv = [
            "--lpl", str(self.lpl),
            "--lutris-data", str(self.data),
            "--lutris-config", str(self.config),
            "--state", str(self.state),
            "--retroarch", "/usr/bin/retroarch",
            "--runtime-logs", str(Path(self.tmp.name) / "logs"),
            "--no-name-match",
            "--no-libretro-art", "--no-launchbox-art", "--no-arcade-titles",
            "--keep-missing",
            "--init-db",
            *extra,
        ]
        return lrh.main(argv)

    def games(self):
        conn = sqlite3.connect(self.data / "pga.db")
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute("SELECT * FROM games ORDER BY id")]
        conn.close()
        return rows

    def test_create_and_idempotent(self):
        self.assertEqual(self.run_sync(), 0)
        games = self.games()
        # 6 items, one DETECT-core skipped, lastbrnx deduped -> 4 games.
        self.assertEqual(len(games), 4)
        self.assertTrue(all(g["runner"] == "linux" for g in games))
        self.assertTrue(all(g["installed"] == 1 for g in games))
        names = [g["name"] for g in games]
        self.assertIn("lastbrnx", names)  # most recent core (MAME) kept
        self.assertNotIn("lastbrnx (MAME 2003-Plus)", names)
        self.assertIn("Sega_Rally_Revo_USA_PSP", names)  # archive member stem
        self.assertIn("Virtua Fighter 3tb (US)[RDC]", names)
        self.assertIn("My Labelled Game (1999)", names)
        vf = next(g for g in games if g["name"].startswith("Virtua Fighter"))
        self.assertEqual(vf["platform"], "Sega - Dreamcast")
        labelled = next(g for g in games if g["name"].startswith("My Labelled"))
        self.assertEqual(labelled["year"], 1999)
        # category links
        conn = sqlite3.connect(self.data / "pga.db")
        links = conn.execute("SELECT COUNT(*) FROM games_categories").fetchone()[0]
        cat = conn.execute(
            "SELECT name FROM categories").fetchone()[0]
        conn.close()
        self.assertEqual(links, 4)
        self.assertEqual(cat, "RetroArch History")
        # YAML files exist and args round-trip through shlex
        for g in games:
            yml = self.config / "games" / f"{g['configpath']}.yml"
            self.assertTrue(yml.exists(), yml)
        rally = next(g for g in games if g["name"].startswith("Sega_Rally"))
        text = (self.config / "games" / f"{rally['configpath']}.yml").read_text()
        args_line = next(l for l in text.splitlines() if "args:" in l)
        args_val = args_line.split("args:", 1)[1].strip()
        self.assertTrue(args_val.startswith("'") and args_val.endswith("'"))
        args_val = args_val[1:-1].replace("''", "'")
        parts = shlex.split(args_val)
        self.assertEqual(parts[0], "-L")
        self.assertTrue(parts[1].endswith("ppsspp_libretro.so"))
        self.assertEqual(
            parts[2],
            "/home/salve/Downloads/Sega_Rally_Revo_USA_PSP.7z#Sega_Rally_Revo_USA_PSP.iso",
        )
        # lastplayed seeded in history order (strictly decreasing)
        played = [g["lastplayed"] for g in games]
        self.assertEqual(played, sorted(played, reverse=True))
        # second run: no changes
        self.assertEqual(self.run_sync(), 0)
        self.assertEqual(len(self.games()), 4)

    def test_prune_and_no_prune(self):
        self.run_sync()
        write_lpl(self.lpl, SAMPLE_ITEMS[:4])  # labelled game ages out
        self.run_sync("--no-prune")
        self.assertEqual(len(self.games()), 4)
        self.run_sync()
        games = self.games()
        self.assertEqual(len(games), 3)
        self.assertNotIn("My Labelled Game (1999)", [g["name"] for g in games])
        yamls = list((self.config / "games").glob("*.yml"))
        self.assertEqual(len(yamls), 3)

    def test_unmanaged_game_untouched_and_slug_collision(self):
        # An unmanaged game already owns the slug the script would pick.
        self.data.mkdir(parents=True)
        conn = sqlite3.connect(self.data / "pga.db")
        conn.executescript(lrh.INIT_SCHEMA)
        conn.execute(
            "INSERT INTO games (name, slug, runner, installed, configpath) "
            "VALUES ('lastbrnx', 'lastbrnx', 'wine', 1, 'mine-1')"
        )
        conn.commit()
        conn.close()
        self.run_sync()
        games = self.games()
        wine = [g for g in games if g["runner"] == "wine"]
        self.assertEqual(len(wine), 1)
        self.assertEqual(wine[0]["slug"], "lastbrnx")
        managed = [g for g in games if g["runner"] == "linux"]
        self.assertEqual(len(managed), 4)
        slugs = [g["slug"] for g in games]
        self.assertEqual(len(slugs), len(set(slugs)))
        collided = next(g for g in managed if g["name"] == "lastbrnx")
        self.assertTrue(collided["slug"].startswith("lastbrnx-ra-"))

    def test_user_edits_preserved_launch_lines_repaired(self):
        self.run_sync()
        games = self.games()
        vf = next(g for g in games if g["name"].startswith("Virtua Fighter"))
        yml = self.config / "games" / f"{vf['configpath']}.yml"
        text = yml.read_text()
        text = text.replace("flycast_libretro.so", "WRONG_libretro.so")
        text += "system:\n  env:\n    FOO: bar\n"
        yml.write_text(text)
        conn = sqlite3.connect(self.data / "pga.db")
        conn.execute("UPDATE games SET name = 'VF3tb (my name)' WHERE id = ?",
                     (vf["id"],))
        conn.commit()
        conn.close()
        self.run_sync()
        fixed = yml.read_text()
        self.assertIn("flycast_libretro.so", fixed)
        self.assertNotIn("WRONG_libretro.so", fixed)
        self.assertIn("FOO: bar", fixed)  # user section preserved
        renamed = next(g for g in self.games() if g["id"] == vf["id"])
        self.assertEqual(renamed["name"], "VF3tb (my name)")  # rename sticks

    def test_deleted_in_lutris_is_readded(self):
        self.run_sync()
        conn = sqlite3.connect(self.data / "pga.db")
        conn.execute("DELETE FROM games WHERE name LIKE 'Virtua Fighter%'")
        conn.commit()
        conn.close()
        self.run_sync()
        names = [g["name"] for g in self.games()]
        self.assertTrue(any(n.startswith("Virtua Fighter") for n in names))

    def test_dry_run_writes_nothing(self):
        self.assertEqual(self.run_sync("--dry-run"), 0)
        self.assertFalse((self.data / "pga.db").exists())
        self.assertFalse(self.state.exists())

    def test_dedup_modes(self):
        self.run_sync("--dedup", "none")
        names = [g["name"] for g in self.games()]
        self.assertEqual(len(names), 5)  # lastbrnx twice, disambiguated
        self.assertIn("lastbrnx (MAME)", names)
        self.assertIn("lastbrnx (MAME 2003-Plus)", names)
        # switching back to name dedup prunes the duplicate
        self.run_sync()
        names = [g["name"] for g in self.games()]
        self.assertEqual(len(names), 4)
        self.assertIn("lastbrnx", [n.split(" (")[0] for n in names])

    def write_lrtl(self, stem, runtime):
        logs = Path(self.tmp.name) / "logs"
        logs.mkdir(exist_ok=True)
        (logs / f"{stem}.lrtl").write_text(
            json.dumps({"version": "1.0", "runtime": runtime,
                        "last_played": "2026-12-07 09:01:09"}),
            encoding="utf-8")

    def test_playtime_filter(self):
        self.write_lrtl("lastbrnx", "0:00:45")  # under 1 min -> not added
        self.write_lrtl("Virtua Fighter 3tb (US)[RDC]", "1:18:05")
        self.run_sync()
        names = [g["name"] for g in self.games()]
        self.assertNotIn("lastbrnx", names)
        self.assertEqual(len(names), 3)  # unknown playtime kept by default
        vf = next(g for g in self.games() if g["name"].startswith("Virtua"))
        self.assertAlmostEqual(vf["playtime"], 4685 / 3600, places=6)
        # strict mode: unknown playtime also skipped -> prunes the rest
        self.run_sync("--skip-unknown-playtime")
        names = [g["name"] for g in self.games()]
        self.assertEqual(len(names), 1)
        self.assertTrue(names[0].startswith("Virtua Fighter"))
        # filter disabled -> everything back
        self.run_sync("--min-playtime", "0")
        self.assertEqual(len(self.games()), 4)

    def test_playtime_filter_before_dedup(self):
        # Most recent copy barely touched, older copy has real playtime:
        # the older copy becomes the kept entry.
        items = [
            {"path": "/a/game-v2.zip", "label": "Game",
             "core_path": "/cores/x_libretro.so", "core_name": "X (Core)",
             "crc32": "", "db_name": ""},
            {"path": "/b/game.zip", "label": "Game",
             "core_path": "/cores/x_libretro.so", "core_name": "X (Core)",
             "crc32": "", "db_name": ""},
        ]
        write_lpl(self.lpl, items)
        self.write_lrtl("game-v2", "0:00:30")
        self.write_lrtl("game", "2:00:00")
        self.run_sync()
        games = self.games()
        self.assertEqual(len(games), 1)
        yml = (self.config / "games" / f"{games[0]['configpath']}.yml").read_text()
        self.assertIn("/b/game.zip", yml)

    def start_fake_lutris(self):
        vf3 = {"name": "Virtua Fighter 3", "slug": "virtua-fighter-3",
               "year": 1999, "aliases": [],
               "coverart": None, "banner_url": None, "icon_url": None}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/cover.jpg":
                    body = b"\xff\xd8fake-jpeg"
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                query = urllib.parse.parse_qs(parsed.query).get(
                    "search", [""])[0]
                results = []
                if query == "Virtua Fighter 3":
                    result = dict(vf3)
                    result["coverart"] = (
                        f"http://127.0.0.1:{self.server.server_port}/cover.jpg")
                    results = [result]
                body = json.dumps(
                    {"count": len(results), "results": results}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/api"

    def run_sync_matched(self, api, *extra):
        argv = [
            "--lpl", str(self.lpl),
            "--lutris-data", str(self.data),
            "--lutris-config", str(self.config),
            "--state", str(self.state),
            "--retroarch", "/usr/bin/retroarch",
            "--runtime-logs", str(Path(self.tmp.name) / "logs"),
            "--lutris-api", api,
            "--no-libretro-art", "--no-launchbox-art", "--no-arcade-titles",
            "--keep-missing",
            "--init-db", *extra,
        ]
        return lrh.main(argv)

    def test_name_matching(self):
        api = self.start_fake_lutris()
        self.assertEqual(self.run_sync_matched(api), 0)
        games = {g["slug"]: g for g in self.games()}
        # "Virtua Fighter 3tb (US)[RDC]" matched via the 3tb -> 3 variant
        self.assertIn("virtua-fighter-3", games)
        vf = games["virtua-fighter-3"]
        self.assertEqual(vf["name"], "Virtua Fighter 3")
        self.assertEqual(vf["year"], 1999)
        cover = self.data / "coverart" / "virtua-fighter-3.jpg"
        self.assertTrue(cover.exists())
        # unmatched keeps ROM name/slug
        self.assertIn("lastbrnx", games)
        # second run uses the cache: no server needed
        self.assertEqual(self.run_sync_matched("http://127.0.0.1:1/api"), 0)
        self.assertIn("virtua-fighter-3",
                      {g["slug"] for g in self.games()})

    def test_name_match_migration_and_user_rename(self):
        api = self.start_fake_lutris()
        self.run_sync()  # ROM names first
        slugs = {g["slug"] for g in self.games()}
        self.assertIn("virtua-fighter-3tb-us-rdc", slugs)
        self.run_sync_matched(api)  # match applies: rename + slug move
        games = {g["slug"]: g for g in self.games()}
        self.assertIn("virtua-fighter-3", games)
        self.assertEqual(games["virtua-fighter-3"]["name"], "Virtua Fighter 3")
        yml = self.config / "games" / (
            games["virtua-fighter-3"]["configpath"] + ".yml")
        self.assertTrue(yml.exists())
        self.assertTrue(games["virtua-fighter-3"]["configpath"].startswith(
            "virtua-fighter-3-"))
        # user renames in Lutris; even a refresh must not rename it back
        conn = sqlite3.connect(str(self.data / "pga.db"))
        conn.execute("UPDATE games SET name='My VF3' WHERE slug=?",
                     ("virtua-fighter-3",))
        conn.commit(); conn.close()
        self.run_sync_matched(api, "--refresh-names")
        games = {g["slug"]: g for g in self.games()}
        self.assertEqual(games["virtua-fighter-3"]["name"], "My VF3")

    def test_working_dir_is_retroarch_dir(self):
        # lpl lives in <tmp>/playlists/, so RetroArch dir is <tmp>.
        self.lpl = Path(self.tmp.name) / "playlists" / "content_history.lpl"
        self.lpl.parent.mkdir()
        write_lpl(self.lpl, SAMPLE_ITEMS)
        self.run_sync()
        expected = str(Path(self.tmp.name))
        for game in self.games():
            self.assertEqual(game["directory"], expected)
            yml = (self.config / "games"
                   / f"{game['configpath']}.yml").read_text()
            self.assertIn(f"working_dir: '{expected}'", yml)
        # a stale ROM-directory working_dir is repaired on the next sync
        game = self.games()[0]
        yml_path = self.config / "games" / f"{game['configpath']}.yml"
        yml_path.write_text(yml_path.read_text().replace(
            f"working_dir: '{expected}'", "working_dir: '/roms/arcade'"))
        conn = sqlite3.connect(str(self.data / "pga.db"))
        conn.execute("UPDATE games SET directory='/roms/arcade' WHERE id=?",
                     (game["id"],))
        conn.commit(); conn.close()
        self.run_sync()
        self.assertIn(f"working_dir: '{expected}'", yml_path.read_text())
        repaired = next(g for g in self.games() if g["id"] == game["id"])
        self.assertEqual(repaired["directory"], expected)

    def test_libretro_thumbnails_secondary_coverart(self):
        # Fake thumbnails host: boxart only for the verbatim ROM name.
        png = b"\x89PNG\r\n\x1a\n" + b"fake"

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            do_HEAD = do_GET = None  # replaced below

            def _handle(self):
                path = urllib.parse.unquote(
                    urllib.parse.urlparse(self.path).path)
                if path.endswith("/Named_Snaps/lastbrnx.png") or \
                        path.endswith(
                        "/Named_Boxarts/Virtua Fighter 3tb (US)[RDC].png"):
                    if self.command == "HEAD":
                        self.send_response(200)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.end_headers()
                    self.wfile.write(png)
                else:
                    self.send_response(404)
                    self.end_headers()

        Handler.do_GET = Handler._handle
        Handler.do_HEAD = Handler._handle
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        base = (f"http://127.0.0.1:{server.server_port}"
                "/{system}/{kind}/{name}.png")
        argv = [
            "--lpl", str(self.lpl),
            "--lutris-data", str(self.data),
            "--lutris-config", str(self.config),
            "--state", str(self.state),
            "--retroarch", "/usr/bin/retroarch",
            "--runtime-logs", str(Path(self.tmp.name) / "logs"),
            "--no-name-match",
            "--keep-missing",
            "--no-launchbox-art", "--no-arcade-titles",
            "--thumbnails-base", base,
            "--init-db",
        ]
        self.assertEqual(lrh.main(argv), 0)
        vf = next(g for g in self.games()
                  if g["name"].startswith("Virtua Fighter"))
        cover = self.data / "coverart" / f"{vf['slug']}.jpg"
        self.assertTrue(cover.exists())
        self.assertEqual(cover.read_bytes(), png)
        # unmatched games got no art, and probes are cached in state
        state = json.loads(self.state.read_text())
        # per kind-group cache: boxarts probed for all, titles/snaps
        # only where boxart missed
        self.assertEqual(len(state["libretro_art_v3"]), 7)
        self.assertEqual(
            sum(1 for v in state["libretro_art_v3"].values() if v), 2)
        lastbrnx = next(g for g in self.games() if g["name"] == "lastbrnx")
        snap = self.data / "coverart" / f"{lastbrnx['slug']}.jpg"
        self.assertTrue(snap.exists())  # Named_Snaps fallback

    def test_missing_or_invalid_rom_removed(self):
        roms = Path(self.tmp.name) / "roms"
        cores = Path(self.tmp.name) / "cores"
        roms.mkdir(); cores.mkdir()
        (cores / "x_libretro.so").write_bytes(b"core")
        (roms / "good.zip").write_bytes(b"rom")
        (roms / "empty.zip").write_bytes(b"")
        def item(path, core="x_libretro.so"):
            return {"path": str(path), "label": "",
                    "core_path": str(cores / core),
                    "core_name": "X (Core)", "crc32": "", "db_name": ""}
        items = [
            item(roms / "good.zip"),
            item(roms / "gone.zip"),                    # rom missing
            item(roms / "empty.zip"),                   # rom empty
            item(roms / "good2.zip", "missing.so"),     # core missing
        ]
        (roms / "good2.zip").write_bytes(b"rom")
        write_lpl(self.lpl, items)
        argv = [
            "--lpl", str(self.lpl),
            "--lutris-data", str(self.data),
            "--lutris-config", str(self.config),
            "--state", str(self.state),
            "--retroarch", "/usr/bin/retroarch",
            "--runtime-logs", str(Path(self.tmp.name) / "logs"),
            "--no-name-match", "--no-libretro-art", "--no-launchbox-art", "--no-arcade-titles", "--init-db",
        ]
        self.assertEqual(lrh.main(argv), 0)
        self.assertEqual([g["name"] for g in self.games()], ["good"])
        # ROM deleted later -> managed entry removed on next sync
        (roms / "good.zip").unlink()
        self.assertEqual(lrh.main(argv), 0)
        self.assertEqual(self.games(), [])
        # --keep-missing restores add-anyway
        self.assertEqual(lrh.main(argv + ["--keep-missing"]), 0)
        self.assertEqual(len(self.games()), 4)

    def test_launchbox_boxart(self):
        jpeg = b"\xff\xd8\xff" + b"fake-jpeg"

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                path = urllib.parse.urlparse(self.path).path
                if path == "/games/results/":
                    body = (
                        '<a href="/games/details/19062-last-bronx">'
                        "<h3>Last Bronx</h3><p>Arcade</p></a>"
                        '<a href="/games/details/999-other-game">'
                        "<h3>Other Game</h3><p>Arcade</p></a>"
                    ).encode()
                    self.send_response(200); self.end_headers()
                    self.wfile.write(body)
                elif path == "/games/details/19062-last-bronx":
                    port = self.server.server_port
                    body = (
                        f'<img src="http://127.0.0.1:{port}/back.jpg" '
                        'alt="Last Bronx - Box - Back (Europe) - 1x1">'
                        f'<img src="http://127.0.0.1:{port}/front.jpg" '
                        'alt="Last Bronx - Box - Front (North America) - 1x1">'
                    ).encode()
                    self.send_response(200); self.end_headers()
                    self.wfile.write(body)
                elif path == "/front.jpg":
                    self.send_response(200); self.end_headers()
                    self.wfile.write(jpeg)
                else:
                    self.send_response(404); self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        old_site = lrh.LAUNCHBOX_SITE
        lrh.LAUNCHBOX_SITE = f"http://127.0.0.1:{server.server_port}"
        self.addCleanup(setattr, lrh, "LAUNCHBOX_SITE", old_site)
        # label carries the real title; ROM stem is the MAME shortname
        items = [{"path": "/roms/lastbrnx.zip", "label": "Last Bronx",
                  "core_path": "/cores/mame_libretro.so",
                  "core_name": "Arcade (MAME)", "crc32": "", "db_name": ""}]
        write_lpl(self.lpl, items)
        argv = [
            "--lpl", str(self.lpl),
            "--lutris-data", str(self.data),
            "--lutris-config", str(self.config),
            "--state", str(self.state),
            "--retroarch", "/usr/bin/retroarch",
            "--runtime-logs", str(Path(self.tmp.name) / "logs"),
            "--no-name-match", "--no-libretro-art", "--keep-missing",
            "--init-db",
        ]
        self.assertEqual(lrh.main(argv), 0)
        game = self.games()[0]
        cover = self.data / "coverart" / f"{game['slug']}.jpg"
        self.assertTrue(cover.exists())
        self.assertEqual(cover.read_bytes(), jpeg)

    def test_arcade_shortname_resolution(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                query = urllib.parse.parse_qs(
                    urllib.parse.urlparse(self.path).query)
                if query.get("game_name") == ["lastbrnx"]:
                    body = json.dumps({"result": [{
                        "title": "Last Bronx (Export, Revision A)",
                        "short_title": "Last Bronx",
                    }]}).encode()
                    self.send_response(200); self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404); self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        old_api = lrh.ARCADE_DB_API
        lrh.ARCADE_DB_API = f"http://127.0.0.1:{server.server_port}/api"
        self.addCleanup(setattr, lrh, "ARCADE_DB_API", old_api)
        items = [{"path": "/roms/lastbrnx.zip", "label": "",
                  "core_path": "/cores/mame_libretro.so",
                  "core_name": "Arcade (MAME)", "crc32": "", "db_name": ""}]
        write_lpl(self.lpl, items)
        argv = [
            "--lpl", str(self.lpl),
            "--lutris-data", str(self.data),
            "--lutris-config", str(self.config),
            "--state", str(self.state),
            "--retroarch", "/usr/bin/retroarch",
            "--runtime-logs", str(Path(self.tmp.name) / "logs"),
            "--no-name-match", "--no-libretro-art", "--no-launchbox-art",
            "--keep-missing", "--init-db",
        ]
        self.assertEqual(lrh.main(argv), 0)
        game = self.games()[0]
        self.assertEqual(game["name"], "Last Bronx")
        self.assertEqual(game["slug"], "last-bronx")

    def test_directory_title_fallback(self):
        # Lindbergh executables / homebrew ports: no MAME set name, but
        # the folder carries the title. Display uses it even when
        # lutris.net matching is off, and same-title copies dedupe.
        items = [
            {"path": "/roms/segacade/Virtua Fighter 5 Final Showdown "
                     "(1.000 Ver B Offline)(2015-03-25)(JPN)"
                     "[Sega Lindbergh Silver][TP]/vf5.elf",
             "label": "", "core_path": "/cores/linuxloader_libretro.so",
             "core_name": "Sega - Lindbergh (linuxloader)",
             "crc32": "", "db_name": "Sega - Lindbergh"},
            {"path": "/roms/dreamcast/[CDI] Star Wars Trilogy Arcade "
                     "v1.0.1/swta_dc_v1.0.1.cdi",
             "label": "", "core_path": "/cores/flycast_libretro.so",
             "core_name": "Sega - Dreamcast/Naomi (Flycast)",
             "crc32": "", "db_name": "Sega - Dreamcast"},
            {"path": "/roms/segacade/JQ11/App/runtime/media/arashi.exe",
             "label": "", "core_path": "/cores/linuxloader_libretro.so",
             "core_name": "Sega - Lindbergh (linuxloader)",
             "crc32": "", "db_name": ""},
            {"path": "/roms/segacade/Virtua Fighter 3tb Online (APM3)"
                     "(1.01.00)(2023-12-14)(JPN)[Sega ALLS][TP]"
                     "/JQ11/App/runtime/media/arashi.exe",
             "label": "", "core_path": "/cores/linuxloader_libretro.so",
             "core_name": "Sega - Lindbergh (linuxloader)",
             "crc32": "", "db_name": "Sega - Lindbergh"},
        ]
        write_lpl(self.lpl, items)
        argv = [
            "--lpl", str(self.lpl),
            "--lutris-data", str(self.data),
            "--lutris-config", str(self.config),
            "--state", str(self.state),
            "--retroarch", "/usr/bin/retroarch",
            "--runtime-logs", str(Path(self.tmp.name) / "logs"),
            "--no-name-match", "--no-libretro-art", "--no-launchbox-art",
            "--no-arcade-titles", "--keep-missing", "--init-db",
        ]
        self.assertEqual(lrh.main(argv), 0)
        names = sorted(g["name"] for g in self.games())
        self.assertEqual(names, [
            "Star Wars Trilogy Arcade",
            "Virtua Fighter 3tb Online",
            "Virtua Fighter 5 Final Showdown",
        ])

    def test_dead_bases_probe_formats_templates(self):
        # Regression: probe must supply every template placeholder.
        import types
        args = types.SimpleNamespace(thumbnails_base=None)
        original = lrh.urllib.request.urlopen
        lrh.urllib.request.urlopen = lambda *a, **k: (_ for _ in ()).throw(
            OSError("down"))
        try:
            dead = lrh.dead_bases(args)
        finally:
            lrh.urllib.request.urlopen = original
        self.assertEqual(dead, set(lrh.THUMBNAIL_BASES))

    def test_stale_match_cache_rematches_with_arcade_title(self):
        api = self.start_fake_lutris()
        entry = {"identity": "abc", "name": "vf3",
                 "path": "/roms/vf3.zip", "core_name": "Sega - Model 3",
                 "arcade_title": "Virtua Fighter 3"}
        state = {"name_matches": {"abc:": None}}  # cached miss, pre-title
        import types
        args = types.SimpleNamespace(
            refresh_names=False, lutris_api=api, match_threshold=0.85)
        matched, _ = lrh.resolve_matches({"abc": entry}, state, args)
        self.assertEqual(matched, 1)
        self.assertEqual(entry["match"]["slug"], "virtua-fighter-3")

    def test_limit(self):
        self.run_sync("--limit", "2")
        self.assertEqual(len(self.games()), 2)


@unittest.skipUnless(os.environ.get("RA_HISTORY_FIXTURE"),
                     "set RA_HISTORY_FIXTURE to a real content_history.lpl")
class RealFixtureTest(unittest.TestCase):
    def test_real_history(self):
        fixture = Path(os.environ["RA_HISTORY_FIXTURE"])
        raw = json.loads(fixture.read_text(encoding="utf-8"))
        expected = len({
            lrh.derive_name(i).lower() for i in raw["items"]
            if i.get("path") and i.get("core_path") not in ("", "DETECT")
        })
        # swtrilgy + swta_dc_v1.0.1 merge via directory title
        # (both Star Wars Trilogy Arcade) even with arcade titles off.
        expected -= 1
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            argv = [
                "--lpl", str(fixture),
                "--lutris-data", str(root / "data"),
                "--lutris-config", str(root / "config"),
                "--state", str(root / "state.json"),
                "--retroarch", "/usr/bin/retroarch",
                "--runtime-logs", str(root / "logs"),
                "--no-name-match",
                "--no-libretro-art", "--no-launchbox-art", "--no-arcade-titles",
            "--keep-missing",
                "--init-db",
            ]
            self.assertEqual(lrh.main(argv), 0)
            conn = sqlite3.connect(root / "data" / "pga.db")
            count = conn.execute("SELECT COUNT(*) FROM games").fetchone()[0]
            conn.close()
            self.assertEqual(count, expected)
            # idempotent
            self.assertEqual(lrh.main(argv), 0)
            conn = sqlite3.connect(root / "data" / "pga.db")
            count2 = conn.execute("SELECT COUNT(*) FROM games").fetchone()[0]
            conn.close()
            self.assertEqual(count2, expected)


if __name__ == "__main__":
    unittest.main()
