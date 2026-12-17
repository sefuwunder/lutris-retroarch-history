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
  * Game names/platforms are set at creation and never enforced afterwards,
    so renaming a game in Lutris sticks.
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
    missing = 0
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
        # Existence check only makes sense for plain paths; archive-member
        # paths check the archive part.
        fs_path = path.split("#", 1)[0]
        exists = os.path.exists(fs_path)
        if not exists:
            missing += 1
            if skip_missing:
                continue
        entries[ident] = {
            "identity": ident,
            "path": path,
            "core_path": core_path,
            "core_name": (item.get("core_name") or "").strip(),
            "name": derive_name(item),
            "platform": derive_platform(item),
            "exists": exists,
        }
    if missing and not skip_missing:
        warnings.append(
            f"{missing} content path(s) not currently on disk "
            "(unmounted drive?) -- added anyway; see --skip-missing"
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
                continue
            seen_keys.add(key)
            kept[ident] = entry
        entries = kept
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
    return entries, warnings, dropped, skipped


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


def render_config(entry: dict, retroarch: str, args_prefix: str) -> str:
    working_dir = str(Path(entry["path"].split("#", 1)[0]).parent)
    return (
        "# Managed by lutris-retroarch-history: the exe/args/working_dir\n"
        "# lines under game: are synced from RetroArch history; any other\n"
        "# settings added here or in Lutris are preserved.\n"
        "game:\n"
        f"  exe: {yaml_quote(retroarch)}\n"
        f"  args: {yaml_quote(launch_args(entry, args_prefix))}\n"
        f"  working_dir: {yaml_quote(working_dir)}\n"
    )


def merge_config(existing: str, entry: dict, retroarch: str, args_prefix: str) -> str:
    """Update only exe/args/working_dir under game:, preserving the rest."""
    if not existing.strip():
        return render_config(entry, retroarch, args_prefix)
    working_dir = str(Path(entry["path"].split("#", 1)[0]).parent)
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

    entries, warnings, dropped, skipped = load_history(
        lpl_path, args.limit, args.skip_missing, args.dedup,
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

    retroarch = args.retroarch or shutil.which("retroarch") or "retroarch"
    state = load_state(state_path)
    managed: dict = state["games"]

    if args.dry_run:
        # Read-only pass: report what a real run would do.
        existing_ids = set(managed)
        adds = [e for i, e in entries.items() if i not in existing_ids]
        prunes = [g for i, g in managed.items() if i not in entries]
        print(f"dry run: {len(entries)} history entries, "
              f"{len(managed)} managed games")
        for e in adds:
            print(f"  would add:    {e['name']}  [{e['platform']}]")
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

                if row is None:
                    slug = unique_slug(slugify(entry["name"]), taken_slugs, ident)
                    taken_slugs.add(slug)
                    configpath = f"{slug}-{now}"
                    n = 1
                    while (games_dir / f"{configpath}.yml").exists():
                        n += 1
                        configpath = f"{slug}-{now}-{n}"
                    (games_dir / f"{configpath}.yml").write_text(
                        render_config(entry, retroarch, args.args_prefix),
                        encoding="utf-8",
                    )
                    values = {
                        "name": entry["name"],
                        "sortname": entry["name"],
                        "slug": slug,
                        "platform": entry["platform"],
                        "runner": "linux",
                        "executable": retroarch,
                        "directory": str(
                            Path(entry["path"].split("#", 1)[0]).parent
                        ),
                        "updated": now_str,
                        # Seed recency so Lutris' recent view mirrors
                        # history order; never touched again after this.
                        "lastplayed": (now - index * 60)
                        if args.seed_lastplayed else None,
                        "installed": 1,
                        "installed_at": now,
                        "year": derive_year(entry["name"]),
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
                        "name": entry["name"],
                        "path": entry["path"],
                        "core_path": entry["core_path"],
                    }
                    added.append(entry["name"])
                else:
                    config_file = games_dir / f"{record['configpath']}.yml"
                    existing = (
                        config_file.read_text(encoding="utf-8")
                        if config_file.exists() else ""
                    )
                    merged = merge_config(
                        existing, entry, retroarch, args.args_prefix
                    )
                    changed = merged != existing
                    if changed:
                        config_file.write_text(merged, encoding="utf-8")
                    fixes = {}
                    if row.get("runner") != "linux":
                        fixes["runner"] = "linux"
                    if row.get("executable") != retroarch:
                        fixes["executable"] = retroarch
                    if not row.get("installed"):
                        fixes["installed"] = 1
                    if fixes:
                        fixes["updated"] = now_str
                        db.update_game(record["game_id"], fixes)
                        changed = True
                    db.link_category(record["game_id"], category_id)
                    if changed:
                        updated.append(entry["name"])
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
    p.add_argument("--no-prune", action="store_true",
                   help="never remove managed games that left the history")
    p.add_argument("--skip-missing", action="store_true",
                   help="skip entries whose content file is not on disk")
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
