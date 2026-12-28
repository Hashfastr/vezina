# Vezina deployment plan (existing host + existing Discord server)

A checklist for deploying onto an existing host and Discord server. README is
the reference for every command here; where they differ, README wins.

## Baseline (check on the commit you deploy)

- `uv run pytest -q`: all pass
- `ruff check`, `ruff format --check`, `pyright`: all clean
- `uv lock --check`: lockfile in sync
- A fresh DB migrates cleanly to the highest number in `src/vezina/migrations/`. Gaps in
  the numbering are expected: those files never existed.
- Boot smoke test with a fake token: config loads, every cog imports, and it fails at login as it should.

With that baseline met, the risks below are about **behaviour on a live, populated
server** and about the **systemd/sandbox setup**.

---

## Things that can hurt a deployment

### A. Discord server side (most dangerous: changes members' access)

1. **Existing members are let in without onboarding, once, at the first `/setup`.**
   `grandfather_existing` (`cogs/onboarding.py`) marks every member present then as onboarded:
   adult, gender **Unspecified** unless they already hold a role named Male, Female or
   Unspecified (the bot stores that gender on every start, even before the first `/setup`, and
   it's kept), and the team of the Vezina team role they hold. A role named "Women in Hockey"
   stays: moderators manage it by hand; a gender role a moderator gives by hand fixes a wrong
   gender.
   Before that first `/setup` nobody is gated, even on startup.
   - Team roles are read **after** `/setup` renames the server's own team roles (A3), so map
     them (`/cutover map-role`, which exists only with `[bot] setup = true`, see step 6) before
     the first `/setup`. Members holding no team role pick
     one in `#team-select`.
   - Members who already hold a role named like `[roles] unverified` (verification bots often
     have one) are **not** let in: they go through onboarding and lose their team roles. Set
     `[roles] unverified` to an unused name if that isn't wanted.
   - Only members who join after the first `/setup` see `#welcome` first. `/setup` also
     denies Unverified and Exiled View Channel on every pre-existing category and channel
     outside the spec, so those stay hidden from them too. A channel made by hand later is
     hidden at the next `/setup`.

2. **Channels and categories with the same name are taken over.** Matching is by name only
   (`layout/reconcile.py`). Any existing `hockey-general`, `memes`, `rules`, `help`, `announcements`,
   `welcome`, `gaming`, `food`, `hobbies`, `other-sports`, `serious`, `standings`, `skrum`, ...
   is **moved into the bot's category**, and **all of its role overwrites are replaced** with the
   spec's. Member overwrites are kept. Existing categories named like the bot's (the category
   names in `src/vezina/names.py`, the 32 full team names) get their role overwrites replaced
   too. Nothing is ever deleted.
   → Before `/setup`, list name collisions (see step 2 below). `/cutover map` the old channels
   to keep and `/cutover run` (step 6) renames the other clashes to `old-<name>`, or rename by
   hand any channel you want left alone.

3. **Roles with the same name are reused.** Team roles (full names like "Boston Bruins") are
   **recoloured** to team colours. Before that, `/setup` **renames** the server's own team
   roles to the full names, keeping their members: a role named exactly a team's abbreviation or
   nickname ("TOR", "Maple Leafs", only if one role does), or one mapped with
   `/cutover map-role old:@Leafs team:TOR` (with `[bot] setup = true`). `/cutover plan` lists them. The moderator roles get **Manage Messages, Timeout Members, Create
   Events and Manage Events** added (not Manage Server: A8). If a role sits above the bot's role, the bot can't edit it: `/setup`
   prints "⚠️ do it yourself" notes.
   → Put the bot's role above every role it should manage (Unverified, Junior, gender roles,
   team roles).

4. **The bot leaves every other guild once it sees the home guild.** `on_ready`/`on_guild_join`
   cause it to leave any guild that isn't `VEZINA_GUILD_ID`. If production reuses the
   application/token that is in your dev/test guild, **it walks out of the dev guild**.
   → Use a separate Discord application for production, or accept losing the dev guild.

5. **The same token in two places.** If a dev instance is still running with the prod token,
   both processes handle every event (double posts, double mutes).
   → Stop every other instance, or reset the token in the Developer Portal.

6. **`guild_id` unset (0)**: no slash commands are registered and events aren't filtered. The
   bot runs but looks dead. → `VEZINA_GUILD_ID` must be set in `.env`. It overrides
   `config.toml`.

7. **Emoji slots**: `/setup` needs 32 free static emoji slots (an unboosted server has 50). If
   there aren't enough it skips the emojis, and then `#team-select` can't work.

8. **Manage Server can't be granted by the bot.** Moderators won't see `/feed`, `/refresh`,
   `/skrum` etc. until you add that permission to the role yourself. `/setup` reports it.

9. **Large member count**: on the first `/setup` gate step, each member costs one or two
   role-edit API calls, so it's slow but rate-limited. `/setup` still replies late (via
   `reply_late`), so wait for it.

### B. Host / systemd side

10. **`config.toml` must set `db_path` under `var/`.** The default `vezina.sqlite3` is relative
    to `/opt/vezina`, which `ProtectSystem=strict` makes read-only. The bot then logs in, fails
    in `setup_hook` ("unable to open database file") and restarts every 10 s.
11. **`var/`, `data/team_gifs/` and `datasets/` must exist before start.** They're listed in
    `ReadWritePaths` (`datasets/`: `/wordlist` writes `custom.txt` there). If one is missing,
    the unit fails with `status=226/NAMESPACE`. `datasets/` is in git, but `var/` and
    `data/team_gifs/` are gitignored, so a fresh clone doesn't have them.
12. **It must run as an editable install from the checkout, with
    `WorkingDirectory=/opt/vezina`.**
    - `games/render.py` and `services/emojis.py` find `data/logos` via
      `Path(__file__).parents[3]`, which assumes the code is in the repo.
    - `teamgifs/rehost.py` uses the relative `data/team_gifs`, and the DB stores those relative
      paths. Running from another working directory breaks stored GIFs.
    → Use only `uv sync` (editable by default). Never use `--no-editable` or a wheel install.
13. **A bad or missing token causes a restart loop.** `Restart=on-failure` with
    `RestartSec=10` and no start limit means it retries every 10 s forever. Check
    `journalctl -u vezina` right after the first start.
14. **tzdata isn't bundled** (it's not in `uv.lock`). `[teammods] poll_timezone` needs the
    system zoneinfo (`/usr/share/zoneinfo`), or the config fails at boot. Minimal or container
    images may lack it: `dnf/apt install tzdata`.
15. **The syscall filter hasn't been tested with PyAV.** `SystemCallFilter=~@privileged
    @resources` kills the process with SIGSYS (`status=31/SYS`) if ffmpeg touches, for example,
    `sched_setaffinity`/`setpriority`. MP4/WebP→GIF conversion only runs on `/teamgif` proposals,
    so exercise it once after deploy (step 7).
16. **SELinux** (Fedora/RHEL hosts): running a venv python from `/opt` is normally fine. If the
    unit fails with permission errors, check `ausearch -m avc -ts recent`.
17. **The bet page (`[web]`) is off by default and opens no port.** Turning it on needs
    `[parlays] enabled = true` and `[web] public_url` (the bot refuses to start without
    them). It listens on `127.0.0.1:8080` (`[web] host`/`port`): put a TLS reverse proxy on
    your domain in front, proxying to `localhost:8080`, and set `public_url` to that domain
    (README "Bet page"). Never expose the port itself. A port already in use is logged and
    the bot runs on without the page: check for "bet page listening on" in the log.
    - The update that brings it adds migrations **064** (`bet_links`) and **065** (its
      draft versions), applied at start whether `[web]` is on or not: back up the database
      first, as for every update (rollback = the pre-update copy).
    - Keep the proxy's access log off for the page, or keep it from recording paths: a link's
      path is its secret (Caddy logs nothing unless a `log` directive asks; nginx:
      `access_log off;` in its `location`).
    - After turning it on, `/bet` shows **Open in browser**; open it and check the page loads
      over `public_url` (`https://<domain>/healthz` answers `ok`).

---

## Game plan

Assumes a systemd Linux host with git, outbound HTTPS, and `uv` installed system-wide (or
reachable by root).
`$GID` = the production guild ID.

### 0. Decide first
- [ ] Separate production Discord application? (recommended, see A4)
- [ ] Fresh DB (recommended). Don't copy a dev DB: its kv message IDs and channel IDs point at
      the dev guild.
- [ ] Which old roles are team roles? Map the ones not named a team's abbreviation or nickname
      with `/cutover map-role` before the first `/setup` (A1, A3; needs `[bot] setup = true`,
      step 6).

### 1. Discord application (Developer Portal)
- [ ] Bot → Privileged Gateway Intents: **Server Members** and **Message Content** ON.
- [ ] **Public Bot** OFF.
- [ ] Copy the token.
- [ ] Don't invite the bot yet (or invite it but keep the process stopped).

### 2. Audit the existing guild (before the bot touches it)
- [ ] Enable Developer Mode and copy the guild ID and the staff role ID.
- [ ] List collisions with the spec. These get moved or re-permissioned:
  - categories and channels: every name in `src/vezina/names.py`, each team's full name and
    `<team-slug>-general|memes|feed`
  - roles: the `[roles]` names in `config.example.toml` (except `admin`), plus the 32 full team names
- [ ] Rename anything you want left untouched. Accept the rest.
- [ ] Check there are ≥32 free emoji slots.
- [ ] **Rehearsal (strongly recommended):** create a server from a **Server Template** of the
      production guild (it copies roles, channels and permissions, but not members). Run the whole
      plan against it with a dev bot. Look at what `/setup` moved. Then do it for real.

### 3. Host install (existing server)
```bash
# if an older Vezina is already installed:
sudo systemctl stop vezina
sudo mkdir -p ~/vezina-bak-$(date +%F) && sudo cp -a /opt/vezina/var/vezina.sqlite3* ~/vezina-bak-$(date +%F)/   # the DB, stopped
#   then skip the clone and use the "Update" section below instead

sudo useradd --system --home-dir /opt/vezina --no-create-home --shell /usr/sbin/nologin vezina
sudo git clone https://github.com/Hashfastr/vezina.git /opt/vezina   # or git@..., or rsync
cd /opt/vezina
sudo UV_PYTHON_INSTALL_DIR=/opt/vezina/.python uv python install 3.12 --no-bin
sudo UV_PYTHON_INSTALL_DIR=/opt/vezina/.python uv sync --frozen --no-dev
sudo mkdir -p var data/team_gifs                     # B11
sudo tee config.toml >/dev/null <<'EOF'
[bot]
db_path = "/opt/vezina/var/vezina.sqlite3"

[roles]
moderator_id = 0      # set to the existing staff role's ID BEFORE the first /setup (A3)
# unverified = "Unverified"   # rename if a role with this name already exists (A1)
EOF
sudo tee .env >/dev/null <<EOF
DISCORD_TOKEN=<token>
VEZINA_GUILD_ID=$GID
EOF
sudo chown -R vezina:vezina /opt/vezina
sudo chown root:root .env && sudo chmod 600 .env
test -e /usr/share/zoneinfo/America/New_York || sudo dnf install -y tzdata   # B14
```
- [ ] Optionally tighten the unit's restart behaviour (B13) with a drop-in:
      `sudo systemctl edit vezina` → `[Unit] StartLimitIntervalSec=300` / `StartLimitBurst=5`.

### 4. Pre-flight on the host (as the service user, no Discord login)
```bash
cd /opt/vezina
sudo -u vezina .venv/bin/python -c "from vezina.config import load_config; c=load_config('config.toml'); print(c.bot)"
sudo -u vezina .venv/bin/python -c "import vezina.bot, vezina.cogs; from vezina.bot import cog_modules; print(len(cog_modules()), 'cogs')"
sudo -u vezina .venv/bin/python -c "from vezina.games.render import LOGO_DIR; print(LOGO_DIR, LOGO_DIR.is_dir())"
```
(The token is root-only, so `guild_id` printing 0 here is expected. The unit injects it.)

### 5. Install the unit and start
```bash
sudo cp -f deploy/vezina.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now vezina
journalctl -u vezina -f
```
Expect one `loaded cog ...` line per module in `src/vezina/cogs/` (§4 prints how many), then
`logged in as ... in N guild(s)`.
Watch for:
- `status=226/NAMESPACE`: missing `var/`, `data/team_gifs/` or `datasets/` (B11)
- `unable to open database file`: `db_path` (B10)
- `LoginFailure`: token (B13)
- `could not register slash commands ... (403)` plus an invite link: the bot isn't in the guild
  yet. Use the logged invite URL.

### 6. Invite and first `/setup`
- [ ] Invite with the URL the bot logs (`bot` + `applications.commands`, least-privilege
      permissions). **Not Administrator.**
- [ ] Server Settings → Roles: drag the bot role **above** all roles it manages.
- [ ] If you're reusing a staff role, set `moderator_id` in `config.toml` and run
      `systemctl restart vezina` **before** `/setup`. List any other moderator roles in
      `moderator_ids = [<role id>, ...]` under `[roles]` too.
- [ ] Turn `/cutover` on: `setup = true` under `[bot]` in `config.toml`, then
      `systemctl restart vezina`.
- [ ] Map the old channels to keep (`/cutover map`) and old team roles (`/cutover map-role`),
      check with `/cutover plan` (A2, A3).
- [ ] Run `/cutover run confirm:True` as an administrator: it builds the layout like `/setup`,
      and renames unmapped old channels whose name the bot uses to `old-<name>` (README
      "Cutover (existing server)"). Read every ⚠️ line it returns.
- [ ] Give the moderator role **Manage Server** by hand (A8).
- [ ] Run `/setup` again: it should say "Layout already up to date" plus step lines only.
- [ ] Once the migration (and any `/cutover swears` backfill) is done, turn `/cutover` off:
      `setup = false` (or remove the line), then `systemctl restart vezina`.

### 7. Verify (the README "Dev-guild verification checklist", abbreviated)
- [ ] An alt account sees only `#welcome`, completes onboarding and lands in `#team-select`. A
      team reaction unlocks that team's category.
- [ ] `#standings` and `#tickers` render images (this exercises fonts and logos).
- [ ] Phishing test domain from the alt → timeout + `#mod-reports` ping. Unmute works.
- [ ] `/teamgif set goal <mp4 link>` → conversion succeeds, **with no `status=31/SYS` in the
      journal** (B15).
- [ ] On the rehearsal server only (`/gamesim` exists only with `[bot] debug = true`, which
      also turns on `/debug wipe-user`): `/gamesim start` in `#game-sim` replays a game end to
      end.
- [ ] `/refresh all` reports every part OK. Team feed channels receive one NHL.com item each.
- [ ] As a plain member, only the Everyone-tier commands show.

### 8. Ongoing operations
- Update (README "Production"):
  ```bash
  cd /opt/vezina
  sudo -u vezina .venv/bin/python scripts/backup_db.py --dest var/backup/pre-update   # safe while it runs
  sudo git -c safe.directory=/opt/vezina pull --ff-only
  sudo UV_PYTHON_INSTALL_DIR=/opt/vezina/.python uv sync --frozen --no-dev
  sudo chown -R vezina:vezina /opt/vezina && sudo chown root:root .env && sudo chmod 600 .env
  sudo systemctl restart vezina && journalctl -u vezina -n 50
  ```
  Migrations apply automatically at start. They are transactional, so a failed one leaves the
  DB untouched. `backup_db.py` uses SQLite's online backup API (no `sqlite3` command needed);
  never `cp` the database while the bot runs: the copy can be torn or miss the commits still in
  `vezina.sqlite3-wal`.
- Daily backups: install `deploy/vezina-backup.service` and `deploy/vezina-backup.timer`
  (instructions in the service file; `var/backup/`, newest 14 kept). Copy `var/backup/` and the
  rest of the state listed in README "Backups" off-site, encrypted (age/gender data).
- Rollback: `sudo systemctl stop vezina`, `sudo git -c safe.directory=/opt/vezina checkout
  <prev>`, the `uv sync` and `chown` lines, then restore the
  pre-update copy (migrations only go forward): `sudo -u vezina rm -f var/vezina.sqlite3*`,
  `sudo -u vezina cp var/backup/pre-update/vezina-<time>.sqlite3 var/vezina.sqlite3`, and
  `sudo systemctl start vezina`.

---

## Alternative: podman compose (instead of §3–5 and §8)

Files: `Containerfile`, `compose.yaml`, `.containerignore`. The persistent files are in the
repo root and gitignored: `.env`, `config.toml`, `var/`, `data/team_gifs/`,
`datasets/custom.txt`.

```bash
git clone https://github.com/Hashfastr/vezina.git && cd vezina
cp .env.example .env && $EDITOR .env                 # DISCORD_TOKEN, VEZINA_GUILD_ID
cp config.example.toml config.toml   # required (may be empty); db_path is overridden by VEZINA_DB_PATH
mkdir -p var data/team_gifs && chmod 700 var data/team_gifs && chmod 600 .env config.toml
podman compose up -d --build && podman logs -f vezina
loginctl enable-linger && systemctl --user enable podman-restart.service   # start at boot
```
- Update (README "Podman"): `git pull && podman compose build && podman compose down`, copy
  `var/vezina.sqlite3*` aside while it is stopped, then `podman compose up -d`. Not
  `podman compose up -d --build` alone: podman-compose keeps a running container unless
  `compose.yaml` changed, so the old code keeps running. Check that
  `podman inspect vezina --format '{{.Image}}'` equals
  `podman image inspect localhost/vezina:latest --format '{{.Id}}'`.
- It runs as your UID (rootless `keep-id`), with a read-only rootfs, `cap_drop: ALL` and
  no-new-privileges.
- This is rootless only: `keep-id` isn't available under rootful podman.
- With a fake token, login is refused as expected; migrations run on the mounted `var/`, and
  logos and tzdata are in the image. The root filesystem is read-only: only the mounts `var/`,
  `data/team_gifs/` and `datasets/` are writable.
- `podman compose down` stops the bot with SIGINT and gives it 30 s to close cleanly (the
  VirusTotal queue saved, the database closed). Backups: README "Backups"
  (`python3 scripts/backup_db.py` from the checkout, safe while it runs, plus cron).
- **Next production update (the live podman bot):** before the next `/setup`, add
  `moderator_ids = [<second moderator role id>]` under `[roles]` in the live `config.toml`
  and restart (`podman compose down && podman compose up -d`), so `/setup` gives that role
  moderator access too.
- The bet page (`[web]`, off by default): compose sets `VEZINA_WEB_HOST=0.0.0.0` (the
  container's interface) but publishes no port, so an update never fails on a host port in
  use. With `[web] enabled = true`, publish it in `compose.override.yaml` to the host's
  loopback only, `ports: ["127.0.0.1:<free port>:8080"]` (check `ss -ltn` first: on the
  current host 8080 and 8081 are taken by other containers), set `[web] public_url` to the
  proxy's address, and point the reverse proxy at that port (README "Bet page"; access log
  off, B17). The update adds migrations 064 and 065: take the stopped-bot copy of
  `var/vezina.sqlite3*` as above before starting it.
- Never run this and the systemd unit at the same time (same token).
