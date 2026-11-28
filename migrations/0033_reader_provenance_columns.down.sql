-- Undo only the column privileges introduced by Decision 95.
revoke select (season_code, gamecode, applied_at)
    on public.game_source_state from el_reader;
