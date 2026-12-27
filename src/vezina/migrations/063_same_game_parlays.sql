-- Same game parlays (vezina-nna): a bet whose legs are all on one game, its
-- legs' odds multiplied and trimmed by [parlays] same_game_factor once per leg
-- after the first (vezina.parlays.rules). The bet keeps the factor it was
-- placed with, in thousandths (850 = 0.85), and the [parlays] max_payout then
-- in effect (0 = none): a void leg drops out and the rest are re-priced with
-- that factor and capped at that max_payout, whatever the settings say later.
-- Both NULL for every other bet (one leg per game, capped at its
-- potential_payout), those placed before this included.
ALTER TABLE parlays ADD COLUMN same_game_factor_milli INTEGER
    CHECK (same_game_factor_milli BETWEEN 1 AND 1000);
ALTER TABLE parlays ADD COLUMN max_payout INTEGER CHECK (max_payout >= 0);
