#!/usr/bin/env python3
"""Maintain a set of Lutris "linux" runner games from RetroArch history.

Reads RetroArch's content_history.lpl (the rolling most-recently-played
playlist) and mirrors it into Lutris: each game becomes one Lutris game
using the built-in `linux` runner, launching

    retroarch -L <core> <content>

with the exact core RetroArch last used for it. Duplicate history entries
for the same game (same title under different cores, or copies in
different directories) are deduped to the most recent occurrence;
--dedup path|none relaxes that. Re-running is idempotent: new history
entries are added, launch lines are repaired if they drift, and managed
games whose entry has aged out of the history playlist are pruned.

Safety rules:
  * Only games this script created are ever modified or deleted. They are
    tracked in a state file (identity = hash of content path + core path)
    and filed under a Lutris category (default "RetroArch History").
    Nothing else in your library is touched.
  * pga.db is backed up (timestamped copy, newest 5 kept) before any write.
  * In each game's YAML config only the `exe:`/`args:`/`working_dir:` lines
    under `game:` are managed; any other settings you add in Lutris
    (env vars, system options, ...) are preserved.
  * Display names/slugs come from the lutris.net games database when a
    confident match exists (so coverart lookup works in Lutris), else the
    ROM name. A game you rename in Lutris yourself is never renamed back.
    Matches are cached in the state file; --refresh-names re-matches.
  * Mirror semantics: deleting a managed game inside Lutris does not stick
    while its entry is still in the history playlist -- the next sync
    re-adds it. Use --no-prune to only ever add/update.

Stdlib only. Python 3.9+.

Examples:
    # one sync with defaults
    ./lutris-retroarch-history.py

    # see what would happen
    ./lutris-retroarch-history.py --dry-run

    # only the 25 most recent entries, never prune
    ./lutris-retroarch-history.py --limit 25 --no-prune

    # RetroArch from Flatpak
    ./lutris-retroarch-history.py --retroarch /usr/bin/flatpak \
        --args-prefix "run org.libretro.RetroArch"

Run it by hand, from cron, or from a systemd timer; it is safe to run
while Lutris is open (SQLite busy-timeout + a single transaction), though
Lutris may need a restart to show library changes made behind its back.
"""

import argparse
import concurrent.futures
import difflib
import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

# --------------------------------------------------------------------------
# defaults
# --------------------------------------------------------------------------

HOME = Path.home()
DEFAULT_LPL = HOME / ".config/retroarch/playlists/content_history.lpl"
DEFAULT_RUNTIME_LOGS = HOME / ".config/retroarch/logs"
DEFAULT_LUTRIS_DATA = HOME / ".local/share/lutris"      # pga.db lives here
DEFAULT_LUTRIS_CONFIG = HOME / ".config/lutris"         # games/*.yml here
DEFAULT_STATE = HOME / ".local/share/lutris-retroarch-history/state.json"
DEFAULT_CATEGORY = "RetroArch History"
DEFAULT_LUTRIS_API = "https://lutris.net/api"
BACKUP_PREFIX = "pga.db.ra-history-bak-"
BACKUPS_KEPT = 5

# Extensions stripped when deriving a display name from a filename. Only the
# final extension is stripped, and only if it is in this set, so names like
# "Virtua Fighter 3tb (US)[RDC]" survive intact.
CONTENT_EXTS = {
    ".zip", ".7z", ".rar", ".iso", ".chd", ".cue", ".bin", ".gdi", ".cdi",
    ".gcm", ".rvz", ".wbfs", ".wad", ".nsp", ".xci", ".3ds", ".nds", ".gba",
    ".gb", ".gbc", ".sfc", ".smc", ".nes", ".md", ".gen", ".sms", ".gg",
    ".pce", ".a26", ".a78", ".lnx", ".ngp", ".ws", ".wsc", ".vb", ".z64",
    ".n64", ".v64", ".pbp", ".cso", ".elf", ".dol", ".m3u", ".lpl",
    ".wad", ".pk3", ".ipf", ".adf", ".d64", ".tap", ".tzx", ".rom",
    ".exe", ".com", ".bat", ".sh", ".xbe", ".xex", ".nro",
}


# --------------------------------------------------------------------------
# history parsing / naming
# --------------------------------------------------------------------------

def identity(path: str, core_path: str) -> str:
    """Stable identity for one history entry: content + core pair.

    The same content played with two cores (e.g. MAME vs MAME 2003-Plus)
    is two entries in the history and becomes two Lutris games.
    """
    return hashlib.sha256(f"{path}\x00{core_path}".encode()).hexdigest()[:16]


def slugify(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:60].strip("-") or "game"


def core_short_name(core_name: str, core_path: str) -> str:
    """'Sega - Dreamcast/Naomi (Flycast)' -> 'Flycast'."""
    m = re.search(r"\(([^()]*)\)\s*$", core_name or "")
    if m:
        return m.group(1).strip()
    stem = Path(core_path).stem
    return stem[: -len("_libretro")] if stem.endswith("_libretro") else stem


def derive_name(item: dict) -> str:
    label = (item.get("label") or "").strip()
    if label:
        return label
    path = item.get("path") or ""
    # RetroArch archive-member syntax: archive.7z#inner/game.iso
    member = path.split("#", 1)[1] if "#" in path else path
    name = Path(member).name
    stem, ext = os.path.splitext(name)
    if ext.lower() in CONTENT_EXTS and stem:
        name = stem
    return name.strip() or "Unknown content"


def derive_platform(item: dict) -> str:
    db_name = (item.get("db_name") or "").strip()
    if db_name:
        first = db_name.split("|")[0].strip()
        if first.lower().endswith(".lpl"):
            first = first[: -len(".lpl")]
        if first:
            return first
    core_name = (item.get("core_name") or "").strip()
    if " (" in core_name:
        return core_name.split(" (")[0].strip()
    return core_name


def derive_year(name: str):
    m = re.search(r"\((19\d\d|20\d\d)\)", name)
    return int(m.group(1)) if m else None


def parse_runtime_log(text: str) -> int | None:
    """Seconds played from a RetroArch .lrtl runtime log, or None.

    Format: {"runtime": "1:18:05", "last_played": "2026-12-07 09:01:09"}.
    """
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if isinstance(data.get("runtime_seconds"), (int, float)):
        return int(data["runtime_seconds"])
    runtime = str(data.get("runtime") or "").strip()
    parts = runtime.split(":")
    if not runtime or not all(p.isdigit() for p in parts):
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return seconds


def load_runtime_logs(logs_dir: Path) -> dict[str, int] | None:
    """Map content stem (lowercased) -> seconds played, from *.lrtl files.

    RetroArch names each runtime log after the content file stem, so all
    copies/cores of the same game share one playtime. Returns None when
    the directory does not exist (runtime logging off / never played).
    """
    if not logs_dir.is_dir():
        return None
    playtimes: dict[str, int] = {}
    for log_file in logs_dir.glob("*.lrtl"):
        try:
            seconds = parse_runtime_log(log_file.read_text(encoding="utf-8"))
        except OSError:
            continue
        if seconds is not None:
            playtimes[log_file.stem.lower()] = seconds
    return playtimes


def entry_playtime(entry: dict, playtimes: dict[str, int]) -> int | None:
    """Playtime for a history entry, trying member/archive/basename stems."""
    path = entry["path"]
    candidates = []
    if "#" in path:
        archive, member = path.split("#", 1)
        candidates += [Path(member).stem, Path(archive).stem]
    candidates.append(Path(path).stem)
    candidates.append(entry["name"])
    for stem in candidates:
        seconds = playtimes.get(stem.lower())
        if seconds is not None:
            return seconds
    return None


def load_history(lpl_path: Path, limit: int | None, skip_missing: bool,
                 dedup: str = "name", min_playtime: int = 60,
                 runtime_logs_dir: Path | None = None,
                 skip_unknown_playtime: bool = False):
    """Return (entries, warnings, dropped, skipped) -- see below.

    History order is most-recent-first; first occurrence wins. Entries
    without a usable core are skipped with a warning. Dedup modes:
      name -- one entry per game title (label/filename stem), so the same
              game under different cores or in different directories
              collapses to its most recent occurrence (default)
      path -- one entry per content path, any core
      none -- one entry per (path, core) pair
    Dropped duplicates are returned as (name, core_name) for reporting.

    Playtime filter: entries whose RetroArch runtime log (.lrtl) shows
    less than min_playtime seconds are not added (returned in skipped as
    (name, seconds-or-None)). Filtering runs before dedup, so if the most
    recent copy of a game was barely touched but an older copy has real
    playtime, the older copy is the one kept. Entries with no runtime log
    (unknown playtime) are kept unless skip_unknown_playtime is set; if
    the logs directory does not exist at all, filtering is disabled with
    a warning. min_playtime=0 disables the filter.
    """
    raw = json.loads(lpl_path.read_text(encoding="utf-8"))
    items = raw.get("items") or []
    default_core = (raw.get("default_core_path") or "").strip()
    entries: dict[str, dict] = {}
    warnings = []
    invalid: list[tuple[str, str]] = []
    invalid_paths: list[tuple[str, str]] = []
    for item in items:
        path = (item.get("path") or "").strip()
        core_path = (item.get("core_path") or "").strip() or default_core
        if not path:
            continue
        if not core_path or core_path == "DETECT":
            warnings.append(f"skipped (no core recorded): {path}")
            continue
        ident = identity(path, core_path)
        if ident in entries:
            continue
        # Missing/invalid ROM (or core): not added, and any managed
        # Lutris entry is pruned by the mirror sync. Archive-member
        # paths check the archive part. Runs before dedup, so a valid
        # older copy of the same game still wins.
        fs_path = path.split("#", 1)[0]
        reason = None
        if not os.path.exists(fs_path):
            reason = f"rom missing: {fs_path}"
        elif os.path.isfile(fs_path) and os.path.getsize(fs_path) == 0:
            reason = f"rom empty: {fs_path}"
        elif not os.path.exists(core_path):
            reason = f"core missing: {core_path}"
        exists = reason is None
        if reason and skip_missing:
            invalid.append((derive_name(item), reason))
            invalid_paths.append((derive_name(item).lower(), path))
            continue
        entries[ident] = {
            "identity": ident,
            "path": path,
            "core_path": core_path,
            "core_name": (item.get("core_name") or "").strip(),
            "name": derive_name(item),
            "label": (item.get("label") or "").strip(),
            "db_name": (item.get("db_name") or "").strip(),
            "platform": derive_platform(item),
            "exists": exists,
        }
    if invalid and not skip_missing:
        warnings.append(
            f"{len(invalid)} missing/invalid entr"
            f"{'y' if len(invalid) == 1 else 'ies'} added anyway "
            "(--keep-missing)"
        )
    # Playtime filter, before dedup (see docstring).
    skipped: list[tuple[str, int | None]] = []
    if min_playtime > 0:
        playtimes = load_runtime_logs(runtime_logs_dir or DEFAULT_RUNTIME_LOGS)
        if playtimes is None:
            warnings.append(
                f"runtime logs not found at "
                f"{runtime_logs_dir or DEFAULT_RUNTIME_LOGS} -- "
                "playtime filter disabled"
            )
        else:
            kept_entries: dict[str, dict] = {}
            for ident, entry in entries.items():
                seconds = entry_playtime(entry, playtimes)
                entry["playtime"] = seconds
                if seconds is not None and seconds < min_playtime:
                    skipped.append((entry["name"], seconds))
                    continue
                if seconds is None and skip_unknown_playtime:
                    skipped.append((entry["name"], None))
                    continue
                kept_entries[ident] = entry
            entries = kept_entries

    # Dedup: keep the most recent occurrence of each game. Identity stays
    # the kept entry's (path, core) hash, so a game already managed in
    # Lutris keeps its row; dropped duplicates become prunes.
    dropped: list[tuple[str, str]] = []
    if dedup != "none":
        seen_keys: set[str] = set()
        kept: dict[str, dict] = {}
        for ident, entry in entries.items():
            if dedup == "name":
                key = re.sub(r"\s+", " ", entry["name"].strip().lower())
            else:  # path
                key = entry["path"]
            if key in seen_keys:
                dropped.append((entry["name"], entry["core_name"]))
                # Remember dropped copies: their directories may carry
                # the real title for name matching (vf5.elf in a
                # "Virtua Fighter 5 Final Showdown" folder).
                for kept_entry in kept.values():
                    kept_key = (
                        re.sub(r"\s+", " ",
                               kept_entry["name"].strip().lower())
                        if dedup == "name" else kept_entry["path"]
                    )
                    if kept_key == key:
                        kept_entry.setdefault("alt_paths", []).append(
                            entry["path"])
                        break
                continue
            seen_keys.add(key)
            kept[ident] = entry
        entries = kept
    for entry in entries.values():
        for name_lower, path in invalid_paths:
            if name_lower == entry["name"].lower() \
                    and path not in entry.get("alt_paths", []):
                entry.setdefault("alt_paths", []).append(path)
    if limit:
        entries = dict(list(entries.items())[:limit])
    # Disambiguate display names that collide inside the managed set
    # (same content, different cores) with the core's short name.
    by_name: dict[str, list[dict]] = {}
    for e in entries.values():
        by_name.setdefault(e["name"].lower(), []).append(e)
    for group in by_name.values():
        if len(group) > 1:
            for e in group:
                e["name"] = f"{e['name']} ({core_short_name(e['core_name'], e['core_path'])})"
    # Second pass: same name AND same core from different directories
    # (e.g. three vf5 linuxloader copies) -- append the nearest ancestor
    # directory that actually differs within the colliding group.
    by_name = {}
    for e in entries.values():
        by_name.setdefault(e["name"].lower(), []).append(e)
    for group in by_name.values():
        if len(group) < 2:
            continue
        ancestors = [
            Path(e["path"].split("#", 1)[0]).parent.parts for e in group
        ]
        # Shallowest ancestor level that separates the most entries.
        tags, best = [], -1
        for depth in range(1, 9):
            candidate = [
                parts[-depth] if len(parts) >= depth else ""
                for parts in ancestors
            ]
            if len(set(candidate)) > best:
                tags, best = candidate, len(set(candidate))
            if best == len(group):
                break
        # Entries whose ancestor tag is unique keep it; the still-colliding
        # subset (same directory too, e.g. vf5.elf next to vf5.exe) falls
        # back to the full filename, then to a short identity hash.
        for _ in range(2):
            counts: dict[str, int] = {}
            for t in tags:
                counts[t] = counts.get(t, 0) + 1
            if all(c == 1 for c in counts.values()):
                break
            tags = [
                t if counts[t] == 1
                else Path(e["path"].split("#", 1)[0]).name
                for e, t in zip(group, tags)
            ]
        counts = {}
        for t in tags:
            counts[t] = counts.get(t, 0) + 1
        tags = [
            t if counts[t] == 1 else e["identity"][:6]
            for e, t in zip(group, tags)
        ]
        for e, tag in zip(group, tags):
            if tag:
                e["name"] = f"{e['name']} — {tag}"
    return entries, warnings, dropped, skipped, invalid


# --------------------------------------------------------------------------
# Lutris config YAML (minimal, preservation-friendly)
# --------------------------------------------------------------------------

def yaml_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def launch_args(entry: dict, args_prefix: str) -> str:
    parts = []
    if args_prefix:
        parts.append(args_prefix)
    parts.append("-L " + shlex.quote(entry["core_path"]))
    parts.append(shlex.quote(entry["path"]))
    return " ".join(parts)


def render_config(entry: dict, retroarch: str, args_prefix: str,
                  working_dir: str) -> str:
    return (
        "# Managed by lutris-retroarch-history: the exe/args/working_dir\n"
        "# lines under game: are synced from RetroArch history; any other\n"
        "# settings added here or in Lutris are preserved.\n"
        "game:\n"
        f"  exe: {yaml_quote(retroarch)}\n"
        f"  args: {yaml_quote(launch_args(entry, args_prefix))}\n"
        f"  working_dir: {yaml_quote(working_dir)}\n"
    )


def merge_config(existing: str, entry: dict, retroarch: str,
                 args_prefix: str, working_dir: str) -> str:
    """Update only exe/args/working_dir under game:, preserving the rest."""
    if not existing.strip():
        return render_config(entry, retroarch, args_prefix, working_dir)
    wanted = {
        "exe": retroarch,
        "args": launch_args(entry, args_prefix),
        "working_dir": working_dir,
    }
    lines = existing.splitlines()
    out: list[str] = []
    in_game = False
    game_seen = False
    done: set[str] = set()
    for line in lines:
        if re.match(r"^game:\s*$", line):
            in_game, game_seen = True, True
            out.append(line)
            continue
        if in_game and re.match(r"^\S", line):  # next top-level section
            for key, val in wanted.items():
                if key not in done:
                    out.append(f"  {key}: {yaml_quote(val)}")
                    done.add(key)
            in_game = False
        if in_game:
            m = re.match(r"^(\s+)(exe|args|working_dir):", line)
            if m:
                key = m.group(2)
                out.append(f"{m.group(1)}{key}: {yaml_quote(wanted[key])}")
                done.add(key)
                continue
        out.append(line)
    if in_game:
        for key, val in wanted.items():
            if key not in done:
                out.append(f"  {key}: {yaml_quote(val)}")
                done.add(key)
    if not game_seen:
        return render_config(entry, retroarch, args_prefix) + existing
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------
# Lutris database
# --------------------------------------------------------------------------

# Minimal schema for --init-db (fresh Lutris that has never been launched).
# Column set mirrors current Lutris; the sync itself introspects the real
# schema and only writes columns that exist, so older/newer Lutris works.
INIT_SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    id INTEGER PRIMARY KEY,
    name TEXT, sortname TEXT, slug TEXT, installer_slug TEXT,
    parent_slug TEXT, platform TEXT, runner TEXT, executable TEXT,
    directory TEXT, updated DATETIME, lastplayed INTEGER,
    installed INTEGER, installed_at INTEGER, year INTEGER,
    configpath TEXT, has_custom_banner INTEGER, has_custom_icon INTEGER,
    has_custom_coverart_big INTEGER, playtime REAL,
    service TEXT, service_id TEXT, discord_id TEXT
);
CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY,
    name TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS games_categories (
    game_id INTEGER,
    category_id INTEGER
);
"""


class LutrisDb:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.conn = sqlite3.connect(str(db_path), timeout=5.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout = 5000")
        self.game_columns = {
            r[1] for r in self.conn.execute("PRAGMA table_info(games)")
        }
        self.gc_columns = {
            r[1] for r in self.conn.execute("PRAGMA table_info(games_categories)")
        }

    def close(self):
        self.conn.close()

    def backup(self) -> Path:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        dest = self.db_path.parent / f"{BACKUP_PREFIX}{stamp}.db"
        shutil.copy2(self.db_path, dest)
        old = sorted(self.db_path.parent.glob(f"{BACKUP_PREFIX}*.db"))
        for stale in old[:-BACKUPS_KEPT]:
            stale.unlink()
        return dest

    def all_slugs(self) -> set[str]:
        return {
            r[0] for r in self.conn.execute(
                "SELECT slug FROM games WHERE slug IS NOT NULL"
            )
        }

    def get_game(self, game_id) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM games WHERE id = ?", (game_id,)
        ).fetchone()
        return dict(row) if row else None

    def insert_game(self, values: dict) -> int:
        cols = [c for c in values if c in self.game_columns]
        sql = (
            f"INSERT INTO games ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' for _ in cols)})"
        )
        cur = self.conn.execute(sql, [values[c] for c in cols])
        return cur.lastrowid

    def update_game(self, game_id: int, values: dict):
        cols = [c for c in values if c in self.game_columns]
        if not cols:
            return
        sql = (
            f"UPDATE games SET {', '.join(f'{c} = ?' for c in cols)} "
            "WHERE id = ?"
        )
        self.conn.execute(sql, [values[c] for c in cols] + [game_id])

    def delete_game(self, game_id: int):
        if "game_id" in self.gc_columns:
            self.conn.execute(
                "DELETE FROM games_categories WHERE game_id = ?", (game_id,)
            )
        self.conn.execute("DELETE FROM games WHERE id = ?", (game_id,))

    def ensure_category(self, name: str) -> int | None:
        row = self.conn.execute(
            "SELECT id FROM categories WHERE name = ?", (name,)
        ).fetchone()
        if row:
            return row[0]
        cur = self.conn.execute(
            "INSERT INTO categories (name) VALUES (?)", (name,)
        )
        return cur.lastrowid

    def link_category(self, game_id: int, category_id: int | None):
        if category_id is None or "game_id" not in self.gc_columns:
            return
        row = self.conn.execute(
            "SELECT 1 FROM games_categories "
            "WHERE game_id = ? AND category_id = ?",
            (game_id, category_id),
        ).fetchone()
        if not row:
            self.conn.execute(
                "INSERT INTO games_categories (game_id, category_id) "
                "VALUES (?, ?)",
                (game_id, category_id),
            )


# --------------------------------------------------------------------------
# state file
# --------------------------------------------------------------------------

def load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("games"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"version": 1, "games": {}}


def save_state(path: Path, state: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


# --------------------------------------------------------------------------
# lutris.net name matching
#
# ROM names ("Virtua Fighter 3tb (US)[RDC]") make poor display names and
# break Lutris' coverart lookup, which keys on the lutris.net slug. So each
# entry is matched against the Lutris games database: cleaned title ->
# search -> best-scoring result above a threshold. A match supplies the
# display name, slug, year, and coverart/banner/icon URLs. Matches (and
# non-matches) are cached in the state file, so the network is only touched
# for new history entries. Unmatched games keep their ROM name.
# --------------------------------------------------------------------------

_REGION_TOKENS = {"usa", "eur", "jpn", "pal", "ntsc", "world", "en", "jp",
                  "retail", "proper", "repack"}
_PLATFORM_TOKEN = re.compile(
    r"^(psp|psx|ps1|ps2|ps3|gba|gbc|nds|n64|snes|nes|genesis|megadrive|"
    r"dreamcast|saturn|md)(-.+)?$"
)
_VERSION_TOKEN = re.compile(
    r"^((v|ver\.?)\d+(\.\d+)*|ver\.?|rev\.?)$", re.IGNORECASE)


def clean_title(raw: str) -> str:
    """ROM name -> searchable title: drop tags, versions, region tokens."""
    title = raw.replace("_", " ").replace("-", " ")
    title = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", title)
    title = re.sub(
        r"\s+for\s+(dreamcast|psp|ps2|ps3|gamecube|saturn|snes|nes|"
        r"genesis|megadrive|n64|gba|nds)\s*$", "", title, flags=re.IGNORECASE)
    tokens = []
    for token in title.split():
        low = token.lower().strip(".,")
        if low in _REGION_TOKENS or _PLATFORM_TOKEN.match(low):
            continue
        if _VERSION_TOKEN.match(token):
            continue
        tokens.append(token.strip(".,"))
    return " ".join(tokens).strip(" -")


def normalize_title(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def title_score(query_title: str, candidate: str) -> float:
    """0..1 similarity; token order does not matter."""
    a, b = normalize_title(query_title), normalize_title(candidate)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    sorted_ratio = difflib.SequenceMatcher(
        None, " ".join(sorted(a.split())), " ".join(sorted(b.split()))
    ).ratio()
    return max(ratio, sorted_ratio)


def query_variants(title: str) -> list[str]:
    """Search queries to try, most specific first.

    lutris.net search is strict: "Virtua Fighter 3tb" finds nothing, but
    "Virtua Fighter 3" finds the game. So after the title itself, try
    digit+letter tokens reduced to digits (3tb -> 3), then the title
    minus its last token. Scoring against the full title guards accepts.
    """
    variants = [title]
    camel = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", title)
    if camel != title:
        variants.append(camel)
    reduced = " ".join(
        re.sub(r"^(\d+)[a-z]+$", r"\1", token, flags=re.IGNORECASE)
        for token in title.split()
    )
    if reduced != title:
        variants.append(reduced)
    tokens = title.split()
    if len(tokens) >= 3:
        variants.append(" ".join(tokens[:-1]))
    return variants


def lutris_search(api_base: str, query: str, cache: dict) -> list | None:
    """Search results for query, or None on network failure (not cached)."""
    if query in cache:
        return cache[query]
    url = f"{api_base}/games?{urllib.parse.urlencode({'search': query})}"
    request = urllib.request.Request(
        url, headers={"User-Agent": "lutris-retroarch-history/1.0"}
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError) as exc:
        print(f"warning: lutris.net search failed ({exc})", file=sys.stderr)
        return None
    results = data.get("results") or []
    cache[query] = results
    time.sleep(0.2)  # be polite; results are cached across runs
    return results


def best_match(results: list, title: str, threshold: float) -> dict | None:
    best, best_score = None, 0.0
    for result in results:
        names = [result.get("name") or ""]
        names += [a.get("name") or "" for a in result.get("aliases") or []]
        score = max(title_score(title, n) for n in names)
        if score > best_score:
            best, best_score = result, score
    # Short single-token titles fuzzy-match dangerously (EBOOT -> Reboot
    # scores 0.91); demand near-exact for those.
    if " " not in normalize_title(title) and len(normalize_title(title)) <= 8:
        threshold = max(threshold, 0.95)
    if best is None or best_score < threshold:
        return None
    return {
        "name": best.get("name"),
        "slug": best.get("slug"),
        "year": best.get("year"),
        "coverart": best.get("coverart") or "",
        "banner_url": best.get("banner_url") or "",
        "icon_url": best.get("icon_url") or "",
        "score": round(best_score, 3),
    }


def ancestor_titles(entry: dict) -> list[str]:
    """Real titles carried by containing directories, nearest first.

    Cryptic stems (vf5, arashi, swta_dc_v1.0.1) are executable names;
    their folders often carry the game: "Virtua Fighter 5 Final
    Showdown (...)[Sega Lindbergh Silver][TP]", "[CDI] Star Wars
    Trilogy Arcade v1.0.1". Deduped copies count too (alt_paths).
    """
    titles = []
    for path in [entry["path"], *entry.get("alt_paths", [])]:
        parent = Path(path.split("#", 1)[0]).parent
        for _ in range(6):
            cleaned = clean_title(parent.name)
            if " " in cleaned:
                if cleaned not in titles:
                    titles.append(cleaned)
                break
            if parent.parent == parent:
                break
            parent = parent.parent
    return titles


def match_entry(entry: dict, api_base: str, threshold: float,
                cache: dict) -> dict | None | str:
    """Match one entry; returns match dict, None (no match), or "error"."""
    stem_title = clean_title(entry["name"])
    titles = [stem_title]
    if entry.get("arcade_title"):
        titles = [entry["arcade_title"]]
    if " " not in stem_title:
        # Cryptic stem (vf5, arashi, lastbrnx): the containing directory
        # often carries the real title. Walk up from this copy and any
        # deduped copies, skipping generic dirs; ancestor titles are
        # tried before the stem itself.
        # If a directory carries a real title, the stem is just an
        # executable name -- matching it anyway finds coincidental
        # exact-name games (arashi.exe is VF3tb Online, not "Arashi").
        found = ancestor_titles(entry)
        if found:
            titles = found
    for title in titles:
        if not title:
            continue
        for query in query_variants(title):
            results = lutris_search(api_base, query, cache)
            if results is None:
                return "error"
            match = best_match(results, title, threshold)
            if match:
                return match
    return None


def resolve_matches(entries: dict, state: dict, args) -> tuple[int, int]:
    """Attach entry["match"] where possible; return (matched, unmatched)."""
    cache: dict = state.setdefault("name_matches", {})
    if args.refresh_names:
        cache.clear()
        state.pop("libretro_art", None)
        state.pop("libretro_art_v2", None)
        state.pop("libretro_art_v3", None)
        state.pop("launchbox_art", None)
        state.pop("launchbox_art_v2", None)
        state.pop("arcade_titles", None)
    query_cache: dict = {}
    matched = unmatched = 0
    for ident, entry in entries.items():
        hint = entry.get("arcade_title") or entry.get("dir_title") or ""
        cache_key = ident + ":" + normalize_title(hint)
        if cache_key in cache:
            entry["match"] = cache[cache_key]
        else:
            result = match_entry(entry, args.lutris_api,
                                 args.match_threshold, query_cache)
            if result == "error":
                entry["match"] = None  # retry next run; do not cache
            else:
                entry["match"] = result
                cache[cache_key] = result
        if entry.get("match"):
            matched += 1
        else:
            unmatched += 1
    return matched, unmatched


# --------------------------------------------------------------------------
# arcade shortname -> full title (Arcade Database)
#
# Arcade ROMs carry MAME set names (lastbrnx, vf2, fvipers2) that no
# title search can match. When the name is a single token and the core is
# an arcade core, resolve it via adb.arcadeitalia.net's scraper API
# (query_mame) to the full title ("Last Bronx"), which then feeds
# lutris.net matching, LaunchBox search, thumbnail names, and -- if those
# still fail -- the display name itself. Cached in the state file.
# --------------------------------------------------------------------------

ARCADE_DB_API = "https://adb.arcadeitalia.net/service_scraper.php"
_ARCADE_CORE = re.compile(r"mame|fbneo|finalburn|supermodel", re.I)


def is_arcade_shortname(entry: dict) -> bool:
    if " " in clean_title(entry["name"]):
        return False
    if _ARCADE_CORE.search(entry.get("core_name", "")):
        return True
    if entry.get("platform") == "Arcade":
        return True
    return any(tag in entry.get("db_name", "")
               for tag in ("Naomi", "Model 3", "Atomiswave", "MAME"))


def resolve_arcade_title(entry: dict, state: dict) -> str | None:
    cache: dict = state.setdefault("arcade_titles", {})
    stem = Path(entry["path"].split("#", 1)[0]).stem
    if stem in cache:
        return cache[stem]
    query = urllib.parse.urlencode(
        {"ajax": "query_mame", "game_name": stem})
    request = urllib.request.Request(
        f"{ARCADE_DB_API}?{query}",
        headers={"User-Agent": "lutris-retroarch-history/1.0",
                 "Accept-Encoding": "gzip"})
    title = None
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            data = response.read()
            if response.headers.get("Content-Encoding") == "gzip":
                import gzip
                data = gzip.decompress(data)
        result = (json.loads(data.decode("utf-8")) or {}).get("result") or []
        if result:
            title = (result[0].get("short_title")
                     or re.sub(r"\s*\([^)]*\)\s*$", "",
                               result[0].get("title") or "")).strip() or None
    except (OSError, ValueError):
        return None  # transient failure: do not cache
    cache[stem] = title
    return title


def resolve_arcade_titles(entries: dict, state: dict, args):
    todo = [e for e in entries.values() if is_arcade_shortname(e)]
    if not todo:
        return
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        titles = list(pool.map(
            lambda e: resolve_arcade_title(e, state), todo))
    for entry, title in zip(todo, titles):
        if title:
            entry["arcade_title"] = title
            print(f"  arcade title: {entry['name']} -> {title}")


def resolve_dir_titles(entries: dict):
    """Fallback title from the containing directory.

    Lindbergh/linuxloader executables (vf5.elf, arashi.exe) and
    homebrew ports (swta_dc_v1.0.1.cdi) have no MAME set name for the
    Arcade Database, but their folders carry the full title. Promote
    it so display, boxart search, and same-title dedup use it instead
    of the cryptic stem when lutris.net matching also misses.
    """
    for entry in entries.values():
        if entry.get("arcade_title"):
            continue
        if " " in entry["name"]:
            continue  # stem already reads as a title
        core = entry.get("core_name", "")
        if not (_ARCADE_CORE.search(core)
                or re.search(r"linuxloader|flycast", core, re.I)
                or entry.get("platform") == "Arcade"
                or any(tag in entry.get("db_name", "")
                       for tag in ("Naomi", "Model 3", "Atomiswave",
                                   "MAME", "Lindbergh"))):
            continue  # plain console ROM: folder is not its title
        found = [t for t in ancestor_titles(entry)
                 if sum(w.isalpha() and len(w) >= 2
                        for w in t.split()) >= 2]
        if found:
            entry["dir_title"] = found[0]
            print(f"  directory title: {entry['name']} -> {found[0]}")


def download_art(match: dict, slug: str, lutris_data: Path):
    """Fetch coverart/banner/icon into Lutris' art dirs if missing.

    Files land under the game's actual slug, so Lutris displays them and
    its own coverart updater (which keys on the lutris.net slug) can
    refresh them later. Existing files are never overwritten.
    """
    art = [
        (match.get("coverart"), lutris_data / "coverart" / f"{slug}.jpg"),
        (match.get("banner_url"), lutris_data / "banners" / f"{slug}.jpg"),
        (match.get("icon_url"), lutris_data / "icons" / f"{slug}.png"),
    ]
    for url, dest in art:
        if not url or dest.exists():
            continue
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            request = urllib.request.Request(
                url, headers={"User-Agent": "lutris-retroarch-history/1.0"}
            )
            with urllib.request.urlopen(request, timeout=20) as response:
                dest.write_bytes(response.read())
            print(f"  coverart: {dest.name} <- {url}")
        except OSError as exc:
            print(f"warning: coverart download failed for {slug} ({exc})",
                  file=sys.stderr)


# --------------------------------------------------------------------------
# libretro thumbnails (secondary coverart source)
#
# thumbnails.libretro.com hosts the libretro-thumbnails collection:
#   <base>/<System>/Named_Boxarts/<Game Name>.png
# with No-Intro/Redump-style names. As of 2026-12 the host 404s even
# canonical files, so the same collection's GitHub mirror is tried second.
# Used only when lutris.net supplied no coverart. Probe results are cached
# in the state file; --refresh-names clears the cache.
# --------------------------------------------------------------------------

THUMBNAIL_BASES = [
    "https://thumbnails.libretro.com/{system}/{kind}/{name}.png",
    "https://raw.githubusercontent.com/libretro-thumbnails/"
    "{system_underscored}/master/{kind}/{name}.png",
]
# Boxart first; title screens and snapshots fill gaps (arcade and
# homebrew often have snaps but no box).
THUMBNAIL_KINDS = ["Named_Boxarts", "Named_Titles", "Named_Snaps"]
_REGION_SUFFIXES = ["", " (USA)", " (Europe)", " (Japan)", " (World)"]


def thumbnail_systems(entry: dict) -> list[str]:
    systems: list[str] = []
    for part in entry.get("db_name", "").split("|"):
        part = part.strip()
        if part.endswith(".lpl"):
            part = part[:-4]
        if part and part not in systems:
            systems.append(part)
    if not systems:
        core = entry.get("core_name", "")
        prefix = core.split(" (")[0].strip()  # "Sega - Dreamcast/Naomi"
        if " - " in prefix:
            manufacturer, rest = prefix.split(" - ", 1)
            for sub in rest.split("/"):
                candidate = f"{manufacturer} - {sub.strip()}"
                if candidate not in systems:
                    systems.append(candidate)
        elif "MAME" in core or entry.get("platform") == "Arcade":
            systems.append("MAME")
    return systems[:3]


def thumbnail_names(entry: dict) -> list[str]:
    names: list[str] = []

    def add(name: str):
        # libretro replaces filename-illegal characters with underscores
        name = re.sub(r'[&*/:<>?\\|]', "_", name).strip()
        if name and name not in names:
            names.append(name)

    path = entry["path"]
    member = path.split("#", 1)[1] if "#" in path else path
    add(Path(member).stem)          # verbatim ROM name (No-Intro style)
    if entry.get("label"):
        add(entry["label"])
    match = entry.get("match")
    for base in [match["name"] if match else "",
                 entry.get("arcade_title", ""),
                 entry.get("dir_title", ""),
                 clean_title(entry["name"])]:
        if base:
            for suffix in _REGION_SUFFIXES:
                add(base + suffix)
    return names[:8]


# A file known to exist in the collection, used to check whether a base
# is serving at all (thumbnails.libretro.com 404s everything as of
# 2026-12; when it recovers it is used again automatically).
_THUMBNAIL_PROBE = ("Sega - Saturn", "Fighters Megamix (USA)")


def dead_bases(args) -> set:
    """Bases that failed the availability probe this run (cached)."""
    dead = getattr(args, "_dead_thumbnail_bases", None)
    if dead is not None:
        return dead
    dead = set()
    if args.thumbnails_base:
        args._dead_thumbnail_bases = dead
        return dead  # explicit override: trusted as-is
    bases = THUMBNAIL_BASES
    system, name = _THUMBNAIL_PROBE
    for base in bases:
        url = base.format(
            system=urllib.parse.quote(system),
            system_underscored=urllib.parse.quote(system.replace(" ", "_")),
            kind="Named_Boxarts",
            name=urllib.parse.quote(name),
        )
        try:
            probe = urllib.request.Request(
                url, method="HEAD",
                headers={"User-Agent": "lutris-retroarch-history/1.0"})
            with urllib.request.urlopen(probe, timeout=15):
                pass
        except OSError:
            dead.add(base)
            print(f"warning: thumbnail source unavailable, skipping: "
                  f"{url.split('/')[2]}", file=sys.stderr)
    args._dead_thumbnail_bases = dead
    return dead


def fetch_libretro_cover(entry: dict, slug: str, lutris_data: Path,
                         state: dict, args,
                         kinds: list[str] | None = None) -> bool:
    """Download boxart from libretro thumbnails if coverart is missing."""
    dest = lutris_data / "coverart" / f"{slug}.jpg"
    if dest.exists():
        return False
    cache: dict = state.setdefault("libretro_art_v3", {})
    ident = entry["identity"] + ":" + (kinds or THUMBNAIL_KINDS)[0]
    if ident in cache:
        url = cache[ident]
        candidates = [(None, url)] if url else []
    else:
        bases = [args.thumbnails_base] if args.thumbnails_base \
            else THUMBNAIL_BASES
        candidates = []
        for kind in kinds or THUMBNAIL_KINDS:
            for system in thumbnail_systems(entry):
                for name in thumbnail_names(entry):
                    for base in bases:
                        candidates.append((base, base.format(
                            system=urllib.parse.quote(system),
                            system_underscored=urllib.parse.quote(
                                system.replace(" ", "_")),
                            kind=kind,
                            name=urllib.parse.quote(name),
                        )))
    for base, url in candidates:
        if base is not None and base in dead_bases(args):
            continue
        try:
            probe = urllib.request.Request(
                url, method="HEAD",
                headers={"User-Agent": "lutris-retroarch-history/1.0"})
            with urllib.request.urlopen(probe, timeout=15):
                pass
            request = urllib.request.Request(
                url, headers={"User-Agent": "lutris-retroarch-history/1.0"})
            with urllib.request.urlopen(request, timeout=15) as response:
                data = response.read()
        except OSError:
            continue
        if not data.startswith(b"\x89PNG"):
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        cache[ident] = url
        print(f"  coverart: {dest.name} <- {url}")
        return True
    cache[ident] = None
    return False


# --------------------------------------------------------------------------
# LaunchBox Games Database (third coverart source)
#
# gamesdb.launchbox-app.com has no public API; search and detail pages are
# server-rendered HTML. Search by title, score results like lutris.net
# matching (platform agreement breaks ties), then take the detail page's
# "Box - Front" image from images.launchbox-app.com. Results cached in
# the state file; --refresh-names clears.
# --------------------------------------------------------------------------

LAUNCHBOX_SITE = "https://gamesdb.launchbox-app.com"


def launchbox_platforms(entry: dict) -> list[str]:
    platforms = []
    for system in thumbnail_systems(entry):
        name = system.replace(" - ", " ")
        name = name.replace("PlayStation", "Playstation")
        if name == "MAME":
            name = "Arcade"
        if name not in platforms:
            platforms.append(name)
    return platforms


def launchbox_fetch(url: str) -> str | None:
    request = urllib.request.Request(
        url, headers={"User-Agent": "lutris-retroarch-history/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.read().decode("utf-8", "replace")
    except OSError:
        return None


def launchbox_search(title: str) -> list[dict]:
    query = urllib.parse.urlencode({"title": title})
    html = launchbox_fetch(f"{LAUNCHBOX_SITE}/games/results/?{query}")
    if not html:
        return []
    results = []
    pattern = re.compile(
        r'/games/details/(\d+)-([a-z0-9-]+)"[^>]*>.*?<h3[^>]*>([^<]+)</h3>'
        r'(.{0,300})', re.S)
    for m in pattern.finditer(html):
        platform = re.sub(r"<[^>]+>", " ", m.group(4)).strip()
        results.append({
            "id": m.group(1), "slug": m.group(2),
            "title": m.group(3).strip(),
            "platform": re.sub(r"\s+", " ", platform),
        })
    return results


def launchbox_box_front(detail_html: str) -> str | None:
    images = []
    for m in re.finditer(
            r'<img[^>]+src="(https?://[^"]+\.(?:jpg|png))"'
            r'[^>]*alt="([^"]*)"', detail_html):
        images.append((m.group(2), m.group(1).replace(
            "images.launchbox-app.com//", "images.launchbox-app.com/")))
    for m in re.finditer(
            r'<img[^>]+alt="([^"]*)"[^>]*src="'
            r'(https?://[^"]+\.(?:jpg|png))"', detail_html):
        images.append((m.group(1), m.group(2).replace(
            "images.launchbox-app.com//", "images.launchbox-app.com/")))
    def pick(pattern):
        for region in ("North America", "United States", "Europe",
                       "Japan", ""):
            for alt, url in images:
                if re.search(pattern, alt, re.I) and region in alt:
                    return url
        return None
    return pick(r"Box - Front") or pick(r"Box - 3D")


def fetch_launchbox_cover(entry: dict, slug: str, lutris_data: Path,
                          state: dict, args) -> bool:
    dest = lutris_data / "coverart" / f"{slug}.jpg"
    if dest.exists():
        return False
    cache: dict = state.setdefault("launchbox_art_v2", {})
    ident = entry["identity"]
    if ident in cache:
        url = cache[ident]
        if not url:
            return False
    else:
        url = None
        titles = []
        match = entry.get("match")
        for title in [match["name"] if match else "",
                      entry.get("arcade_title", ""),
                      entry.get("dir_title", ""),
                      clean_title(entry["name"]),
                      entry.get("label", "")]:
            if title and title not in titles:
                titles.append(title)
        platforms = launchbox_platforms(entry)
        for title in titles:
            best, best_score = None, 0.0
            for result in launchbox_search(title):
                score = title_score(title, result["title"])
                if result["platform"] in platforms:
                    score += 0.1
                if score > best_score:
                    best, best_score = result, score
            if best and best_score >= args.match_threshold:
                detail = launchbox_fetch(
                    f"{LAUNCHBOX_SITE}/games/details/"
                    f"{best['id']}-{best['slug']}")
                if detail:
                    url = launchbox_box_front(detail)
                if url:
                    break
        cache[ident] = url
        if not url:
            return False
    try:
        request = urllib.request.Request(
            url, headers={"User-Agent": "lutris-retroarch-history/1.0"})
        with urllib.request.urlopen(request, timeout=20) as response:
            data = response.read()
    except OSError:
        return False
    if not (data.startswith(b"\xff\xd8") or data.startswith(b"\x89PNG")):
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    print(f"  coverart: {dest.name} <- {url} (LaunchBox)")
    return True


# --------------------------------------------------------------------------
# sync
# --------------------------------------------------------------------------

def unique_slug(base: str, taken: set[str], ident: str) -> str:
    if base not in taken:
        return base
    candidate = f"{base}-ra-{ident[:6]}"
    n = 2
    while candidate in taken:
        candidate = f"{base}-ra-{ident[:6]}-{n}"
        n += 1
    return candidate


def sync(args) -> int:
    lpl_path = Path(args.lpl).expanduser()
    if not lpl_path.exists():
        print(f"error: history playlist not found: {lpl_path}", file=sys.stderr)
        print("hint: play something in RetroArch first, or pass --lpl",
              file=sys.stderr)
        return 2

    lutris_data = Path(args.lutris_data).expanduser()
    lutris_config = Path(args.lutris_config).expanduser()
    games_dir = lutris_config / "games"
    db_path = lutris_data / "pga.db"
    state_path = Path(args.state).expanduser()

    if not db_path.exists() and not args.init_db:
        print(f"error: Lutris database not found: {db_path}", file=sys.stderr)
        print("hint: launch Lutris once so it creates its library, "
              "or pass --init-db", file=sys.stderr)
        return 2

    entries, warnings, dropped, skipped, invalid = load_history(
        lpl_path, args.limit, not args.keep_missing, args.dedup,
        min_playtime=args.min_playtime,
        runtime_logs_dir=Path(args.runtime_logs).expanduser(),
        skip_unknown_playtime=args.skip_unknown_playtime,
    )
    for w in warnings:
        print(f"warning: {w}", file=sys.stderr)
    for name, seconds in dict.fromkeys(skipped):
        if seconds is None:
            print(f"  skipped: {name} (no runtime log)")
        else:
            print(f"  skipped: {name} (playtime {seconds}s < {args.min_playtime}s)")
    for name, core_name in dropped:
        print(f"  deduped: {name} [{core_name}] (kept most recent)")
    for name, reason in dict.fromkeys(invalid):
        print(f"  removed: {name} ({reason})")

    retroarch = args.retroarch or shutil.which("retroarch") or "retroarch"
    # Runner working directory: RetroArch's own directory (derived from
    # the playlist location), not each ROM's directory.
    if args.working_dir:
        working_dir = str(Path(args.working_dir).expanduser())
    elif lpl_path.parent.name == "playlists":
        working_dir = str(lpl_path.parent.parent)
    else:
        working_dir = str(lpl_path.parent)
    state = load_state(state_path)
    managed: dict = state["games"]

    if not args.no_arcade_titles:
        resolve_arcade_titles(entries, state, args)
    resolve_dir_titles(entries)
    # Same resolved title = same game (swtrilgy via Arcade Database,
    # swta_dc_v1.0.1 via its folder): keep the most recent.
    seen_titles: set[str] = set()
    for ident in list(entries):
        title = (entries[ident].get("arcade_title")
                 or entries[ident].get("dir_title"))
        if title and normalize_title(title) in seen_titles:
            print(f"  deduped: {entries[ident]['name']} "
                  f"(same game as {title})")
            del entries[ident]
        elif title:
            seen_titles.add(normalize_title(title))

    if not args.no_name_match:
        matched, unmatched = resolve_matches(entries, state, args)
        print(f"name matching: {matched} matched on lutris.net, "
              f"{unmatched} unmatched (ROM name kept)")
        # Same lutris.net slug = same game (vstrik3 + vstrik3c): keep the
        # most recent, like title dedup. The other becomes a prune.
        seen_slugs: set[str] = set()
        for ident in list(entries):
            match = entries[ident].get("match")
            if match and match["slug"] in seen_slugs:
                print(f"  deduped: {entries[ident]['name']} "
                      f"(same game as {match['name']})")
                del entries[ident]
            elif match:
                seen_slugs.add(match["slug"])

    def display_name(entry: dict) -> str:
        match = entry.get("match")
        if match:
            return match["name"]
        return (entry.get("arcade_title") or entry.get("dir_title")
                or entry["name"])

    if args.dry_run:
        # Read-only pass: report what a real run would do.
        existing_ids = set(managed)
        adds = [e for i, e in entries.items() if i not in existing_ids]
        prunes = [g for i, g in managed.items() if i not in entries]
        print(f"dry run: {len(entries)} history entries, "
              f"{len(managed)} managed games")
        for e in adds:
            label = display_name(e)
            if label != e["name"]:
                label += f"  (rom: {e['name']})"
            print(f"  would add:    {label}  [{e['platform']}]")
        if not args.no_prune:
            for g in prunes:
                print(f"  would prune:  {g.get('name', g.get('slug', '?'))}")
        print(f"dry run: {len(adds)} to add, "
              f"{0 if args.no_prune else len(prunes)} to prune, "
              f"{len(entries) - len(adds)} already managed")
        return 0

    lutris_data.mkdir(parents=True, exist_ok=True)
    games_dir.mkdir(parents=True, exist_ok=True)
    if args.init_db and not db_path.exists():
        conn = sqlite3.connect(str(db_path))
        conn.executescript(INIT_SCHEMA)
        conn.commit()
        conn.close()

    db = LutrisDb(db_path)
    added, updated, pruned, unchanged = [], [], [], 0
    slug_renamed: set[str] = set()
    try:
        backup_path = db.backup()
        taken_slugs = db.all_slugs()
        category_id = db.ensure_category(args.category) if args.category else None
        now = int(time.time())
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        with db.conn:  # single transaction
            for index, (ident, entry) in enumerate(entries.items()):
                record = managed.get(ident)
                row = db.get_game(record["game_id"]) if record else None
                # Guard against game-id reuse: the row must still be ours.
                if row and record and row.get("configpath") != record.get("configpath"):
                    row = None

                match = entry.get("match")
                if row is None:
                    base_slug = match["slug"] if match \
                        else slugify(display_name(entry))
                    slug = unique_slug(base_slug, taken_slugs, ident)
                    taken_slugs.add(slug)
                    configpath = f"{slug}-{now}"
                    n = 1
                    while (games_dir / f"{configpath}.yml").exists():
                        n += 1
                        configpath = f"{slug}-{now}-{n}"
                    (games_dir / f"{configpath}.yml").write_text(
                        render_config(entry, retroarch, args.args_prefix,
                                      working_dir),
                        encoding="utf-8",
                    )
                    values = {
                        "name": display_name(entry),
                        "sortname": display_name(entry),
                        "slug": slug,
                        "platform": entry["platform"],
                        "runner": "linux",
                        "executable": retroarch,
                        "directory": working_dir,
                        "updated": now_str,
                        # Seed recency so Lutris' recent view mirrors
                        # history order; never touched again after this.
                        "lastplayed": (now - index * 60)
                        if args.seed_lastplayed else None,
                        "installed": 1,
                        "installed_at": now,
                        "year": (match or {}).get("year")
                        or derive_year(entry["name"]),
                        "configpath": configpath,
                        # Seed from the RetroArch runtime log (hours);
                        # Lutris tracks it from here.
                        "playtime": (entry.get("playtime") or 0) / 3600,
                    }
                    game_id = db.insert_game(values)
                    db.link_category(game_id, category_id)
                    managed[ident] = {
                        "game_id": game_id,
                        "slug": slug,
                        "configpath": configpath,
                        "name": display_name(entry),
                        "path": entry["path"],
                        "core_path": entry["core_path"],
                    }
                    added.append(display_name(entry))
                else:
                    # Apply a lutris.net match to an existing game: rename
                    # (only if the user has not renamed it themselves --
                    # current name still equals the name we last applied)
                    # and move to the database slug so Lutris' coverart
                    # updater can find it. Config file follows the slug.
                    if match and row.get("slug") != match["slug"] \
                            and match["slug"] not in taken_slugs:
                        old_configpath = record["configpath"]
                        suffix = old_configpath[len(record["slug"]):]
                        new_configpath = f"{match['slug']}{suffix}"
                        old_file = games_dir / f"{old_configpath}.yml"
                        if old_file.exists():
                            old_file.replace(games_dir / f"{new_configpath}.yml")
                        taken_slugs.discard(record["slug"])
                        taken_slugs.add(match["slug"])
                        record["slug"] = match["slug"]
                        record["configpath"] = new_configpath
                        db.update_game(record["game_id"], {
                            "slug": match["slug"],
                            "configpath": new_configpath,
                            "updated": now_str,
                        })
                        row = db.get_game(record["game_id"])
                        slug_renamed.add(ident)
                    config_file = games_dir / f"{record['configpath']}.yml"
                    existing = (
                        config_file.read_text(encoding="utf-8")
                        if config_file.exists() else ""
                    )
                    merged = merge_config(
                        existing, entry, retroarch, args.args_prefix,
                        working_dir,
                    )
                    changed = merged != existing or ident in slug_renamed
                    if changed:
                        config_file.write_text(merged, encoding="utf-8")
                    fixes = {}
                    if row.get("runner") != "linux":
                        fixes["runner"] = "linux"
                    if row.get("executable") != retroarch:
                        fixes["executable"] = retroarch
                    if not row.get("installed"):
                        fixes["installed"] = 1
                    if row.get("directory") != working_dir:
                        fixes["directory"] = working_dir
                    if row.get("name") == record.get("name") \
                            and row.get("name") != display_name(entry):
                        fixes["name"] = display_name(entry)
                        fixes["sortname"] = display_name(entry)
                        record["name"] = display_name(entry)
                    if match and match.get("year") and not row.get("year"):
                        fixes["year"] = match["year"]
                    if fixes:
                        fixes["updated"] = now_str
                        db.update_game(record["game_id"], fixes)
                        changed = True
                    db.link_category(record["game_id"], category_id)
                    if changed:
                        updated.append(display_name(entry))
                    else:
                        unchanged += 1

            if not args.no_prune:
                for ident in [i for i in managed if i not in entries]:
                    record = managed.pop(ident)
                    row = db.get_game(record["game_id"])
                    if row and row.get("configpath") == record.get("configpath"):
                        db.delete_game(record["game_id"])
                        config_file = games_dir / f"{record['configpath']}.yml"
                        config_file.unlink(missing_ok=True)
                        pruned.append(record.get("name", record.get("slug", "?")))
                    # else: already gone from Lutris; just forget it.
    finally:
        db.close()

    if not args.no_coverart:
        jobs = []
        for ident, entry in entries.items():
            record = managed.get(ident)
            if record:
                jobs.append((entry, record["slug"]))
        def fetch_art(job):
            entry, slug = job
            match = entry.get("match")
            if match and not args.no_name_match:
                download_art(match, slug, lutris_data)
            if not args.no_libretro_art:
                fetch_libretro_cover(entry, slug, lutris_data, state, args,
                                     kinds=["Named_Boxarts"])
            if not args.no_launchbox_art:
                fetch_launchbox_cover(entry, slug, lutris_data, state, args)
            if not args.no_libretro_art:
                fetch_libretro_cover(entry, slug, lutris_data, state, args,
                                     kinds=["Named_Titles", "Named_Snaps"])
        if not args.no_libretro_art:
            dead_bases(args)  # probe once, before threads race on it
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(fetch_art, jobs))

    save_state(state_path, state)
    print(f"backup: {backup_path}")
    for name in added:
        print(f"  added:   {name}")
    for name in updated:
        print(f"  updated: {name}")
    for name in pruned:
        print(f"  pruned:  {name}")
    print(f"sync complete: {len(added)} added, {len(updated)} updated, "
          f"{len(pruned)} pruned, {unchanged} unchanged "
          f"({len(entries)} history entries)")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        description="Mirror RetroArch content history into Lutris as "
                    "'linux' runner games (retroarch -L <core> <content>)."
    )
    p.add_argument("--lpl", default=str(DEFAULT_LPL),
                   help=f"content_history.lpl path (default {DEFAULT_LPL})")
    p.add_argument("--lutris-data", default=str(DEFAULT_LUTRIS_DATA),
                   help=f"Lutris data dir holding pga.db (default {DEFAULT_LUTRIS_DATA})")
    p.add_argument("--lutris-config", default=str(DEFAULT_LUTRIS_CONFIG),
                   help=f"Lutris config dir holding games/*.yml (default {DEFAULT_LUTRIS_CONFIG})")
    p.add_argument("--state", default=str(DEFAULT_STATE),
                   help=f"managed-games state file (default {DEFAULT_STATE})")
    p.add_argument("--retroarch", default=None,
                   help="retroarch executable (default: found on PATH)")
    p.add_argument("--args-prefix", default="",
                   help="extra args inserted before -L, e.g. "
                        "'run org.libretro.RetroArch' for Flatpak")
    p.add_argument("--category", default=DEFAULT_CATEGORY,
                   help=f"Lutris category for managed games (default "
                        f"'{DEFAULT_CATEGORY}'; empty string disables)")
    p.add_argument("--limit", type=int, default=None,
                   help="only mirror the N most recent history entries")
    p.add_argument("--dedup", choices=["name", "path", "none"], default="name",
                   help="collapse duplicate history entries, keeping the "
                        "most recent: name = one entry per game title "
                        "(default), path = one per content path, "
                        "none = one per (path, core) pair")
    p.add_argument("--min-playtime", type=int, default=60,
                   help="do not add games whose RetroArch runtime log "
                        "shows less than this many seconds played "
                        "(default 60; 0 disables the filter)")
    p.add_argument("--runtime-logs", default=str(DEFAULT_RUNTIME_LOGS),
                   help=f"RetroArch runtime logs dir holding *.lrtl "
                        f"(default {DEFAULT_RUNTIME_LOGS})")
    p.add_argument("--skip-unknown-playtime", action="store_true",
                   help="also skip games with no runtime log (unknown "
                        "playtime); by default only proven-short playtime "
                        "is filtered")
    p.add_argument("--no-name-match", action="store_true",
                   help="do not match names against the lutris.net games "
                        "database; display names stay ROM names")
    p.add_argument("--refresh-names", action="store_true",
                   help="discard cached lutris.net matches and re-match "
                        "every entry")
    p.add_argument("--match-threshold", type=float, default=0.85,
                   help="minimum title similarity (0..1) to accept a "
                        "lutris.net match (default 0.85)")
    p.add_argument("--lutris-api", default=DEFAULT_LUTRIS_API,
                   help=f"lutris.net API base (default {DEFAULT_LUTRIS_API})")
    p.add_argument("--working-dir", default=None,
                   help="runner working directory for managed games "
                        "(default: RetroArch's directory, derived from "
                        "the playlist path, e.g. ~/.config/retroarch)")
    p.add_argument("--no-libretro-art", action="store_true",
                   help="do not use libretro thumbnails "
                        "(thumbnails.libretro.com) as a secondary "
                        "coverart source")
    p.add_argument("--no-arcade-titles", action="store_true",
                   help="do not resolve arcade shortnames (lastbrnx) to "
                        "full titles via the Arcade Database")
    p.add_argument("--no-launchbox-art", action="store_true",
                   help="do not use the LaunchBox Games Database "
                        "(gamesdb.launchbox-app.com) as a boxart source")
    p.add_argument("--thumbnails-base", default=None,
                   help="override libretro thumbnails URL template with "
                        "{system}/{kind}/{name} placeholders")
    p.add_argument("--no-coverart", action="store_true",
                   help="do not download coverart/banner/icon for matched "
                        "games (Lutris can still fetch it by slug)")
    p.add_argument("--no-prune", action="store_true",
                   help="never remove managed games that left the history")
    p.add_argument("--keep-missing", action="store_true",
                   help="keep games whose ROM or core is missing/invalid; "
                        "by default they are not added and any managed "
                        "Lutris entry is removed")
    p.add_argument("--skip-missing", action="store_true",
                   help="(deprecated: now the default)")
    p.add_argument("--no-seed-lastplayed", dest="seed_lastplayed",
                   action="store_false",
                   help="do not seed lastplayed from history order at creation")
    p.add_argument("--init-db", action="store_true",
                   help="create pga.db with a minimal schema if Lutris has "
                        "never been launched")
    p.add_argument("--dry-run", action="store_true",
                   help="report what would change; write nothing")
    args = p.parse_args(argv)
    return sync(args)


if __name__ == "__main__":
    sys.exit(main())
