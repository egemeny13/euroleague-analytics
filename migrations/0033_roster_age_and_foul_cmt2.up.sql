-- migrations/0033_roster_age_and_foul_cmt2.up.sql
--
-- Two view repairs that keep the exact column names, types, order and grants
-- of migrations 0026 and 0029 (`create or replace view` with
-- `security_invoker = true`):
--
-- 1. v_roster.age_on_season_start: remove the stale `- 1` year offset.
--    Season codes name the season's starting autumn year (Decision 93: E2024
--    is the 2024-25 season starting 1 October 2024), so age on 1 October of
--    the season's first year uses the season code's year directly.
--
-- 2. v_foul_event: add 'CMT2' (technical foul 2, Decision 94) to the
--    'committed' foul playtypes alongside 'CMT1', 'CMU_DI' and 'CMU_FL'.

create or replace view v_roster with (security_invoker = true) as
with box as (
    select season_code, team_code, player_id, count(*) as games_played
    from raw_boxscore_player group by 1, 2, 3
),
link as (
    select distinct on (season_code, player_id) season_code, player_id, source_person_code
    from person_game_link order by season_code, player_id, gamecode
),
registration as (
    select distinct on (season_code, team_code, source_person_code)
        season_code, team_code, source_person_code, jersey_number, position_name,
        height_cm, weight_kg, birth_date, country_code, start_at, end_at
    from roster_registration where role_code = 'J'
    order by season_code, team_code, source_person_code, start_at desc, source_registration_id desc
)
select
    b.season_code, b.team_code, b.player_id, p.display_name, l.source_person_code,
    r.jersey_number, r.position_name, r.height_cm, r.weight_kg, r.birth_date,
    -- Season codes name the season's starting autumn year (Decision 93: E2024
    -- is the 2024-25 season, starting 1 October 2024). Age at season start is
    -- measured against 1 October of that starting year directly.
    case when r.birth_date is null then null
         else extract(year from age(make_date(cast(substr(b.season_code, 2) as integer), 10, 1), r.birth_date))::integer
    end as age_on_season_start,
    r.country_code, r.start_at as registration_start_at, r.end_at as registration_end_at,
    b.games_played
from box b
left join player p on p.player_id = b.player_id
left join link l on l.season_code = b.season_code and l.player_id = b.player_id
left join registration r on r.season_code = b.season_code and r.team_code = b.team_code
     and r.source_person_code = l.source_person_code;

comment on view v_roster is
    'One row per (season, team, player) that reached a box score, with biography from '
    'roster_registration linked through person_game_link by observed stat lines, never '
    'by name (Decision 27). A player without a link, or without a registration row, '
    'still appears here with a null biography: the row is defined by the box score. '
    'The most recent registration by start_at wins; source_registration_id desc is the '
    'tiebreak for two registrations sharing one start_at.';

create or replace view v_foul_event with (security_invoker = true) as
select
    e.season_code,
    e.gamecode,
    e.ingest_index,
    e.period,
    e.playtype,
    case
        when e.playtype in (
            'CM', 'OF', 'CMU', 'CMT', 'CMD', 'CMTI', 'CMU_DI', 'CMU_FL', 'CMT1', 'CMT2'
        ) then 'committed'
        when e.playtype in ('C', 'B') then 'bench'
        else 'drawn'
    end as foul_kind,
    e.player_id,
    e.codeteam as team_code,
    e.is_coach_event,
    g.utc_date,
    g.excluded_by_default,
    g.quarantine_reasons
from game_event e
join v_game g on g.season_code = e.season_code and g.gamecode = e.gamecode
where e.playtype in (
    'CM', 'OF', 'CMU', 'CMT', 'C', 'B', 'CMD', 'CMTI', 'CMU_DI', 'CMU_FL', 'CMT1', 'CMT2', 'RV'
);

comment on view v_foul_event is
    'One row per foul event. foul_kind: committed (the six box-score codes, plus CMU_DI, CMU_FL, CMT1 and CMT2 from E2026), bench (C, B: coach and bench, pseudo-ids), drawn (RV). Sums reconcile to the official box score per player-game.';
