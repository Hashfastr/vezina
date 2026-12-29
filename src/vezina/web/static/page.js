/* The bet page (vezina.web; vezina-ojs.5 and .6).

   Before placing: the link's slip, built leg by leg as on /bet's panel (a
   game, its bet type, then a side; or Player bets: a team, a player, then
   a bet; on a slip with legs, "Player bets" in the game menu adds them on
   the slip's game, vezina-kv6), each leg's odds and the running cashout
   beside it, the stake on top, and Place. Afterwards: the bet placed from it, its legs' status,
   read again every minute until it settles.

   The rules and prices are all the bot's (the link's JSON API,
   vezina.web.api): this only draws what it answers and sends the member's
   picks. The first state comes embedded in the page (#bet-state). Saves
   carry the version they were made on; a slip changed elsewhere comes back
   (409) and is drawn as it is now. */
"use strict";

(() => {
  const API = `${window.location.pathname.replace(/\/+$/, "")}/api`;
  const STAKE_MAX = 1e12; // vezina.parlays.slip STAKE_MAX
  const SAVE_DELAY = 600; // ms after the last change to the stake
  const MINUTE = 60000; // an open bet is read again this often; older odds on return
  const PROPS = "props"; // the Player bets bet type (vezina.parlays.tree PROPS)
  const SEPARATOR = "────────"; // a disabled entry after "Player bets" in the game menu

  // what the page says (the bot's wording where it has one)
  const T = {
    title: "Hock(b)et(ting)",
    stakeFormat: "Type your stake as a whole number of points, like 25.",
    stakeCash: (cash) => `You have ${pts(cash)} points in cash; stake at most that.`,
    stakeMax: (max) => `The most you can stake is ${pts(max)} points.`,
    // the cash is on the member's line above; only a [parlays] max_stake is news
    stakeHint: (max) => (max ? `At most ${pts(max)} points a bet.` : ""),
    legs: "Legs", // the legs' heading while there is no kind (the empty slip says why)
    noStake: "Set your stake first.",
    noLegs: "No legs yet: add one to start.",
    refused: "Take off the legs marked above to place.",
    tooShort: "Trimmed, these odds are too short to place.",
    full: (max) => `A slip can have at most ${max} legs.`,
    noGame: "No game has odds right now.",
    noOtherGame: "No other game has odds right now.",
    noSameGame: "No other bet on this game fits your slip.",
    parlay: "Parlay: one leg per game. Add leg adds another game.",
    sameGameParlay: "Add leg adds more bets on this game.",
    playerBets: "Player bets", // tree.KINDS[PROPS]'s name
    payout: "Total Payment",
    changed: "Your slip changed elsewhere (on Discord or in another tab); here it is.",
    changedLegs: "Your slip changed before it was placed; check it and place again.",
    moved: (titles) => `Odds changed: ${titles.join(", ")}.`,
    offline: "Couldn't reach the bet page: check your connection and try again.",
    gone: "This link doesn't work any more. Use /bet on Discord for a new one.",
    failed: "Something went wrong. Reload the page and try again.",
    updating: "Updating…",
    placing: "Placing…",
    post: "Post to #the-books", // checked: the draft's `public` (the panel's POST_TO_BOOKS)
    // a placed same game parlay's note (vezina.parlays.view same_game_note)
    sameGameNote: (factor) => `Same game parlay, odds multiplied x ${factor} legs 2 onward`,
  };
  const STATUS = { open: "Open", won: "Won", lost: "Lost", push: "Push", void: "Void" };

  const main = document.getElementById("page");
  // the live region (outside #page, which is drawn anew): what is said here
  // is read out; the texts on the page show it
  const live = document.getElementById("announce");
  const ui = {}; // the slip view's lasting elements
  let state = null; // the link's state as last read (vezina.web.api state_json)
  let draft = null; // the slip as edited here: {legs, stake, public}
  let dirty = false; // `draft` has a change not sent yet
  let saveTimer = 0;
  let saving = null; // the saves in flight (a promise)
  let placing = false;
  let receivedAt = Date.now(); // when `state` was read
  let games = null; // GET games, read for the legs `gamesFor`
  let gamesFor = null;
  let gamesError = "";
  let gamesRead = 0; // the latest games request (older answers are dropped)
  let adding = null; // the leg being added: {gameId, type, team, playerId, key, props}
  // offer key -> a leg added here, not priced yet: {title, odds_milli, odds_text} as picked
  let pending = {};
  let moved = {}; // offer key -> its odds before they moved
  let placedMessage = ""; // the placed bet's banner: how placing went, or that it settled
  let linkGone = false; // the placed bet's link stopped working (404): no more updates
  let focusHeading = false; // just placed here: the placed bet's heading takes the focus
  let pollTimer = 0;
  let focusId = ""; // focus this element after the next draw

  // ---- small helpers ----------------------------------------------------------

  function pts(n) {
    return Number(n).toLocaleString("en-US");
  }

  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    for (const [name, value] of Object.entries(attrs || {})) {
      if (value === null || value === undefined || value === false) continue;
      if (name === "class") node.className = value;
      else if (name === "text") node.textContent = value;
      else if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
      else node.setAttribute(name, value === true ? "" : String(value));
    }
    for (const child of children.flat()) {
      if (child !== null && child !== undefined && child !== false) node.append(child);
    }
    return node;
  }

  function memberText() {
    return `${state.member.name} · ${pts(state.member.cash)} points`;
  }

  function legsKey(legs) {
    return JSON.stringify(legs || []);
  }

  function copyDraft(d) {
    return { legs: [...d.legs], stake: d.stake, public: d.public };
  }

  /** "BOS @ TOR: TOR moneyline" -> its game and its pick. */
  function splitTitle(title) {
    const at = title.indexOf(": ");
    return at < 0 ? ["", title] : [title.slice(0, at), title.slice(at + 2)];
  }

  function timeText(iso) {
    if (!iso) return "";
    return new Date(iso).toLocaleString(undefined, {
      weekday: "short",
      month: "short",
      day: "numeric",
      hour: "numeric",
      minute: "2-digit",
    });
  }

  /** A stake as typed ("1,000" too): {stake} (null: none) or {error}. */
  function parseStake(text) {
    const digits = text.replace(/[\s,_]/g, "");
    if (!digits) return { stake: null };
    if (!/^\d+$/.test(digits)) return { error: T.stakeFormat };
    const stake = Number(digits);
    if (stake < 1 || stake > STAKE_MAX) return { error: T.stakeFormat };
    return { stake };
  }

  /** Why the stake can't be placed, or "". */
  function stakeProblem() {
    const parsed = parseStake(ui.stake.value);
    if (parsed.error) return parsed.error;
    if (parsed.stake === null) return "";
    if (parsed.stake > state.member.cash) return T.stakeCash(state.member.cash);
    const max = state.limits.max_stake;
    if (max && parsed.stake > max) return T.stakeMax(max);
    return "";
  }

  // ---- the API ------------------------------------------------------------------

  /** {ok, status, body}; a write carries the page's header (vezina.web.api). */
  async function send(method, path, body) {
    const init = { method, headers: { Accept: "application/json" }, cache: "no-store" };
    if (body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.headers["X-Vezina-Bet"] = "1";
      init.body = JSON.stringify(body);
    }
    let response;
    try {
      response = await fetch(`${API}/${path}`, init);
    } catch {
      return { ok: false, status: 0, body: { error: T.offline } };
    }
    let data = null;
    try {
      data = await response.json();
    } catch {
      data = null;
    }
    if (!data || typeof data !== "object") {
      data = { error: response.status === 404 ? T.gone : T.failed };
    }
    return { ok: response.ok, status: response.status, body: data };
  }

  // ---- the state ----------------------------------------------------------------

  /** Take `next` (a state read from the bot); `adopt`: its slip replaces the
      one edited here (a conflict, a refresh, a failed write). */
  function applyState(next, adopt) {
    const before = state;
    state = next;
    receivedAt = Date.now();
    if (state.bet) {
      showPlaced();
      return;
    }
    if (!ui.stake) buildSlip();
    const announce = noteMoves(before, next);
    if (adopt || !draft || !dirty) {
      const legsChanged = !draft || legsKey(draft.legs) !== legsKey(next.draft.legs);
      draft = copyDraft(next.draft);
      if (adopt) dirty = false;
      if (adopt || document.activeElement !== ui.stake) {
        ui.stake.value = draft.stake === null ? "" : String(draft.stake);
      }
      ui.post.checked = draft.public;
      if (legsChanged && adding) adding = newAdding(); // its menus were for the old legs
    }
    for (const key of Object.keys(pending)) {
      if (next.draft.legs.includes(key)) delete pending[key];
    }
    if (gamesFor !== legsKey(next.draft.legs)) loadGames();
    drawSlip();
    if (announce) say(announce);
  }

  /** A refused request's state (`body.state`) taken back; placed elsewhere
      (on Discord, in another tab), the refusal says so on the placed bet.
      A refusal arriving once the bet is shown changes nothing: its receipt stays. */
  function adoptRefused(body) {
    if (state.bet) return;
    if (body.state.bet) placedMessage = body.error;
    applyState(body.state, true);
  }

  /** Remember the legs whose odds moved since `before`, or since they were
      picked (`pending`): what to say. */
  function noteMoves(before, next) {
    const legs = next.slip ? next.slip.legs : [];
    const keys = new Set(legs.map((leg) => leg.key));
    for (const key of Object.keys(moved)) if (!keys.has(key)) delete moved[key];
    if (!before || !before.slip) return "";
    const old = new Map(before.slip.legs.map((leg) => [leg.key, leg]));
    const titles = [];
    for (const leg of legs) {
      const was = old.get(leg.key) || pending[leg.key];
      if (!was || was.odds_milli === null || leg.odds_milli === null) continue;
      if (was.odds_milli !== leg.odds_milli) {
        moved[leg.key] = was.odds_text;
        titles.push(`${splitTitle(leg.title)[1]} ${leg.odds_text}`);
      }
    }
    return titles.length ? T.moved(titles) : "";
  }

  async function loadGames() {
    const basis = legsKey(state.draft.legs);
    const read = ++gamesRead;
    const answer = await send("GET", "games");
    if (read !== gamesRead || state.bet) return;
    if (answer.ok) {
      games = answer.body;
      gamesFor = basis;
      gamesError = "";
      if (basis !== legsKey(state.draft.legs)) {
        loadGames(); // the legs changed meanwhile
        return;
      }
      if (adding && adding.gameId === null) pickOnlyGame();
      // opened while loading: its game menu couldn't take the focus then
      if (adding && document.activeElement === document.body) focusId = "add-game";
    } else if (answer.body.state) {
      adoptRefused(answer.body);
      return;
    } else {
      games = null;
      gamesFor = null;
      gamesError = answer.body.error;
    }
    drawSlip();
  }

  function gamesReady() {
    return games !== null && gamesFor === legsKey(draft.legs);
  }

  // ---- saving -------------------------------------------------------------------

  function saveSoon(delay) {
    dirty = true;
    clearTimeout(saveTimer);
    saveTimer = setTimeout(flush, delay);
  }

  /** Send the slip's changes now; resolves once nothing is left to send:
      true, or false when a save was refused (the slip is the bot's again). */
  function flush() {
    clearTimeout(saveTimer);
    if (!saving) {
      saving = saveAll().finally(() => {
        saving = null;
      });
    }
    return saving;
  }

  async function saveAll() {
    while (dirty) {
      dirty = false;
      const sent = copyDraft(draft);
      const answer = await send("PUT", "draft", { draft: sent, version: state.version });
      if (answer.ok) {
        applyState(answer.body, false);
        continue;
      }
      dirty = false;
      clearTimeout(saveTimer);
      pending = {};
      if (answer.body.state) adoptRefused(answer.body);
      else applyState(state, true);
      sayError(answer.body.error);
      return false;
    }
    return true;
  }

  // ---- the slip view --------------------------------------------------------------

  function buildSlip() {
    document.title = T.title;
    main.replaceChildren(
      el(
        "header",
        { class: "card top" },
        el(
          "div",
          { class: "who" },
          el("h1", { text: T.title }),
          (ui.member = el("p", { class: "muted" })),
        ),
        el(
          "div",
          { class: "stake" },
          el("label", { for: "stake", text: "Stake (points)" }),
          (ui.stake = el("input", {
            id: "stake",
            type: "text",
            inputmode: "numeric",
            autocomplete: "off",
            placeholder: "Points, like 25",
            "aria-describedby": "stake-note",
            oninput: onStake,
          })),
          (ui.stakeNote = el("p", { id: "stake-note", class: "hint" })),
        ),
      ),
      el(
        "section",
        { class: "card", "aria-labelledby": "legs-title" },
        (ui.kind = el("h2", { id: "legs-title" })), // the slip's kind heads its legs
        // role: a list styled without markers isn't one to VoiceOver otherwise
        (ui.legs = el("ol", { class: "legs", role: "list" })),
        el(
          "div",
          { class: "add" },
          (ui.add = el("button", {
            type: "button",
            id: "add",
            class: "secondary",
            text: "+ Add leg",
            "aria-describedby": "add-note",
            onclick: openAdding,
          })),
          (ui.addNote = el("p", { id: "add-note", class: "hint" })),
        ),
      ),
      el(
        "section",
        { class: "card summary", "aria-label": "Your bet" },
        (ui.totals = el("dl", { class: "totals" })),
        (ui.trim = el("p", { class: "hint" })),
        (ui.problem = el("p", { class: "hint" })),
        el(
          "div",
          { class: "choice audience" },
          (ui.post = el("input", {
            type: "checkbox",
            id: "post-public",
            onchange: () => {
              draft.public = ui.post.checked;
              saveSoon(0);
            },
          })),
          el("label", { for: "post-public", text: T.post }),
        ),
        (ui.error = el("p", { class: "error", role: "alert" })),
        (ui.status = el("p", { class: "status" })), // read out through `live`
        (ui.place = el("button", {
          type: "button",
          id: "place",
          class: "primary",
          "aria-describedby": "place-note",
          onclick: place,
        })),
        (ui.placeNote = el("p", { id: "place-note", class: "hint" })),
      ),
    );
  }

  /** The legs drawn as priced: as many as lead both the slip here and the bot's. */
  function pricedCount() {
    const priced = state.slip ? state.slip.legs : [];
    let n = 0;
    while (n < draft.legs.length && n < priced.length && draft.legs[n] === priced[n].key) n++;
    return n;
  }

  function sameLegs() {
    return legsKey(draft.legs) === legsKey(state.draft.legs);
  }

  function drawSlip() {
    if (!ui.stake || state.bet) return;
    const slip = state.slip;
    const current = sameLegs();
    ui.member.textContent = memberText();
    ui.kind.textContent = current ? slip.kind || T.legs : T.updating;
    // placing sends the stake and audience as they are: no change meanwhile
    ui.stake.disabled = placing;
    ui.post.disabled = placing;
    drawStakeNote();
    drawLegs();
    drawAdd();
    drawSummary(current);
    if (focusId) {
      const target = document.getElementById(focusId);
      focusId = "";
      if (target) target.focus();
    }
  }

  function drawStakeNote() {
    const problem = stakeProblem();
    ui.stakeNote.textContent = problem || T.stakeHint(state.limits.max_stake);
    ui.stakeNote.classList.toggle("error", Boolean(problem));
    ui.stake.setAttribute("aria-invalid", problem ? "true" : "false");
  }

  function drawLegs() {
    const keep = document.activeElement && document.activeElement.id;
    const count = pricedCount();
    const rows = draft.legs.map((key, n) => legRow(key, n, n < count ? state.slip.legs[n] : null));
    if (adding) rows.push(addingRow());
    if (!rows.length) rows.push(el("li", { class: "empty", text: T.noLegs }));
    ui.legs.replaceChildren(...rows);
    if (keep && !focusId && !document.activeElement.id) {
      const again = document.getElementById(keep);
      if (again) again.focus();
    }
  }

  function legRow(key, n, priced) {
    const title = priced ? priced.title : pending[key] ? pending[key].title : `Leg ${n + 1}`;
    const [game, pick] = splitTitle(title);
    const refusal = priced && priced.refusal;
    let note = null;
    if (refusal) note = el("p", { class: "note refusal" }, refusal);
    else if (priced && moved[key]) {
      note = el("p", { class: "note moved" }, `Odds moved from ${moved[key]}.`);
    }
    const odds = priced ? priced.odds_text || "—" : "…";
    const cashout = priced && priced.cashout !== null ? pts(priced.cashout) : priced ? "—" : "…";
    return el(
      "li",
      { class: `leg${refusal ? " refused" : ""}${priced ? "" : " pending"}` },
      el("span", { class: "no", "aria-hidden": "true", text: String(n + 1) }),
      el(
        "div",
        { class: "pick" },
        game ? el("span", { class: "game", text: game }) : null,
        el("strong", { text: pick }),
      ),
      el(
        "div",
        { class: "nums" },
        el("span", { class: "odds" }, el("span", { class: "label", text: "Odds " }), odds),
        el("span", { class: "cashout" }, el("span", { class: "label", text: "Cashout " }), cashout),
      ),
      el(
        "button",
        {
          type: "button",
          class: "remove",
          id: `remove-${n}`,
          "aria-label": `Remove leg ${n + 1}: ${title}`,
          disabled: placing,
          // a double click's second lands on the next leg's ×, drawn in its place
          onclick: (event) => event.detail < 2 && removeLeg(n),
        },
        "×",
      ),
      note,
    );
  }

  // ---- adding a leg ---------------------------------------------------------------

  function step(id, label, control) {
    return el("div", { class: "step" }, el("label", { for: id, text: label }), control);
  }

  /** A menu: `items` are {value, label} or {label, options: [...]} (a group). */
  function menu(id, placeholder, items, value, onChange) {
    const node = el("select", { id });
    node.append(el("option", { value: "", disabled: true, text: placeholder }));
    const option = (item) =>
      item.separator
        ? el("option", { value: "", disabled: true, text: SEPARATOR })
        : el("option", { value: item.value, text: item.label });
    for (const item of items) {
      const group = item.options && el("optgroup", { label: item.label }, item.options.map(option));
      node.append(group || option(item));
    }
    node.value = value === null || value === undefined ? "" : String(value);
    node.addEventListener("change", () => onChange(node.value));
    return node;
  }

  function waiting(id, text) {
    return el("select", { id, disabled: true }, el("option", { text }));
  }

  function game(id) {
    return games.games.find((g) => g.id === id) || null;
  }

  function addableGames() {
    return gamesReady() ? games.games.filter((g) => g.branch !== null) : [];
  }

  /** The slip's game when more bets on it may be player bets: the game
      menu's "Player bets" (a same game parlay; its game bets aren't offered
      here, vezina-kv6), or null. */
  function playerBetsGame() {
    const found = addableGames().find((g) => g.branch === "same_game");
    return found && found.bet_types.some((t) => t.key === PROPS) ? found : null;
  }

  /** The game menu: "Player bets" on the slip's game, a separator, then the
      other games. */
  function gameItems() {
    const items = addableGames()
      .filter((g) => g.branch !== "same_game")
      .map((g) => ({ value: g.id, label: g.title }));
    if (playerBetsGame()) {
      if (items.length) items.unshift({ separator: true });
      items.unshift({ value: PROPS, label: T.playerBets });
    }
    return items;
  }

  /** The one game the menu offers, picked for the member; not "Player bets"
      (picking it reads the game's props). */
  function onlyGame() {
    const items = gameItems();
    return items.length === 1 && items[0].value !== PROPS ? items[0].value : null;
  }

  function pickOnlyGame() {
    adding.gameId = onlyGame();
  }

  function addingRow() {
    const n = draft.legs.length;
    const steps = el("div", { class: "steps" });
    let odds = "";
    let note = null;
    if (!gamesReady()) {
      const text = gamesError ? "—" : "Loading games…";
      steps.append(step("add-game", "Game", waiting("add-game", text)));
      if (gamesError) note = el("p", { class: "note refusal", text: gamesError });
    } else {
      const items = gameItems();
      const picked = adding.gameId === null ? null : game(adding.gameId);
      // the slip's game is picked as "Player bets": its bet type goes with it
      const playerBets = picked !== null && picked.branch === "same_game";
      const gameMenu = menu("add-game", "Pick a game", items, playerBets ? PROPS : adding.gameId, pickGame);
      steps.append(step("add-game", "Game", gameMenu));
      if (!items.length) note = el("p", { class: "note refusal", text: addAnswer().text });
      if (picked) note = gameSteps(steps, picked, playerBets) || note;
      if (adding.key) odds = adding.bet.odds_text;
    }
    steps.append(
      el(
        "div",
        { class: "step confirm" },
        el("button", {
          type: "button",
          id: "add-confirm",
          class: "primary",
          text: "Add to slip",
          disabled: !adding.key || placing,
          onclick: addLeg,
        }),
      ),
    );
    return el(
      "li",
      { class: "leg adding", "aria-label": `New leg ${n + 1}` },
      el("span", { class: "no", "aria-hidden": "true", text: String(n + 1) }),
      steps,
      el(
        "div",
        { class: "nums" },
        el("span", { class: "odds" }, el("span", { class: "label", text: "Odds " }), odds || "—"),
      ),
      el(
        "button",
        {
          type: "button",
          class: "remove",
          id: "add-cancel",
          "aria-label": "Cancel this leg",
          onclick: cancelAdding,
        },
        "×",
      ),
      note,
    );
  }

  /** The picked game's steps: its bet type (none for "Player bets" on the
      slip's game: the only one), then a side or the player bets' steps; the
      refusal to show, or null. */
  function gameSteps(steps, picked, playerBets) {
    if (!playerBets && adding.type === PROPS) steps.append(chosenType());
    else if (!playerBets) {
      const types = picked.bet_types.map((t) => ({ value: t.key, label: t.name }));
      const typeMenu = menu("add-type", "Pick a bet type", types, adding.type, pickType);
      steps.append(step("add-type", "Bet type", typeMenu));
    }
    if (adding.type === PROPS) return propSteps(steps, picked);
    if (adding.type) {
      const bets = picked.sides[adding.type] || [];
      const sides = bets.map((s) => ({ value: s.key, label: s.label }));
      const pick = (key) => pickBet(key, bets);
      steps.append(
        step("add-bet", "Bet", menu("add-bet", "Pick your bet", sides, adding.key, pick)),
      );
    }
    return null;
  }

  /** The bet type Player bets, picked: what replaces its menu, and the way
      back to it. */
  function chosenType() {
    return el(
      "div",
      { class: "step" },
      el("span", { class: "step-label", text: "Bet type" }),
      el(
        "p",
        { class: "chosen" },
        el("span", { text: T.playerBets }),
        el("button", {
          type: "button",
          id: "add-type-change",
          class: "link",
          "aria-label": "Change the bet type",
          text: "Change",
          onclick: changeType,
        }),
      ),
    );
  }

  function teamRadioId(team) {
    return `add-team-${team === "-" ? "other" : team}`;
  }

  /** The Team step: a radio per team (`order`), or `waitingText` while the
      props load. */
  function teamChoice(order, label, waitingText) {
    const radios = order.map((team) => {
      const id = teamRadioId(team);
      const radio = el("input", {
        type: "radio",
        name: "add-team",
        id,
        value: team,
        onchange: () => pickTeam(team),
      });
      radio.checked = adding.team === team;
      return el("div", { class: "choice" }, radio, el("label", { for: id, text: label(team) }));
    });
    return el(
      "fieldset",
      { class: "step team", id: "add-team", "aria-busy": waitingText ? "true" : null },
      el("legend", { text: "Team" }),
      waitingText ? el("p", { class: "hint", text: waitingText }) : el("div", { class: "choices" }, radios),
    );
  }

  /** Player bets' steps: a team, a player, then a bet; or why there are none. */
  function propSteps(steps, picked) {
    const props = adding.props;
    if (!props || props.loading) {
      steps.append(teamChoice([], null, "Loading player bets…"));
      return null;
    }
    if (props.error || !props.list.length) {
      const why = props.error || props.problem || T.noSameGame;
      return el("p", { class: "note refusal", text: why });
    }
    const teams = new Map();
    for (const prop of props.list) {
      const team = prop.team || "-";
      if (!teams.has(team)) teams.set(team, []);
      teams.get(team).push(prop);
    }
    const rank = (t) => (t === picked.away ? 0 : t === picked.home ? 1 : t === "-" ? 3 : 2);
    const order = [...teams.keys()].sort((a, b) => rank(a) - rank(b) || a.localeCompare(b));
    // the abbreviation only (side by side, owner): "TOR", not "TOR: Toronto Maple Leafs"
    const others = teams.size === 1 ? "Every player" : "Other players";
    const teamLabel = (t) => (t === "-" ? others : t);
    steps.append(teamChoice(order, teamLabel, ""));
    if (!adding.team || !teams.has(adding.team)) return null;
    const players = new Map();
    for (const prop of teams.get(adding.team)) players.set(prop.player_id, prop.player);
    const surname = (name) => String(name).trim().split(/\s+/).pop().toLowerCase();
    const bySurname = (a, b) =>
      surname(a[1]).localeCompare(surname(b[1])) || String(a[1]).localeCompare(String(b[1]));
    const playerItems = [...players.entries()]
      .sort(bySurname)
      .map(([id, name]) => ({ value: id, label: name }));
    const playerId = adding.playerId;
    const playerMenu = menu("add-player", "Pick a player", playerItems, playerId, pickPlayer);
    steps.append(step("add-player", "Player", playerMenu));
    if (adding.playerId === null) return null;
    const markets = new Map();
    for (const prop of props.list) {
      if (prop.player_id !== adding.playerId) continue;
      if (!markets.has(prop.market_name)) markets.set(prop.market_name, []);
      markets.get(prop.market_name).push({ value: prop.key, label: prop.label });
    }
    // grouped by market when the player has bets in more than one
    const betItems =
      markets.size > 1
        ? [...markets.entries()].map(([label, options]) => ({ label, options }))
        : [...markets.values()].flat();
    const pick = (key) => pickBet(key, props.list);
    steps.append(
      step("add-bet", "Bet", menu("add-bet", "Pick your bet", betItems, adding.key, pick)),
    );
    return null;
  }

  function newAdding() {
    // the picks so far; `key` and `bet` (api side_json): the bet picked, ready to add
    const fresh = { gameId: null, type: null, team: null, playerId: null, props: null };
    Object.assign(fresh, { key: null, bet: null });
    fresh.gameId = onlyGame();
    return fresh;
  }

  function openAdding() {
    adding = newAdding();
    focusId = "add-game";
    drawSlip();
  }

  function cancelAdding() {
    adding = null;
    focusId = "add";
    drawSlip();
  }

  /** A game, or PROPS: "Player bets" on the slip's game. */
  function pickGame(value) {
    const same = value === PROPS ? playerBetsGame() : null;
    const gameId = same ? same.id : Number(value);
    Object.assign(adding, { gameId, type: same ? PROPS : null, team: null, playerId: null });
    Object.assign(adding, { key: null, props: null });
    focusId = "add-game";
    if (same) loadProps(adding);
    drawSlip();
  }

  function pickType(value) {
    Object.assign(adding, { type: value, team: null, playerId: null, key: null, props: null });
    // Player bets replaces the menu (chosenType): its Change button keeps the focus
    focusId = value === PROPS ? "add-type-change" : "add-type";
    if (value === PROPS) loadProps(adding);
    drawSlip();
  }

  function changeType() {
    Object.assign(adding, { type: null, team: null, playerId: null, key: null, props: null });
    focusId = "add-type";
    drawSlip();
  }

  async function loadProps(asked) {
    const loading = { loading: true };
    asked.props = loading;
    const answer = await send("GET", `games/${asked.gameId}/props`);
    if (adding !== asked || asked.props !== loading) return; // picked something else meanwhile
    if (answer.ok) asked.props = { list: answer.body.props, problem: answer.body.problem };
    else if (answer.body.state) {
      adoptRefused(answer.body);
      return;
    } else asked.props = { error: answer.body.error };
    drawSlip();
  }

  function pickTeam(value) {
    Object.assign(adding, { team: value, playerId: null, key: null });
    focusId = teamRadioId(value);
    drawSlip();
  }

  function pickPlayer(value) {
    Object.assign(adding, { playerId: Number(value), key: null });
    focusId = "add-player";
    drawSlip();
  }

  /** The bet `key` picked from `bets` (a game's sides or its player bets). */
  function pickBet(key, bets) {
    const bet = bets.find((b) => b.key === key);
    if (!bet) return;
    Object.assign(adding, { key, bet });
    focusId = "add-bet";
    drawSlip();
  }

  function addLeg() {
    if (!adding || !adding.key) return;
    const { title, odds_milli, odds_text } = adding.bet; // its odds: what a move is from
    pending[adding.key] = { title, odds_milli, odds_text };
    draft.legs = [...draft.legs, adding.key];
    adding = null;
    focusId = "add";
    clearMessages();
    saveSoon(0);
    drawSlip();
  }

  function removeLeg(n) {
    draft.legs = draft.legs.filter((_, i) => i !== n);
    focusId = n < draft.legs.length ? `remove-${n}` : "add";
    clearMessages();
    saveSoon(0);
    drawSlip();
  }

  /** Whether one more leg can be added and, either way, what to say. */
  function addAnswer() {
    const max = state.limits.max_legs;
    if (draft.legs.length >= max) return { ok: false, text: T.full(max) };
    if (!gamesReady() || !sameLegs()) return { ok: true, text: "" };
    const legs = state.slip.legs.filter((leg) => !leg.refusal);
    if (!gameItems().length) {
      let text = legs.length === 0 ? T.noGame : state.slip.same_game ? T.noSameGame : T.noOtherGame;
      if (games.problem) text = `${text} ${games.problem}`;
      return { ok: false, text };
    }
    if (legs.length > 1) {
      return { ok: true, text: state.slip.same_game ? T.sameGameParlay : T.parlay };
    }
    return { ok: true, text: "" };
  }

  function drawAdd() {
    const answer = addAnswer();
    ui.add.hidden = Boolean(adding);
    ui.add.disabled = !answer.ok || placing;
    ui.addNote.textContent = adding ? "" : answer.text;
  }

  // ---- the summary and placing ------------------------------------------------------

  function row(term, value) {
    return el("div", { class: "row" }, el("dt", { text: term }), el("dd", { text: value }));
  }

  function drawSummary(current) {
    const slip = state.slip;
    // the totals are the bot's for its stake: stale while another is typed
    const typed = parseStake(ui.stake.value);
    const fresh = current && !typed.error && typed.stake === state.draft.stake;
    ui.totals.classList.toggle("stale", !fresh);
    ui.totals.setAttribute("aria-busy", fresh ? "false" : "true");
    ui.totals.replaceChildren(
      row("Total odds", slip.odds_text || "—"),
      row(T.payout, slip.payout !== null ? `${pts(slip.payout)} points` : "—"),
    );
    ui.trim.textContent = slip.same_game ? slip.same_game.text : "";
    ui.problem.textContent = state.problem || "";
    const blocked = placeBlock();
    const kind = current && slip.kind ? slip.kind.toLowerCase() : "bet";
    ui.place.textContent = placing ? T.placing : `Place ${kind}`;
    ui.place.disabled = placing || blocked !== null;
    ui.placeNote.textContent = placing || blocked === null ? "" : blocked;
  }

  /** Why Place can't be pressed now, or null: it can. An empty slip's is ""
      (its legs say "No legs yet"). */
  function placeBlock() {
    if (!draft.legs.length) return "";
    if (!sameLegs()) return T.updating; // a leg added or removed here: not priced yet
    if (state.slip.legs.some((leg) => leg.refusal)) return T.refused;
    const stake = stakeProblem();
    if (stake) return stake;
    if (parseStake(ui.stake.value).stake === null) return T.noStake;
    if (state.slip.too_short) return T.tooShort;
    return null;
  }

  function onStake() {
    const parsed = parseStake(ui.stake.value);
    if (!parsed.error && parsed.stake !== draft.stake) {
      draft.stake = parsed.stake;
      saveSoon(SAVE_DELAY);
    }
    drawStakeNote();
    drawSummary(sameLegs());
  }

  async function place() {
    if (placing || placeBlock() !== null) return;
    const shown = state.slip.legs.map((leg) => [leg.key, leg.odds_milli]);
    placing = true;
    clearMessages();
    drawSlip();
    const saved = await flush();
    placing = false;
    if (state.bet) return; // placed elsewhere: showing it already
    if (!saved) {
      drawSlip(); // the refused save said why
      return;
    }
    const now = state.slip.legs.map((leg) => [leg.key, leg.odds_milli]);
    if (JSON.stringify(now.map(([key]) => key)) !== JSON.stringify(shown.map(([key]) => key))) {
      drawSlip();
      sayError(T.changedLegs);
      return;
    }
    placing = true;
    drawSlip();
    const answer = await send("POST", "place", {
      version: state.version,
      public: draft.public,
      odds: shown.map(([, odds]) => odds),
    });
    placing = false;
    if (answer.ok) {
      placedMessage = answer.body.message;
      focusHeading = true;
      applyState(answer.body.state, true);
      return;
    }
    if (answer.body.state) adoptRefused(answer.body);
    else drawSlip();
    sayError(answer.body.error);
  }

  async function refresh() {
    if (!(await flush())) return; // the refused save said why
    const answer = await send("GET", "state");
    if (!answer.ok) {
      sayError(answer.body.error);
      return;
    }
    const changed = answer.body.version !== state.version;
    clearMessages();
    gamesFor = null; // the add-leg menus' odds are as old: read them again
    applyState(answer.body, true);
    if (changed && !state.bet) say(T.changed);
  }

  // ---- messages -------------------------------------------------------------------

  /** The member acted: last time's errors and moved-odds notes are read. */
  function clearMessages() {
    moved = {};
    if (ui.error) ui.error.textContent = "";
    if (ui.status) ui.status.textContent = "";
    announce("");
  }

  function sayError(text) {
    if (ui.error) ui.error.textContent = text;
  }

  function say(text) {
    if (ui.status) ui.status.textContent = text;
    announce(text);
  }

  function announce(text) {
    if (live) live.textContent = text;
  }

  // ---- the placed bet ------------------------------------------------------------------

  function chip(status) {
    return el("span", { class: `chip ${status}`, text: STATUS[status] || status });
  }

  function showPlaced() {
    const bet = state.bet;
    for (const key of Object.keys(ui)) delete ui[key];
    clearTimeout(saveTimer);
    document.title = `${bet.kind} #${bet.id}`;
    const factor = bet.same_game_factor;
    const legs = bet.legs.map((leg) => {
      const [game, pick] = splitTitle(leg.title);
      return el(
        "li",
        { class: `leg placed ${leg.status}` },
        el("span", { class: "no", "aria-hidden": "true", text: String(leg.no) }),
        el(
          "div",
          { class: "pick" },
          el("span", { class: "game", text: `${game} · ${timeText(leg.start)}` }),
          el("strong", { text: pick }),
        ),
        el("div", { class: "nums" }, el("span", { class: "odds", text: leg.odds_text })),
        chip(leg.status),
      );
    });
    const open = bet.status === "open";
    const updating = open && !linkGone;
    const when = [`Placed ${timeText(bet.placed_at)}.`];
    if (bet.settled_at) when.push(`Settled ${timeText(bet.settled_at)}.`);
    if (updating) when.push("This page updates every minute until the bet settles.");
    const message = linkGone ? T.gone : placedMessage;
    const heading = el("h1", { tabindex: "-1", text: `${bet.kind} #${bet.id}` });
    main.replaceChildren(
      el(
        "header",
        { class: "card top" },
        el(
          "div",
          { class: "who" },
          heading,
          el("p", { class: "muted", text: memberText() }),
        ),
        el("p", { class: "kind" }, chip(bet.status)),
      ),
      el("p", { class: "status banner", text: message }), // read out through `live`
      el(
        "section",
        { class: "card", "aria-labelledby": "legs-title" },
        el("h2", { id: "legs-title", text: "Legs" }),
        el("ol", { class: "legs", role: "list" }, legs),
      ),
      el(
        "section",
        { class: "card summary", "aria-label": "Your bet" },
        el(
          "dl",
          { class: "totals" },
          row("Stake", `${pts(bet.stake)} points`),
          row("Odds", bet.odds_text),
          open
            ? row(T.payout, `${pts(bet.payout_if_won)} points`)
            : row("Result", bet.result),
        ),
        factor ? el("p", { class: "hint", text: T.sameGameNote(factor) }) : null,
        el("p", { class: "hint", text: when.join(" ") }),
      ),
    );
    announce(message);
    placedMessage = "";
    if (focusHeading) {
      focusHeading = false;
      heading.focus();
    }
    clearTimeout(pollTimer);
    if (updating) pollTimer = setTimeout(poll, MINUTE);
  }

  async function poll() {
    if (document.hidden) {
      pollTimer = setTimeout(poll, MINUTE);
      return;
    }
    const answer = await send("GET", "state");
    if (answer.ok) {
      const bet = answer.body.bet;
      if (bet && bet.status !== state.bet.status) placedMessage = `Settled. ${bet.result}.`;
      applyState(answer.body, true);
      return;
    }
    if (answer.status === 404) {
      linkGone = true;
      showPlaced();
      return;
    }
    pollTimer = setTimeout(poll, MINUTE);
  }

  // ---- start --------------------------------------------------------------------------

  function start() {
    let data;
    try {
      data = JSON.parse(document.getElementById("bet-state").textContent);
    } catch {
      data = { error: T.failed };
    }
    if (!data.state) {
      main.replaceChildren(
        el(
          "section",
          { class: "card" },
          el("h1", { text: T.title }),
          el("p", { class: "error", role: "alert", text: data.error }),
        ),
      );
      return;
    }
    applyState(data.state, true);
    if (!state.bet && !draft.legs.length) openAdding();
    document.addEventListener("visibilitychange", () => {
      if (document.hidden || state.bet || !ui.stake) return;
      if (Date.now() - receivedAt > MINUTE) refresh();
    });
  }

  start();
})();
