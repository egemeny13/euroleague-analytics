"""Roster rows are keyed to the box score, so their count is the box score's own.

No external ground truth exists for a player's biography beyond the league's own
registration feed, so the mechanical invariant is: every (season, team, player)
that reached a box score appears exactly once in `v_roster`. A player without a
`person_game_link` row, or without a matching `roster_registration` row, still
appears - with a null biography - because the row's existence is defined by the
box score, not by whether the link or the registration happened to be found.
"""

from __future__ import annotations

import pytest

from euroleague.config import DatabaseSettings


@pytest.mark.warehouse
@pytest.mark.parametrize("season_code", ["E2024", "E2025"])
def test_every_box_score_player_has_at_most_one_roster_row_per_team(season_code: str) -> None:
    """Mechanical: the roster view is keyed by (season, team, player), and every
    player who reached a box score appears once per team he played for. A
    player without a link still appears, with null biography, so the row count
    is the box score's own."""
    import psycopg

    connection = psycopg.connect(DatabaseSettings.from_env().url())
    with connection, connection.cursor() as cursor:
        cursor.execute(
            """
            select
              (select count(*) from v_roster where season_code = %s),
              (select count(*) from (select distinct season_code, team_code, player_id
                                     from raw_boxscore_player where season_code = %s) b),
              (select count(*) from v_roster where season_code = %s and birth_date is null)
            """,
            (season_code,) * 3,
        )
        roster_rows, box_players, missing_birth = cursor.fetchone()
    assert roster_rows == box_players
    # Measured 0 on E2025; if a season breaks this, report it, do not relax it.
    assert missing_birth == 0


def test_migration_0033_removes_stale_year_offset_in_v_roster_and_down_restores_0026() -> None:
    """Mechanical: 0033 measures age_on_season_start on 1 October of the season code year.

    Break caught: v_roster keeps the stale `- 1` offset from the old ending-year
    convention, reporting every player one year too young (Decision 93).
    """
    from pathlib import Path

    up_sql = Path("migrations/0033_roster_age_and_foul_cmt2.up.sql").read_text(encoding="utf-8")
    roster_up = up_sql.split("create or replace view v_roster")[1].split(
        "create or replace view v_foul_event"
    )[0]
    roster_up_flat = " ".join(roster_up.split())
    assert "with (security_invoker = true)" in roster_up_flat
    assert "make_date(cast(substr(b.season_code, 2) as integer), 10, 1)" in roster_up_flat
    assert "cast(substr(b.season_code, 2) as integer) - 1" not in roster_up_flat

    down_sql = Path("migrations/0033_roster_age_and_foul_cmt2.down.sql").read_text(encoding="utf-8")
    roster_down = down_sql.split("create or replace view v_roster")[1].split(
        "create or replace view v_foul_event"
    )[0]
    roster_down_flat = " ".join(roster_down.split())
    assert "with (security_invoker = true)" in roster_down_flat
    assert "make_date(cast(substr(b.season_code, 2) as integer) - 1, 10, 1)" in roster_down_flat
