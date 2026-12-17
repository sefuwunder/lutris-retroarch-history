# lutris-retroarch-history

Mirror RetroArch's play history into Lutris. Each game in
`content_history.lpl` becomes one Lutris game on the built-in **linux**
runner, launching:

```
retroarch -L <core> <content>
```

with the exact core RetroArch last used for it. Duplicate history entries
for the same game — `lastbrnx.zip` under MAME and MAME 2003-Plus, three
copies of `vf5` — dedupe to the most recent occurrence (`--dedup path`
keeps one per content path, `--dedup none` one per path+core pair).
Managed games are filed under a **RetroArch History** category in Lutris.

Stdlib-only Python 3.9+. No dependencies.

## Usage

```sh
# defaults: ~/.config/retroarch/playlists/content_history.lpl
#           ~/.local/share/lutris/pga.db, ~/.config/lutris/games/
./lutris-retroarch-history.py

./lutris-retroarch-history.py --dry-run        # report only, write nothing
./lutris-retroarch-history.py --limit 25       # 25 most recent entries
./lutris-retroarch-history.py --no-prune       # never remove aged-out games
./lutris-retroarch-history.py --keep-missing   # keep missing-ROM games
./lutris-retroarch-history.py --dedup none     # keep same game per core
./lutris-retroarch-history.py --min-playtime 300  # require 5+ min played
./lutris-retroarch-history.py --refresh-names  # re-match lutris.net names
./lutris-retroarch-history.py --no-name-match  # keep ROM names
```

Flatpak RetroArch:

```sh
./lutris-retroarch-history.py --retroarch /usr/bin/flatpak \
    --args-prefix "run org.libretro.RetroArch"
```

Keep it current with a systemd user timer (or cron):

```ini
# ~/.config/systemd/user/lutris-retroarch-history.service
[Service]
Type=oneshot
ExecStart=%h/.local/bin/lutris-retroarch-history.py

# ~/.config/systemd/user/lutris-retroarch-history.timer
[Timer]
OnBootSec=2min
OnUnitActiveSec=1h
[Install]
WantedBy=timers.target
```

## How it behaves

- **Idempotent.** Re-running with the same history changes nothing.
- **Only its own games are touched.** Managed games are tracked in
  `~/.local/share/lutris-retroarch-history/state.json` (identity = hash of
  content path + core path). Nothing else in the library is modified or
  deleted, ever.
- **Mirror semantics.** When an entry ages out of RetroArch's rolling
  history, its Lutris game is pruned (use `--no-prune` to keep them).
  Deleting a managed game inside Lutris does not stick while the entry is
  still in the history — the next sync re-adds it.
- **Your edits survive.** In each game's YAML only the `exe:`/`args:`/
  `working_dir:` lines under `game:` are managed; env vars and other
  Lutris settings are preserved. Renaming a game in Lutris sticks (names
  are set at creation only). Broken launch lines are repaired.
- **Backups.** `pga.db` is copied to a timestamped
  `pga.db.ra-history-bak-*.db` before every write; the newest 5 are kept.
- **Names.** Playlist label if present, else filename stem (archive-member
  paths like `game.7z#game.iso` use the member name and are passed to
  RetroArch verbatim). Collisions get the core name appended
  (`lastbrnx (MAME)`), then a distinguishing directory if still tied.
- **Playtime floor.** Games whose RetroArch runtime log
  (`~/.config/retroarch/logs/*.lrtl`) shows under 1 minute played are not
  added (`--min-playtime SECONDS`, 0 disables). Games with no runtime log
  are kept unless `--skip-unknown-playtime` is passed; if the logs
  directory doesn't exist, the filter disables itself with a warning.
  Filtering runs before dedup, so a barely-touched recent copy doesn't
  shadow an older copy with real playtime. Seeded Lutris playtime comes
  from the same runtime log.
- **Missing/invalid ROMs are removed.** A game whose ROM file is gone
  (or zero-byte) or whose core is missing is not added, and any managed
  Lutris entry for it is removed on the next sync (`--keep-missing`
  restores add-anyway). Filtering runs before dedup, so a valid older
  copy of the same game still wins. If a whole drive is unmounted its
  games are removed too — they come back automatically on the next sync
  after it remounts, and pga.db is backed up before every write.
- **Working directory.** Managed games run with RetroArch's own
  directory as working dir (derived from the playlist path, e.g.
  `~/.config/retroarch`; `--working-dir` overrides), not each ROM's
  directory.
- **Arcade shortnames.** Single-token names on arcade cores (MAME,
  FBNeo, Supermodel, Naomi/Model 3/Atomiswave) are resolved to full
  titles via the [Arcade Database](https://adb.arcadeitalia.net/)
  (`lastbrnx` -> Last Bronx, `vf2` -> Virtua Fighter 2), cached in the
  state file. The full title feeds lutris.net matching, LaunchBox
  search, and thumbnail names, dedupes same-title entries, and becomes
  the display name if nothing else matches. `--no-arcade-titles`
  disables it. Executables with no MAME set name (Lindbergh
  `vf5.elf`/`arashi.exe`, homebrew ports like `swta_dc_v1.0.1.cdi`)
  fall back to their containing directory's title
  (`Virtua Fighter 5 Final Showdown (...)[TP]/vf5.elf`), which feeds
  the same display/boxart/dedup paths.
- **Real names + coverart.** Each game is matched against the
  [lutris.net games database](https://lutris.net/games): the ROM name is
  cleaned (`Virtua Fighter 3tb (US)[RDC]` -> `Virtua Fighter 3tb`, with
  search variants like `3tb` -> `3`), cryptic executable stems (`vf5.elf`)
  fall back to their containing directory's title, and a match above the
  similarity threshold (`--match-threshold`, default 0.85) supplies the
  display name, the lutris.net **slug** (so Lutris' own coverart updater
  works), year, and coverart/banner/icon downloads into Lutris' art dirs
  (`--no-coverart` to skip downloads). Two entries matching the same slug
  dedupe to the most recent. Matches are cached in the state file, so
  only new history entries touch the network; unmatched games keep their
  ROM name, and a game you rename in Lutris yourself is never renamed
  back. `--no-name-match` disables all of it. When lutris.net has no
  coverart (or no match), boxart falls back to the libretro thumbnails
  collection (`thumbnails.libretro.com`, with its GitHub mirror second;
  `Named_Boxarts`, then `Named_Titles`, then `Named_Snaps` —
  the host itself 404s everything as of Dec 2026, so an availability
  probe skips it until it recovers), matched by verbatim ROM name, label,
  and title+region variants under the game's system. Probe results are
  cached; `--no-libretro-art` disables the fallback. Third source:
  the [LaunchBox Games Database](https://gamesdb.launchbox-app.com/)
  (no public API — server-rendered search/detail pages are parsed),
  searched by matched/cleaned title with platform agreement breaking
  ties, taking the "Box - Front" image (North America preferred, then
  Europe, Japan; "Box - 3D" fallback). Order overall: lutris.net ->
  libretro boxarts -> LaunchBox box front -> libretro titles/snaps.
  `--no-launchbox-art` disables it.
- **Recency.** At creation, `lastplayed` is seeded from history order so
  Lutris' recent view mirrors RetroArch's; it is never touched afterwards
  (`--no-seed-lastplayed` disables).
- **Schema-tolerant.** The script introspects `pga.db` and only writes
  columns that exist, so older/newer Lutris versions work. If Lutris has
  never been launched, run it once first (or pass `--init-db`).
- Safe to run while Lutris is open (busy-timeout, single transaction),
  but Lutris may need a restart to display changes made behind its back.

## Tests

```sh
python3 -m unittest test_lutris_retroarch_history -v
RA_HISTORY_FIXTURE=~/.config/retroarch/playlists/content_history.lpl \
    python3 -m unittest test_lutris_retroarch_history -v
```
