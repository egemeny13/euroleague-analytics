# OpenAI ChatGPT App Submission — Record and Architecture

**Status:** Revision prepared following branding review feedback.
**Scope:** MCP server adapter, manifest schema compliance, brand assets, OAuth registration proxy, domain challenge, reviewer test credentials, and review guarantees.

---

## 1. Executive Summary

European Basketball Analytics is the ChatGPT distribution name for the existing EuroLeague Analytics MCP server, which exposes 17 tools over Streamable HTTP. The submission manifest (`docs/chatgpt-app/chatgpt-app-submission.json`) and associated brand assets are used for the OpenAI ChatGPT App Directory listing.

All 17 exposed MCP tools are strictly read-only, closed-world, and non-destructive. Authentication is handled via Auth0 OAuth 2.0 PKCE through a stateless registration proxy (`Decision 51`), preserving Auth0's application caps without exposing dynamic registration upstream.

---

## 2. Submission Record and Manifest (`docs/chatgpt-app/chatgpt-app-submission.json`)

The machine-readable manifest in the repository root complies with OpenAI's
`chatgpt-app-submission.v1.json` schema. The public listing URLs below are
portal fields and are recorded here because they are not represented in that
manifest schema.

### 2.1 Metadata & Brand
* **App Display Name:** `European Basketball Analytics`
* **Subtitle:** `European basketball analytics` (29 characters, within the 30-character limit)
* **Category:** `ENTERTAINMENT`
* **Description:** *"Explore European professional basketball analytics, including EuroLeague and EuroCup coverage, with exact possession counts, four factors, five-man lineup on/off ratings, and court shot charts."*
* **Website URL:** `https://euroleague.egemenyucelen.me/chatgpt/`
* **Support / Terms URL:** `https://euroleague.egemenyucelen.me/support.html`
* **Privacy Policy URL:** `https://euroleague.egemenyucelen.me/privacy.html`
* **Demo Recording:** `https://euroleague.egemenyucelen.me/launch-film.mp4`

### 2.2 Portal update required for the branding revision

Update the app name, subtitle, description, website URL, and demo recording in
the portal to match the fields above. The support and privacy URLs remain the
same. If the portal does not allow an in-review submission to be edited,
withdraw or wait for the review outcome as appropriate, then submit the
corrected listing as an update. For an already published plugin, submit and
publish a new reviewed version; published MCP metadata is a reviewed snapshot
rather than a live read from this repository.

### 2.3 Brand Assets
Vector and raster brand assets use the existing project design system (clean white background `#FFFFFF`, orange `#E2541A`, and clean seam geometry):
* **`docs/chatgpt-app/directory_icon.png`:** 512×512 px PNG (Directory icon)
* **`docs/chatgpt-app/composer_icon.png`:** 128×128 px PNG (ChatGPT composer icon)
* **`site/icon.svg`:** Scalable SVG source

---

## 3. Tool Annotations and Invariants

Every tool exposed by the MCP server declares complete annotations and conforms to `RESPONSE_OUTPUT_SCHEMA`:

| Tool | `readOnlyHint` | `openWorldHint` | `destructiveHint` | Primary Function |
|---|---|---|---|---|
| `el_describe_warehouse` | `true` | `false` | `false` | Season coverage, game counts, date ranges, data exclusions |
| `el_find_games` | `true` | `false` | `false` | Filter games by season, round, date, or team matchup |
| `el_get_boxscore` | `true` | `false` | `false` | Player & team box scores, minutes reconstructions |
| `el_get_fouls` | `true` | `false` | `false` | Fouls committed and drawn, split by recorded type |
| `el_get_game` | `true` | `false` | `false` | Single-game Four Factors, exact possessions, ratings |
| `el_get_game_log` | `true` | `false` | `false` | Bounded player or team official game logs with recency, venue, and opponent filters |
| `el_get_lineup_stats` | `true` | `false` | `false` | 5-man lineup possession counts and net ratings |
| `el_get_play_by_play` | `true` | `false` | `false` | Source-ordered play-by-play events with on-court lineups |
| `el_get_player_on_off` | `true` | `false` | `false` | Team offensive/defensive ratings with player on vs off |
| `el_get_player_stats` | `true` | `false` | `false` | Season-level player totals, per-game stats, minutes |
| `el_get_possessions` | `true` | `false` | `false` | Reconstructed possession logs and clutch summaries |
| `el_get_referee_stats` | `true` | `false` | `false` | Descriptive referee season aggregates |
| `el_get_roster` | `true` | `false` | `false` | Team rosters and available player biography fields |
| `el_get_shot_data` | `true` | `false` | `false` | Shot attempts with normalized half-court coordinates |
| `el_get_shot_profile` | `true` | `false` | `false` | Zone shot aggregates and matched league rates without raw coordinates |
| `el_get_standings` | `true` | `false` | `false` | Official-score standings with home/away splits, differential, and last five |
| `el_get_team_stats` | `true` | `false` | `false` | Team season ratings, Four Factors, pace, clutch splits |

---

## 4. Test Suite and Prompts

The submission includes 5 positive test cases and 3 negative test cases:

### Positive Test Cases
1. **Warehouse Coverage:** Season availability, game counts, and data exclusions (`el_describe_warehouse`).
2. **Team Ratings & Four Factors:** Real Madrid's pace, ORtg, DRtg, and Four Factors for season E2024 (`el_get_team_stats`).
3. **Lineup Chemistry:** Panathinaikos's 5-man lineups ranked by Net Rating with $\ge 50$ possessions (`el_get_lineup_stats`).
4. **On/Off Impact:** Mike James's on/off offensive and defensive ratings for Monaco in E2024 (`el_get_player_on_off`).
5. **Shot Charts:** Olympiacos 3-point attempts with normalized court coordinates (`el_get_shot_data`).

### Negative Test Cases
1. **NBA Stats Query:** Requests for NBA or non-EuroLeague leagues are rejected.
2. **Raw Video / Optical Tracking:** Requests for 25fps raw broadcast tracking or video streams are rejected.
3. **Unrelated Code / Finance:** Stock price analysis and generic programming requests are rejected.

### Conversation Starter Prompts
1. `Which five-man lineup had the best net rating in the 2024-25 EuroLeague season with at least 100 possessions?`
2. `What were Real Madrid's offensive rating, defensive rating, and Four Factors in season E2024?`
3. `Show Mike James's on/off impact on team ratings for Monaco in season E2024.`

---

## 5. Security & Authentication Architecture

### 5.1 OAuth Dynamic Registration Proxy (`Decision 51`)
* **Problem:** ChatGPT does not accept a static Client ID in its submission form and requires Dynamic Client Registration (RFC 7591). However, enabling open DCR on Auth0 exposes the tenant to open registration and risks hitting the 10-application cap.
* **Solution:** `src/euroleague/mcp/oauth_proxy.py` implements a lightweight, stateless proxy. The MCP server advertises itself as the authorization server (`/.well-known/oauth-protected-resource/mcp`) and returns the shared first-party Native client ID (`<client-id>`) to `/oauth/register` requests.
* **Audience Injection:** `/oauth/authorize` and `/oauth/token` forward requests upstream to Auth0 while ensuring `audience=https://euroleague-analytics-mcp.fly.dev/mcp` is present, guaranteeing Auth0 issues verified JWTs instead of opaque tokens.

### 5.2 Domain Verification Challenge
* OpenAI verifies server ownership by fetching `/.well-known/openai-apps-challenge`.
* Configured via the `OPENAI_APPS_CHALLENGE_TOKEN` secret on Fly.io.
* When set, `src/euroleague/mcp/openai_submission.py` mounts the challenge route and serves the token with HTTP 200 plain text. When unset or whitespace, the route does not exist (404).

### 5.3 Reviewer Onboarding
* Reviewer test credentials are supplied privately through the directory submission portal during review rather than documented in this public repository.
* Reviewer access is restricted to the same read-only warehouse endpoints as standard authenticated users.

---

## 6. Secret Redaction Guarantee

In accordance with repository instructions:
* No passwords, client secrets, database connection strings, or raw challenge tokens are stored in this document or committed to the repository.
* All environment variables and secrets are managed exclusively via Fly.io secrets and Auth0 dashboard settings.
