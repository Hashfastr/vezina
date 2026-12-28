-- A placed bet's terms are locked (owner): its odds, lines, picks, stake and
-- payout limits never change after placement. The code never updates them;
-- these triggers make the database refuse it too. Settlement only writes a
-- bet's status, payout, settled_at, message and void_reason, and a leg's
-- grade, graded_at and void_reason.
CREATE TRIGGER parlays_terms_locked
BEFORE UPDATE OF user_id, stake, odds_milli, potential_payout, placed_at,
                 same_game_factor_milli, max_payout ON parlays
BEGIN
    SELECT RAISE(ABORT, 'a placed bet''s terms are locked');
END;

CREATE TRIGGER parlay_legs_terms_locked
BEFORE UPDATE OF parlay_id, leg_no, nhl_game_id, away, home, provider, event_id,
                 market, side, point, player_id, player, odds_milli, bookmaker,
                 priced_at, start_utc ON parlay_legs
BEGIN
    SELECT RAISE(ABORT, 'a placed bet''s terms are locked');
END;
