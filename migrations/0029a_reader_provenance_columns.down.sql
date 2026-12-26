-- Undo only the historical column grant in a rehearsal. See Decision 26.
revoke select (season_code, gamecode, applied_at)
    on public.game_source_state from el_reader;
