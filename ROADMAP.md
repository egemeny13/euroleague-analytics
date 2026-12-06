# Roadmap

Where the project stands and what is still open. Decisions and their conditions
are in `DECISIONS.md`; the rules are in `CLAUDE.md`. The phase-by-phase history
(Phases 0–8, Orders 1–9, R-1 to R-14, Blocks B–E) was removed on 2026-10-06
(Decision 90); read it with `git show 45d3040:ROADMAP.md`, and the per-phase
reports in `docs/`.

Keep this file short: current state, open work, and gates. When an item is done,
delete it and, if it changed what the system does, record it in `DECISIONS.md`.

---

## Current state — 2026-10-06

- **MCP server:** 17 read-only `el_` tools in the repository (Decision 93;
  list in `docs/SCOPE.md`); the hosted release still has fourteen pending approval.
  The original surface is served over stdio and hosted
  StreamableHTTP on Fly (`euroleague-analytics-mcp`), OAuth through Auth0,
  open to public sign-in since 2026-09-02.
- **Hot warehouse (Supabase free tier):** E2024 and E2025 complete; E2026 loading
  nightly through `.github/workflows/e2026-live.yml` (first game 2026-09-24).
  Games that fail an invariant are quarantined and excluded by default.
- **Archive (Supabase Storage):** every season the API serves, E2007–E2026,
  immutable and checksummed (Decisions 7, 9, 52). Archived is not loaded:
  E2007–E2023 are not queryable in the hosted warehouse.
- **Local warehouse:** E2020–E2025 in schema `warehouse` on the disposable
  database, for local projects (Decisions 84, 85).
- **Launch:** public on 2026-09-16; website at `euroleague.egemenyucelen.me`
  (GitHub Pages, `site/`), Turkish page at `/tr/`. Media lives in the
  [launch repository](https://github.com/egemeny13/euroleague-analytics-launch)
  (Decision 47).
- **Deploys:** a push to `master` deploys the MCP server (`ci.yml`, behind the
  test job) and republishes the site when `site/**` changes (`pages.yml`).

## Open work

### Owner-requested analytics expansion (2026-10-08)

Decision 93 and `docs/superpowers/plans/2026-10-08-mcp-analytics-expansion.md`.
Local implementation verified: season prompt, standings, shot profile,
opt-in advanced player rates and game logs; 1,778 offline tests and the guarded
local PostgreSQL validations pass. Up/down/up, actual handler calls and reader grants
passed; official-score/log and shot populations reconciled over complete seasons.
Independent-review AS/and-one repairs pass real-game regressions and a full
732-game source walk; ambiguous annotations are disclosed rather than dropped.
The same independent reviewer confirmed both P1 repairs and found no new
verified defect. Open: approve/apply migrations 0030-0032, then release the branch.
Historical E2024/E2025 progress remains blocked on a truthful successful-load
timestamp: preflight found no historical application records. The backfill was
rehearsed with synthetic recorded loads; production dates were not fabricated.

### Found by live tool tests (2026-12-06)

- The MCP's database still lacks `v_standings`, `v_shot_profile` and
  `v_player_game_log`, so `el_get_standings`, `el_get_shot_profile` and
  `el_get_game_log` fail. This is the "apply migrations 0030-0032" item above;
  priority raised, since standings block several planned uses.
- A player name with Turkish letters ("Şanlı") fails with a UTF-8 surrogate
  error, while "Sanli" works. Cause unverified (client stdin or server).
  Fold diacritics in the resolver either way.
- The clutch team response puts clutch-only ratings (7 games) next to
  season-scope fields (13 games) in one row. Label the scope per field or
  split them.
- `el_get_referee_stats` has no sort, minimum-games filter or league
  baseline; it returns all 62 rows.
- Current-season bios (height, birth date, country) are empty for E2026.
- No future fixtures in the warehouse (games from the next round return 0 rows);
  a schedule ingest is needed for countdowns and "tonight" features.
- `v_team_game_log` is also missing (`el_get_game_log` with a team fails).
- `age_on_season_start` looks one year low (e.g. a player born 1995-12-12
  shows 28 for E2025; he was 29 on 2025-10-01). Check the reference date.
- One observed load landed about 38 h after the last game; a post-buzzer
  ingest is needed if the platform wants data about 20 minutes after games.
- Possession `duration_seconds` runs from the possession's first event to its
  last, so most rows read 0 s. Add a real length (previous possession's end
  to this one's end) or rename the field.


### Needs verification now

1. **Fly idle sleep never happens (Decisions 86, 89, 91).**
   - **What failed.** Neither `suspend` nor `stop` took effect. The
     `cordon`/`uncordon` cycle came every ~6 min, with or without the health
     check. 89 and 91 are both reverted, and `suspend` is back in `fly.toml`.
   - **Owner's call.** Either approve a machine clone to another host, or post
     on the Fly forum with the evidence in 89 and 91.
   - **Cost meanwhile.** The machine runs always-on, about $2 a month.
   - **How to check.** Read the event log with `python scripts/fly_read.py`.
2. **E2026 foul codes (Decision 88).** Re-measure the three new codes as games
   arrive; `CMT1` rests on two clean cases. An unknown code stops the rebuild by
   design.

### Owner decisions waiting

- **Permission rules under bypass mode** (Decision 87): options 1–3.
- **Free-throw multiple-award split** (Decision 77): whether short trips holding
  two awards are split, which changes whether a technical free throw ends a
  possession.
- **Decision 88 review:** classified by Claude from measurement, not yet reviewed
  by the owner.

### Phase 9 — external judgement (the one open phase)

`CONTEXT.md` puts one goal first: would a club's analytics staff respect this.
Nothing so far measures it.

- **Work:** three readers who read box scores for a living, not friends of the
  project, use the hosted server and report what is wrong, incomplete or
  missing. Each answer is checked against the warehouse and euroleague.net, and
  each remark sorted with `docs/SCOPE.md`: wrong → a fix; missing → a candidate
  tool under Decision 65's condition; left out on purpose → the reason goes back.
- **Gate:** three written reports in `docs/evidence/`, every remark sorted, every
  "wrong" fixed or recorded as a known limit in `docs/SCOPE.md`.
- **Would fail to detect:** three readers are not a market. They can say the
  numbers are right and the tool usable, not that anyone will choose it.
- New tools come only from what Phase 9 returns, never from what the API
  still has.

### Watch, and act when a condition trips

- **Storage:** the nightly summary reports bytes per game and games of headroom
  (Decisions 30, 69). The 480,000,000-byte stop rule stands; at the warning, the
  owner chooses a paid tier or a smaller window. Re-project against a complete
  E2026 when its real game count is known (Decision 20, condition D).
- **Settlement re-checks** (Decision 7): finish the +6 h/+24 h/+72 h/+7 d
  observation on E2026 before reducing the cadence.
- **Corrected minutes** (Decision 3): re-measured for E2026 once the season has
  enough games; auto-disables if it makes things worse.
- **Archive size** (Decision 37): stop and re-decide if Storage passes 500 MB.

### Parked, by decision

- **Historical seasons in a hosted warehouse (R-12):** rehearsed on E2023
  (`docs/HISTORICAL_WAREHOUSE_REHEARSAL_REPORT.md`); all seasons project to about
  2 GB, so this waits on a sponsor-funded paid project (Decisions 32, 33, 37).
  **Unblocked by the owner on 2026-12-07:** he will buy Supabase Pro himself and wants every season
  loaded into the warehouse (platform reason: career facts, archive records, the "Ortak Oyuncu"
  game). Next: a plan for loading E2007-E2023 from the archive, with storage measured against the Pro
  quota, then a Decision entry.
- **EuroCup loading** (Decision 11): schema-ready, needs a storage measurement.
- **Tier C row narrowing:** a table rewrite for about 28 MB, judged not worth it.
- **Two- and three-player lineup combinations:** postponed by the owner.
- **Player-level season-totals oracle** (Decision 78): would go through
  `person_game_link`, not names.

## Out of scope

Video and broadcast footage, tracking data, and scraping sites that forbid it
(`CLAUDE.md`). Billing, tiers and per-season entitlements (Decision 32).
