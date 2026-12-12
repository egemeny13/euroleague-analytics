"""Selecting and loading the games a live season has newly played.

The fetcher and the loader already agree on what "played" means. What nothing
owned until now is the second question a live season asks every day: of the
games the schedule marks played, which ones is the warehouse missing?

Getting that wrong has two failure shapes and they are not symmetrical. Missing
a new game is visible - the season is short and somebody notices. Re-selecting
a game the warehouse already holds is not visible: the raw loader would replace
rows that derived rows were built from, and the guard that refuses it is the
only thing standing between a live season and silently invalidated lineups.

These tests fix the selection rule before the pipeline that depends on it.
"""

from __future__ import annotations

import json

import pytest

import euroleague.live as live_module
from euroleague.live import (
    LiveRunSummary,
    assert_new_games_cached,
    assert_new_games_safe,
    run_live_pipeline,
    select_new_games,
)
from euroleague.load import DerivedRowsExistError


def _game(gamecode: int, *, played: bool = True) -> dict:
    return {"gameCode": gamecode, "played": played}


# ---------------------------------------------------------------------------
# Which games are new
# ---------------------------------------------------------------------------


def test_only_played_games_the_warehouse_lacks_are_selected() -> None:
    """Break caught: the daily run re-loads a game it already holds."""
    schedule = [_game(1), _game(2), _game(3)]

    assert [int(game["gameCode"]) for game in select_new_games(schedule, {1})] == [2, 3]


def test_an_unplayed_game_is_never_selected() -> None:
    """Break caught: a future fixture is treated as a gap and hunted in the cache."""
    schedule = [_game(1), _game(2, played=False)]

    assert [int(game["gameCode"]) for game in select_new_games(schedule, set())] == [1]


def test_a_game_without_a_played_key_is_not_assumed_played() -> None:
    """Break caught: the live selector is more generous than the fetcher."""
    assert select_new_games([{"gameCode": 7}], set()) == []


def test_the_played_flag_is_matched_strictly_like_the_fetcher_matches_it() -> None:
    """Break caught: a truthy string starts a fetch for a game nobody played."""
    for truthy in ("true", "True", 1, "1"):
        assert select_new_games([{"gameCode": 4, "played": truthy}], set()) == []


def test_selection_is_in_gamecode_order() -> None:
    """Break caught: games load in schedule order, so a failure is unreproducible."""
    schedule = [_game(30), _game(4), _game(17)]

    assert [int(game["gameCode"]) for game in select_new_games(schedule, set())] == [4, 17, 30]


def test_a_season_with_nothing_new_selects_nothing() -> None:
    """Break caught: an ordinary quiet day is treated as an error."""
    assert select_new_games([_game(1), _game(2)], {1, 2}) == []


def test_a_season_with_nothing_played_yet_selects_nothing() -> None:
    """Break caught: E2026 before 2026-09-24 cannot flow through the pipeline."""
    assert select_new_games([_game(n, played=False) for n in range(1, 381)], set()) == []


def test_zero_game_live_run_loads_schedule_dimensions_and_cached_rosters(
    monkeypatch, tmp_path
) -> None:
    """Break caught: pre-season succeeds while persisting no teams or roster rows."""
    from euroleague.cache import ResponseCache
    from euroleague.derived import DimensionRows

    cache = ResponseCache(tmp_path)
    season_dir = tmp_path / "E2026"
    season_dir.mkdir(parents=True)
    cache.schedule_path("E2026").write_text(
        json.dumps({"data": [_game(code, played=False) for code in range(1, 381)]}),
        encoding="utf-8",
    )
    cache.roster_path("E2026").write_text('{"data":[],"total":0}', encoding="utf-8")
    calls: list[str] = []

    monkeypatch.setattr(live_module, "loaded_gamecodes", lambda connection, season: set())
    monkeypatch.setattr(
        live_module,
        "build_dimensions",
        lambda consumed_cache, season: DimensionRows(
            (), (("AAA",),), ((season, "AAA", "E", "Alpha"),)
        ),
    )
    monkeypatch.setattr(
        live_module,
        "load_dimensions",
        lambda connection, dimensions, season: calls.append("dimensions") or {},
    )
    monkeypatch.setattr(
        live_module,
        "load_cached_roster",
        lambda connection, consumed_cache, season: calls.append("roster") or 203,
    )
    monkeypatch.setattr(live_module, "record_season_progress", lambda *args: None)

    summary = run_live_pipeline(object(), cache, "E2026", progress=lambda line: None)

    assert calls == ["dimensions", "roster"]
    assert summary.played == 0
    assert summary.roster_registrations == 203
    assert "roster_registrations=203" in summary.as_log_line()


def test_a_warehouse_holding_a_game_the_schedule_no_longer_marks_played_is_left_alone() -> None:
    """Break caught: a schedule revision silently deletes a loaded game."""
    # The selector adds; it never removes. A game vanishing from the played
    # list is a source revision, which Decision 7 handles per game and which
    # this daily path must not quietly act on.
    assert select_new_games([_game(1, played=False)], {1}) == []


# ---------------------------------------------------------------------------
# The cache must hold every selected game before anything is written
# ---------------------------------------------------------------------------


def test_a_selected_game_missing_from_the_cache_is_a_hard_failure(fixture_cache) -> None:
    """Break caught: a played game with no response loads as an empty game."""
    with pytest.raises(FileNotFoundError) as failure:
        assert_new_games_cached(fixture_cache, "E2024", [_game(999_999)])

    assert "999999" in str(failure.value)


def test_cache_completeness_is_checked_for_every_game_before_any_is_loaded(
    fixture_cache, fixture_gamecodes
) -> None:
    """Break caught: game 9 is found missing after games 1-8 are already written."""
    good = fixture_gamecodes[0]

    with pytest.raises(FileNotFoundError) as failure:
        assert_new_games_cached(fixture_cache, "E2024", [_game(good), _game(999_999)])

    # The message must name the missing game, not merely count them, or the
    # operator has to go looking for which one it was.
    assert "999999" in str(failure.value)


def test_a_fully_cached_selection_passes_the_check(live_cache, fixture_gamecodes) -> None:
    """Break caught: the completeness check rejects a cache that is in fact complete."""
    cache = live_cache("E2024", staged=fixture_gamecodes, played=fixture_gamecodes)

    assert_new_games_cached(cache, "E2024", [_game(code) for code in fixture_gamecodes])


# ---------------------------------------------------------------------------
# The derived-rows guard stays scoped to the games being written
# ---------------------------------------------------------------------------


def test_loading_refuses_a_selected_game_that_already_has_derived_rows(loader_connection) -> None:
    """Break caught: the add path becomes an undocumented replacement path."""
    connection = loader_connection(derived_rows=3)

    with pytest.raises(DerivedRowsExistError):
        assert_new_games_safe(connection, "E2026", [11, 12])


def test_loading_allows_new_games_beside_games_that_already_have_derived_rows(
    loader_connection,
) -> None:
    """Break caught: week two refuses because week one was derived."""
    connection = loader_connection(derived_rows=0)

    assert_new_games_safe(connection, "E2026", [11, 12])

    # The guard must ask about the selected games only. A season-wide question
    # is always yes after the first week and would stop the season dead.
    asked = [query for query, _ in connection.executions if "count(*)" in query]
    assert asked, "the guard must actually query the database"
    assert all("gamecode = any(" in query for query in asked)


def test_an_empty_selection_asks_the_database_nothing(loader_connection) -> None:
    """Break caught: a quiet day still opens a transaction and vacuums."""
    connection = loader_connection(derived_rows=99)

    assert_new_games_safe(connection, "E2026", [])

    assert connection.executions == []


# ---------------------------------------------------------------------------
# The run summary is what the workflow log shows a human
# ---------------------------------------------------------------------------


def test_a_summary_with_no_new_games_reports_zero_rather_than_staying_silent() -> None:
    """Break caught: a run that did nothing looks identical to a run that worked."""
    summary = LiveRunSummary(
        season_code="E2026", scheduled=380, played=0, already_loaded=0, newly_loaded=()
    )

    line = summary.as_log_line()
    assert "scheduled=380" in line
    assert "played=0" in line
    assert "new=0" in line


def test_a_summary_names_the_games_it_loaded() -> None:
    """Break caught: the log says how many games loaded but never which."""
    summary = LiveRunSummary(
        season_code="E2026", scheduled=380, played=12, already_loaded=10, newly_loaded=(11, 12)
    )

    line = summary.as_log_line()
    assert "new=2" in line
    assert "11" in line and "12" in line


def test_a_summary_never_carries_a_credential() -> None:
    """Break caught: a diagnostic line prints the connection string into a public log."""
    summary = LiveRunSummary(
        season_code="E2026", scheduled=380, played=1, already_loaded=0, newly_loaded=(1,)
    )

    assert "://" not in summary.as_log_line()


# ---------------------------------------------------------------------------
# A live schedule contains games that have not happened yet
# ---------------------------------------------------------------------------


def test_dimensions_build_from_a_schedule_holding_unplayed_games(
    live_cache, fixture_gamecodes
) -> None:
    """Break caught: the derived build reads a Boxscore for a game nobody played.

    This is the shape every E2026 schedule has from 2026-09-24: 380 games
    listed, a handful played. A builder that walks the schedule rather than the
    played games dies on the first unplayed fixture, and it dies on day one.
    """
    from euroleague.derived import build_dimensions

    played = fixture_gamecodes[:3]
    unplayed = fixture_gamecodes[3:6]
    cache = live_cache("E2024", staged=played, played=played)
    # The schedule lists the unplayed games too, and their responses are absent
    # from the cache because nobody has played them.
    schedule_path = cache.schedule_path("E2024")
    schedule = json.loads(schedule_path.read_text(encoding="utf-8"))
    schedule["data"].extend({"gameCode": code, "played": False} for code in unplayed)
    schedule_path.write_text(json.dumps(schedule), encoding="utf-8")

    dimensions = build_dimensions(cache, "E2024")

    assert dimensions.players, "the build produced no players at all"


def test_a_successful_live_load_records_the_exact_consumed_source_versions(monkeypatch) -> None:
    """Break caught: a newly loaded game has no durable applied-source marker."""
    cache = type(
        "Cache",
        (),
        {"read_schedule_json": lambda self, season: {"data": [{"gameCode": 7, "played": True}]}},
    )()
    recorded: list[tuple[object, object, str, tuple[int, ...]]] = []
    connection = object()

    monkeypatch.setattr(live_module, "loaded_gamecodes", lambda connection, season: set())
    monkeypatch.setattr(live_module, "record_season_progress", lambda *args: None)
    monkeypatch.setattr(live_module, "load_new_raw_games", lambda *args, **kwargs: {})
    monkeypatch.setattr(live_module, "derive_new_games", lambda *args, **kwargs: {})
    monkeypatch.setattr(live_module, "assert_live_games_gated", lambda *args, **kwargs: {})
    monkeypatch.setattr(
        live_module,
        "record_cached_game_sources",
        lambda conn, consumed_cache, season, gamecodes: recorded.append(
            (conn, consumed_cache, season, tuple(gamecodes))
        ),
    )

    run_live_pipeline(connection, cache, "E2026", progress=lambda line: None)

    assert recorded == [(connection, cache, "E2026", (7,))]


def test_a_new_live_game_consumes_points_before_its_source_marker_can_advance(
    monkeypatch,
) -> None:
    """Break caught: Points is marked applied even though raw_shot stayed empty."""
    calls: list[tuple] = []
    schedule_game = {
        "gameCode": 7,
        "played": True,
        "season": {"competitionCode": "E"},
    }
    cache = type(
        "Cache",
        (),
        {"read_json": lambda self, season, endpoint, gamecode: {"points": "body"}},
    )()

    monkeypatch.setattr(live_module, "assert_new_games_cached", lambda *args: None)
    monkeypatch.setattr(live_module, "assert_new_games_safe", lambda *args: None)
    parsed = type(
        "Parsed",
        (),
        {"game": type("Game", (), {"competition_code": "E"})()},
    )()
    monkeypatch.setattr(live_module, "parse_cached_game", lambda *args: parsed)
    monkeypatch.setattr(
        live_module,
        "load_game",
        lambda *args: {"events_parsed": 4, "raw_boxscore_player": 10},
    )
    monkeypatch.setattr(
        live_module,
        "parse_shots",
        lambda season, gamecode, competition, payload: (
            calls.append((season, gamecode, competition, payload)) or ("shot",)
        ),
    )
    monkeypatch.setattr(
        live_module,
        "load_shots_for_game",
        lambda connection, season, gamecode, shots: len(shots),
    )

    counts = live_module.load_new_raw_games(
        object(), cache, "E2026", [schedule_game], progress=lambda line: None
    )

    assert counts["raw_shot"] == 1
    assert calls == [("E2026", 7, "E", {"points": "body"})]


# ---------------------------------------------------------------------------
# Newly loaded live games populate person_game_link without crashing on v2 lag
# ---------------------------------------------------------------------------


def test_live_snapshot_archives_new_game_stats_before_cleanup(monkeypatch, tmp_path):
    import importlib.util
    from pathlib import Path
    from types import SimpleNamespace

    from euroleague.cache import ResponseCache

    path = Path(__file__).resolve().parents[1] / "scripts" / "live_pipeline.py"
    spec = importlib.util.spec_from_file_location("live_entry", path)
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)
    body = b'{"players":[]}'
    archived = []
    connection, storage = object(), object()

    def fake_get(session, url, *, timeout):
        assert session.headers["Accept"] == "application/json"
        return SimpleNamespace(status_code=200, content=body)

    def load(conn, cache, season, *, game_stats_fetcher):
        game_stats_fetcher.fetch_game_stats(season, 7)
        assert cache.game_stats_path(season, 7).read_bytes() == body
        assert archived == [(conn, storage, "GameStats", season, 7, body)]

    def archive(conn, store, obs):
        archived.append((conn, store, obs.endpoint, obs.season_code, obs.gamecode, obs.body))

    monkeypatch.setattr(entry.requests.Session, "get", fake_get)
    monkeypatch.setattr(entry, "archive_successful_observation", archive)
    monkeypatch.setattr(entry, "run_live_pipeline", load)
    entry._load_snapshot(connection, storage, ResponseCache(tmp_path), "E2026")


def test_link_new_person_games_fetches_caches_builds_and_loads_links(monkeypatch, tmp_path) -> None:
    """Break caught: newly loaded E2026 games never populate person_game_link."""
    import shutil
    from pathlib import Path

    from euroleague.cache import ResponseCache

    fixtures = Path("tests/fixtures/games/E2024")
    cache = ResponseCache(tmp_path)
    boxscore_dest = cache.path_for("E2026", "Boxscore", 1)
    boxscore_dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(fixtures / "Boxscore" / "1.json", boxscore_dest)

    game_stats_bytes = (fixtures / "GameStats" / "1.json").read_bytes()
    fetch_calls: list[tuple[str, int]] = []

    class _FakeFetcher:
        def fetch_game_stats(self, season_code: str, gamecode: int) -> None:
            fetch_calls.append((season_code, gamecode))
            path = cache.game_stats_path(season_code, gamecode)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(game_stats_bytes)

    persisted: list[tuple[object, int, int]] = []

    def _fake_load(connection, results):
        assert len(results) == 1
        persisted.append((connection, results[0].gamecode, len(results[0].links)))
        return {"person_game_link": len(results[0].links), "games": len(results)}

    monkeypatch.setattr(live_module, "load_person_game_links", _fake_load)
    logs: list[str] = []
    connection = object()

    result = live_module.link_new_person_games(
        connection,
        cache,
        "E2026",
        [1],
        fetcher=_FakeFetcher(),
        progress=logs.append,
    )

    assert fetch_calls == [("E2026", 1)]
    assert persisted == [(connection, 1, 24)]
    assert result.links_loaded == 24
    assert result.linked_games == (1,)
    assert result.skipped_games == ()
    assert any("linked=24" in line for line in logs)


def test_link_new_person_games_reuses_cached_game_stats_without_fetching(
    monkeypatch, tmp_path
) -> None:
    """Break caught: cached v2 GameStats is re-fetched instead of read from disk."""
    import shutil
    from pathlib import Path

    from euroleague.cache import ResponseCache

    fixtures = Path("tests/fixtures/games/E2024")
    cache = ResponseCache(tmp_path)
    boxscore_dest = cache.path_for("E2026", "Boxscore", 1)
    boxscore_dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(fixtures / "Boxscore" / "1.json", boxscore_dest)

    stats_dest = cache.game_stats_path("E2026", 1)
    stats_dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(fixtures / "GameStats" / "1.json", stats_dest)

    class _FetcherThatMustNotRun:
        def fetch_game_stats(self, season_code: str, gamecode: int) -> None:
            raise AssertionError(f"unexpected fetch for {season_code} game {gamecode}")

    monkeypatch.setattr(
        live_module,
        "load_person_game_links",
        lambda conn, results: {"person_game_link": len(results[0].links), "games": 1},
    )

    result = live_module.link_new_person_games(
        object(),
        cache,
        "E2026",
        [1],
        fetcher=_FetcherThatMustNotRun(),
        progress=lambda line: None,
    )

    assert result.links_loaded == 24
    assert result.linked_games == (1,)
    assert result.skipped_games == ()


def test_link_new_person_games_skips_delayed_or_empty_game_stats_without_crashing(
    monkeypatch, tmp_path
) -> None:
    """Break caught: a lagging v2 GameStats 404 or empty body aborts the nightly run."""
    import shutil
    from pathlib import Path

    from euroleague.cache import ResponseCache
    from euroleague.fetch import FetchError

    fixtures = Path("tests/fixtures/games/E2024")
    cache = ResponseCache(tmp_path)
    for gamecode in (1, 2, 3):
        boxscore_dest = cache.path_for("E2026", "Boxscore", gamecode)
        boxscore_dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(fixtures / "Boxscore" / "1.json", boxscore_dest)

    game_stats_bytes = (fixtures / "GameStats" / "1.json").read_bytes()

    class _MixedFetcher:
        def fetch_game_stats(self, season_code: str, gamecode: int) -> None:
            if gamecode == 1:
                raise FetchError("HTTP 404")
            path = cache.game_stats_path(season_code, gamecode)
            path.parent.mkdir(parents=True, exist_ok=True)
            if gamecode == 2:
                path.write_bytes(b'{"local":{"players":[]},"road":{"players":[]}}')
            else:
                path.write_bytes(game_stats_bytes)

    loaded_gamecodes_seen: list[int] = []

    def _fake_load(connection, results):
        loaded_gamecodes_seen.append(results[0].gamecode)
        return {"person_game_link": len(results[0].links), "games": 1}

    monkeypatch.setattr(live_module, "load_person_game_links", _fake_load)
    logs: list[str] = []

    result = live_module.link_new_person_games(
        object(),
        cache,
        "E2026",
        [1, 2, 3],
        fetcher=_MixedFetcher(),
        progress=logs.append,
    )

    assert loaded_gamecodes_seen == [3]
    assert result.links_loaded == 24
    assert result.linked_games == (3,)
    assert result.skipped_games == (1, 2)
    assert any("skipped E2026 game 1" in line for line in logs)
    assert any("skipped E2026 game 2" in line for line in logs)


def test_run_live_pipeline_records_person_game_link_counts_and_skips_in_summary(
    monkeypatch, tmp_path
) -> None:
    """Break caught: run_live_pipeline drops person_game_link results or fails when v2 lags."""
    import shutil
    from pathlib import Path

    from euroleague.cache import ResponseCache
    from euroleague.fetch import FetchError

    fixtures = Path("tests/fixtures/games/E2024")
    cache = ResponseCache(tmp_path)
    schedule_path = cache.schedule_path("E2026")
    schedule_path.parent.mkdir(parents=True, exist_ok=True)
    schedule_path.write_text(
        json.dumps({"data": [_game(1, played=True), _game(2, played=True)]}),
        encoding="utf-8",
    )
    for code in (1, 2):
        boxscore_dest = cache.path_for("E2026", "Boxscore", code)
        boxscore_dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(fixtures / "Boxscore" / "1.json", boxscore_dest)

    game_stats_bytes = (fixtures / "GameStats" / "1.json").read_bytes()

    class _PartialFetcher:
        def fetch_game_stats(self, season_code: str, gamecode: int) -> None:
            if gamecode == 2:
                raise FetchError("v2 GameStats not published yet")
            path = cache.game_stats_path(season_code, gamecode)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(game_stats_bytes)

    monkeypatch.setattr(live_module, "loaded_gamecodes", lambda conn, season: set())
    monkeypatch.setattr(live_module, "record_season_progress", lambda *args: None)
    monkeypatch.setattr(live_module, "load_new_raw_games", lambda *args, **kwargs: {})
    monkeypatch.setattr(live_module, "derive_new_games", lambda *args, **kwargs: {})
    monkeypatch.setattr(live_module, "assert_live_games_gated", lambda *args, **kwargs: {})
    monkeypatch.setattr(live_module, "record_cached_game_sources", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        live_module,
        "load_person_game_links",
        lambda conn, results: {"person_game_link": len(results[0].links), "games": 1},
    )

    logs: list[str] = []
    summary = run_live_pipeline(
        object(),
        cache,
        "E2026",
        progress=logs.append,
        game_stats_fetcher=_PartialFetcher(),
    )

    assert summary.newly_loaded == (1, 2)
    assert summary.person_game_links == 24
    assert summary.person_game_link_skipped_games == (2,)
    assert "person_game_links=24" in summary.as_log_line()
    assert "person_game_link_skipped=2" in summary.as_log_line()
