"""One exile change at a time per user (cogs.exile).

Exiling (enforce, a join, a role gained, /exile add) re-checks the list and
strips roles under exile_lock; letting out (the Exiled role taken off by hand,
config.toml sync) takes them off the list and gives the roles back under the
same lock. Without
it a pass that read "exiled" just before a release could strip the member
again after it, leaving them in #exile while off the list. Kept outside the
cog module: load_extension re-executes cog modules, so a lock table there
could exist twice. Taken before onboarding.locks.member_lock, never after.
"""

from __future__ import annotations

from vezina.services.locks import KeyedLocks

# exile_lock(user_id): a user's lock, living while someone holds or waits on it
exile_lock = KeyedLocks[int]()
