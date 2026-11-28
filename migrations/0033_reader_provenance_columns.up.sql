-- Decision 95: reader access to source application timestamps.
-- Approved by the owner on 2026-11-28; no payload checksums or writes.
grant select (season_code, gamecode, applied_at)
    on public.game_source_state to el_reader;
