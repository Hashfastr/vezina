"""The bet slip web page (epic vezina-ojs): a member's private link to build and
follow a bet in the browser, besides the Discord slip.

- `app`: the aiohttp application (`make_app`): routes, the security headers
  every response carries, the plain 404 page, static files. No listener:
  cogs.web serves it while the bot runs, with [web] enabled.
- `links`: bet links (bet_links): tokens stored hashed, their lifetime,
  attaching a placed bet, cleanup (cogs.web's hourly loop).
- `api`: a link's paths, /<token> (the page) and its JSON API under
  /<token>/api (state, games, props, draft, place), over the shared slip
  rules and placing; `limits`: their per-IP and per-link rate limits.
- `shell`: the page's HTML, the link's state embedded as JSON.
- `static/`: the page's script (page.js: the slip, built and placed, then
  the placed bet) and styles, served under /static/ from the package
  itself: no build step, no CDN.
"""
