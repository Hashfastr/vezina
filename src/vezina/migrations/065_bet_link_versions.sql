-- Bet link draft versions (vezina-ojs.8): a link's draft (bet_links.slip) is
-- the one slip the /bet panel and the bet page both edit. Every change to the
-- link (a draft saved, its bet attached) adds one, and a save names the
-- version it was made on: a stale one is refused (vezina.web.links
-- save_draft), so neither side overwrites the other's change unseen.
ALTER TABLE bet_links ADD COLUMN version INTEGER NOT NULL DEFAULT 0;
