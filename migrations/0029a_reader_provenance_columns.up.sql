-- Historical grant for clean installs. See the addendum to Decision 26.
-- Already applied as 20261128171710 / elcore_reader_provenance_columns.
-- Do not apply or register this local filename against the hosted database.
grant select (season_code, gamecode, applied_at)
    on public.game_source_state to el_reader;
