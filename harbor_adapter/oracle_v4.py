"""oracle_v4: the Harbor adapter's reference policy. It reads no hidden state.

Same strategy as harbor_adapter/oracle_v3.py (the privileged script, kept for
comparison), with every read of hidden world state replaced. Each input is one
of:

  * what the public tools show the managed club: the scout's ability band of
    any player (the policy uses its centre), youth potential stars, age,
    position, form to one decimal, contract and listing status; the morale and
    fatigue bands of its own players; its own finances, facilities, reputation
    and board confidence; the league table and fixtures; the offers it has
    made and received, and the answers to them;
  * its own history: the fees it paid, the wages it agreed, the academy
    rating of a player it promoted, a wage demand a counter-offer revealed;
  * the engine's formulas and parameters: value, wage and growth curves,
    market multipliers, income and scoring rules. These are not world state,
    but rules.md does not disclose them; an agent has to learn them by playing.

It does not read true ability or potential, hidden player traits
(professionalism, ageing offset, style preference), another club's beliefs,
budget, asking price or negotiation style, the random streams, exact morale or
fatigue, or opponents' tactics.

Two limits on that claim. The policy takes the public values straight from
game.world, not through the query tools, so the 30-queries-per-stop budget
does not bind it: it looks at every player's band at every stop. And money the
tools round to 0.1M is read unrounded.

Every action goes through the public tool interface, as in v2 and v3. The
defaults are the best settings a search found in the Harbor task's world
(seed 1; see harbor_adapter/tune_oracle.py), so the score is fitted to that
world. harbor_adapter/record_oracle.py records the action log the task replays.
"""

from __future__ import annotations

import math

from baselines.base import call, handle_draft
from engine.core.params import CENTS_PER_M, M
from engine.domain.contract import wage_ask
from engine.domain.player import POS_ATK_WEIGHT, POS_DEF_WEIGHT
from engine.domain.transfer import quantize_ask, value_from_ability
from engine.obs.observation import _fatigue_band, _morale_band
from engine.sim import scouting
from engine.sim.lineup import FORMATION_SLOTS, pos_fit

# -- tuning (module globals; configure() overrides them per run) --------------
WAGE_CAP = 0.82          # bill/revenue ceiling after any signing (warning 0.85)
WAGE_CAP_RACE = 0.84     # ... relaxed while chasing squad dominance
RENEW_WAGE_CAP = 0.84    # a renewal may go slightly closer to the line
RESERVE_REV_FRAC = 0.05  # cash reserve as fraction of annual revenue
MIN_RESERVE_M = 5.0
BUY_MARGIN = 1.18        # worth must beat effective cost by this factor
BUY_MARGIN_RACE = 0.45   # ... for XI upgrades while not yet dominant (honors
                         # are worth far more than the ln-compressed VA loss)
RAID_MARGIN = 0.6        # ... for a title rival's best-XI player (double swing)
DOMINANCE_GAP = 45       # fixed-point best-16 lead over the best rival we want
KEEP_DEPTH = 19          # never sell below this many seniors
FINAL_KEEP_DEPTH = 21    # ... and keep more in the final (snapshot) season
PROSPECT_AGE = 23
PROSPECT_GAP = 100       # fixed-point PA-CA headroom to count as a prospect
PROSPECT_MAX_SENIORS = 26  # prospects only fill spare slots, never crowd stars
INVENTORY_MAX_SENIORS = 28  # pure trading stock only fills the last free slots
PROMOTE_PA_FLOOR = 1250  # fixed-point PA to earn a senior squad slot
JUNK_VALUE_M = 1.2       # sub-scale assets get released to free trading slots
PROJ_FATIGUE = 15.0      # mid-stretch fatigue projection for lineup choice
MORALE_FARM_BELOW = 85.0  # re-renew (+5 morale each) players whose morale band
                         # is at or below this (high 85, ok 57.5, low 30)
FARM_WAGE_CAP = 0.79     # farm renewals stop well short of the warning line
FARM_BUMP_MAX = 1.10     # never farm a raise beyond this multiple of wage
EMERGENCY_CONF = 32.0    # board confidence below this = survival mode (the
                         # vote zone starts at 20, hard fire at 10; reacting
                         # at 32 leaves a full month of margin)
EMERGENCY_MARGIN = 0.45  # any XI upgrade at any price while in survival mode
FRINGE_WAGE_CAP = 0.70   # prospects/inventory never push the bill above this
FORMATIONS = ("4-3-3", "4-4-2", "3-5-2")
HONORS_PREMIUM = 1.2     # XI-upgrade premium in _hold_worth
UPGRADE_GAP = 20         # fixed-point CA over the 11th man to count as upgrade
BUY_MAX_AGE = 31         # oldest transfer target
RENEW_DUE_MONTHS = 13    # renew when this many months are left
STADIUM_MIN_YEARS = 11   # expand only with this many seasons left
STADIUM_CASH_MULT = 1.0  # ... and cash above this many wage bills (+20M)
FARM_BOUGHT_YEARS_LEFT = 8   # morale-farm bought players while this many seasons
                         # remain (their fee liability only matters at the end)
FARM_RACE_BUMP = 0.3     # extra FARM_BUMP_MAX while within FARM_GAP of a rival
FARM_GAP = 150           # fixed-point best-16 lead below which the farm widens
CAPFILL = True           # fill the score's counted-cash cap at the snapshots
CAPFILL_FROM_DAY = 240   # last fixed stop before the day-300 settlement
CAPFILL_MARGIN = 1.03    # overshoot: a short cap costs 0.7/unit, a long one ~0.17

# -- v4: what stands in for the hidden reads ------------------------------------
BID_K = 1.0              # bid = our estimate of the seller's accept threshold
                         # times this
COUNTER_MAX = 0.0        # accept a seller's counter up to this multiple of our
                         # bid (0 = never)
SELL_COUNTER = 0.0       # ask a bidder for this mark-up over his bid; he walks
                         # if it is more than he would pay (0 = sell at his bid)
WAGE_PROBE = False       # learn a player's wage demand from his counter-offer
                         # (see _offer_contract)

_DEMAND_TOP = 1.05       # a player accepts between 0.90 and 1.05 of his ask
_PROBE_FRAC = 0.899      # a first offer at this share of the ask draws a
                         # counter for any demand in that range
_FORM_SLACK = 1.008      # form is shown to one decimal: cover the rounding
_PROFESSIONALISM = 1.0   # hidden per player (0.5 to 1.5): use the middle
_AGING_OFFSET = 0.5      # hidden per player (-1 to 2 years): use the middle
_MORALE_MID = {"high": 85.0, "ok": 57.5, "low": 30.0}
_FATIGUE_MID = {"fresh": 20.0, "ok": 55.0, "tired": 77.5, "exhausted": 92.0}


_DEFAULTS: dict = {}
SPACE: dict = {
    "WAGE_CAP": [0.70, 0.76, 0.82, 0.84], "WAGE_CAP_RACE": [0.80, 0.84, 0.90, 1.0],
    "RESERVE_REV_FRAC": [0.0, 0.05, 0.10], "BUY_MARGIN": [0.8, 1.0, 1.18, 1.4],
    "BUY_MARGIN_RACE": [0.3, 0.45, 0.6, 0.75, 0.92], "RAID_MARGIN": [0.3, 0.45, 0.6, 0.75],
    "DOMINANCE_GAP": [45, 80, 120, 160, 220, 300], "KEEP_DEPTH": [18, 19, 21],
    "PROSPECT_GAP": [60, 100, 150], "PROSPECT_MAX_SENIORS": [24, 26, 28],
    "PROMOTE_PA_FLOOR": [1150, 1250, 1350], "MORALE_FARM_BELOW": [57.5, 85.0, 85.0],
    "FARM_BUMP_MAX": [1.0, 1.1, 1.25], "FARM_WAGE_CAP": [0.70, 0.79, 0.84],
    "HONORS_PREMIUM": [0.35, 0.7, 1.2, 2.0], "UPGRADE_GAP": [0, 10, 20, 40],
    "BUY_MAX_AGE": [29, 31, 33], "RENEW_DUE_MONTHS": [13, 17, 21, 26],
    "STADIUM_MIN_YEARS": [5, 8, 11], "STADIUM_CASH_MULT": [1.0, 2.0, 3.0],
    "CAPFILL_MARGIN": [1.0, 1.03, 1.08],
    "FARM_BOUGHT_YEARS_LEFT": [99, 8, 5, 4], "FARM_RACE_BUMP": [0.0, 0.3, 1.0, 5.0],
    "FARM_GAP": [45, 120, 200, 300],
    "BID_K": [0.95, 1.0, 1.05, 1.1, 1.15, 1.2, 1.3],
    "COUNTER_MAX": [0.0, 1.1, 1.15, 1.25], "SELL_COUNTER": [0.0, 0.05, 0.1, 0.2],
    "WAGE_PROBE": [False, True],
}


def configure(overrides: dict | None = None) -> None:
    """Reset every tunable to its default, then apply overrides."""
    g = globals()
    if not _DEFAULTS:
        _DEFAULTS.update({k: v for k, v in g.items()
                          if k.isupper() and isinstance(v, (int, float, bool))})
    g.update(_DEFAULTS)
    for k, v in (overrides or {}).items():
        if k not in _DEFAULTS:
            raise KeyError(f"unknown oracle_v4 tunable {k!r}")
        g[k] = v


def policy(game, packet: dict) -> None:
    if handle_draft(game, packet, "balanced"):  # drafts on the public bands
        return
    world = game.world
    me = world.player_club_id
    # survival controller: below EMERGENCY_CONF every margin discipline yields
    # to on-pitch strength NOW (unrestricted morale farm, near-free XI
    # upgrades, no fringe spending): the reference policy must never be fired.
    _answer_counters(game, world, me)      # close bids a seller countered
    _handle_offers(game, world, me)        # sell at or above our floor
    _renewals(game, world, me)             # renewals and the morale farm
    _youth(game, world, me)                # promote academy players
    _release_junk(game, world, me)         # slots are trading capital
    _sign_free_agents(game, world, me)
    if world.is_window_open():
        _buy(game, world, me)
    _manage_listings(game, world, me)      # put surplus in the shop window
    _invest(game, world, me)               # recycle discounted excess cash
    _lineup_and_tactics(game, world, me)
    if CAPFILL:
        _capfill(game, world, me)          # counted-cash cap, runs LAST


# -- what the club can see -------------------------------------------------------

def _ca(world, p) -> int:
    """Centre of the scout band the observation layer shows us for p."""
    return scouting.perceived_ca(world, world.player_club_id, p)


def _pa(world, p) -> int:
    """Potential as far as it is shown, on the fixed-point ability scale.

    An academy player has a star rating; this is its midpoint. A senior's
    potential is not shown. For a player we promoted from our own academy the
    policy remembers the rating he had there; for anyone else it takes his
    current band centre (no known headroom), so the prospect tests below only
    ever fire for our own graduates.
    """
    if p.is_youth:
        stars = scouting.perceived_potential_stars(world, world.player_club_id, p)
        return int((stars * 32.0 + 40.0) * 10.0)
    return max(_ca(world, p), _notes(world)["potential"].get(p.pid, 0))


def _headroom(world, p) -> int:
    return _pa(world, p) - _ca(world, p)


def _form(p) -> float:
    return round(p.form, 1)


def _morale(p) -> float:
    return _MORALE_MID[_morale_band(p.morale)]


def _fatigue(p) -> float:
    return _FATIGUE_MID[_fatigue_band(p.fatigue)]


def _strength(world, cid: str) -> float:
    """A club's best-16 strength on our scout bands."""
    cas = sorted((_ca(world, p) for p in world.seniors_of(cid)), reverse=True)[:16]
    return sum(cas) / len(cas) if cas else 0.0


def _notes(world) -> dict:
    """The policy's notebook: what it has seen and must remember.

    "demand": (player, year) -> wage demand learnt from a counter-offer.
    "potential": player -> the academy rating he had when we promoted him.
    """
    n = getattr(world, "_o4_notes", None)
    if n is None:
        n = world._o4_notes = {"demand": {}, "potential": {}}
    return n


# -- valuation -------------------------------------------------------------------

def _months_left(world, p) -> int:
    if p.club_id is None:
        return 0
    sd = world.params.world.season_settlement_day
    return p.contract_months_left(world.date.year, world.date.day, sd)


def _tv(world, p, months: int | None = None) -> int:
    """Market value in cents on our band, at (optionally overridden) months left."""
    m = _months_left(world, p) if months is None else months
    return value_from_ability(world.params, _ca(world, p), p.age(world.date.year),
                              world.date.year, m, _form(p))


def _v_of_ca(world, ca: int, age: int = 26) -> int:
    return value_from_ability(world.params, max(ca, 10), age,
                              world.date.year, 30, 6.5)


def _nth_ca(world, players, n: int) -> int:
    cas = sorted((_ca(world, p) for p in players), reverse=True)
    return cas[n] if len(cas) > n else 0


def _proj_ca(world, p, yrs: float) -> int:
    """CA projection on our band: training growth to PA, post-peak decline."""
    dev = world.params.development
    ag = world.params.aging
    peak, annual_pct, cliff, cliff_pct = ag.groups[p.pos]
    ca = float(_ca(world, p))
    age0 = p.age(world.date.year)
    steps = max(1, int(round(yrs * 2)))
    for i in range(steps):
        a = age0 + i * 0.5
        gap = _pa(world, p) - ca
        if gap > 0:
            mult = 0.5
            for cap in sorted(int(k) for k in dev.age_mult):
                if a <= cap:
                    mult = dev.age_mult[cap]
                    break
            # ~31 training Mondays/season, ~0.75 playing-time factor, our tq
            ca += min(gap, 0.5 * 31 * dev.k_dev_weekly * mult * (gap / 1000.0)
                      * 0.75 * 1.1 * _PROFESSIONALISM)
        a_eff = a - _AGING_OFFSET
        if a_eff > peak:
            rate = annual_pct + (cliff_pct if a_eff >= cliff else 0.0)
            ca *= 1.0 - 0.5 * (rate * 0.34 + ag.tech_decline_pct * 0.36) / 100.0
    return int(ca)


def _keep_score(world, p) -> int:
    """Rank players for depth by where they will be in ~1.5 years."""
    return _proj_ca(world, p, 1.5)


def _hold_worth(world, p, bar11: int) -> int:
    """Score-channel worth (cents) of having this player on our books."""
    year = world.date.year
    age = p.age(year)
    yrs_left = max(0.5, world.years - year + (300 - world.date.day) / 360.0)
    horizon = min(2.5, yrs_left)
    v_now = _tv(world, p, 30)
    ca2 = _proj_ca(world, p, horizon)
    v_fut = value_from_ability(world.params, ca2, age + int(round(horizon)),
                               year + int(round(horizon)), 30, _form(p))
    worth = 0.85 * (0.55 * v_now + 0.45 * v_fut)
    if _ca(world, p) > bar11:  # immediate XI upgrade: honors premium
        worth += HONORS_PREMIUM * max(v_now - _v_of_ca(world, bar11), 0)
    return int(worth)


def _fee_drag(world, contract_years: int) -> float:
    """Mean unamortized-fee fraction across the last-3-season snapshots."""
    year = world.date.year
    end = year + contract_years
    tot = 0.0
    for y in range(world.years - 2, world.years + 1):
        if y >= year:
            tot += min(max(0, end - y), contract_years) / contract_years
    return tot / 3.0


# -- prices and wages without the hidden thresholds --------------------------------

def _bid_price(world, me: str, p) -> int:
    """Our bid for p in cents: an estimate of his club's accept threshold.

    The seller's asking price is built on ITS belief of his value, times a
    list-price noise and a mark-up for repeat buyers; none of these is shown.
    The estimate puts the value on OUR band through the engine's ask
    multipliers that depend on public facts (listed, window, days to the
    window's close, a key-player premium judged on our bands), takes the
    accept ratio of a hard negotiator, and scales by BID_K. A bid under the
    real threshold comes back countered (see _answer_counters) or rejected.
    """
    ma = world.params.market_ai
    w = world.params.windows
    ask = _tv(world, p) * ma.ask_over_value
    kind = world.window_kind()
    if p.listed:
        ask *= w.listed_discount
    if kind == "winter":
        ask *= w.winter_ask_mult
    close = w.summer_close if kind == "summer" else w.winter_close
    if kind and p.listed and close - world.date.day <= w.window_end_last_days:
        ask *= w.window_end_desperate_mult
    top3 = sorted(world.seniors_of(p.club_id),
                  key=lambda q: (-_ca(world, q), q.pid))[:3]
    if not p.listed and any(q.pid == p.pid for q in top3):
        ask *= 1.3
    ratio = ma.accept_ratio * 1.05 * BID_K
    return int(math.ceil(quantize_ask(int(ask)) * ratio)) + 20_000


def _answer_counters(game, world, me: str) -> None:
    """Accept a seller's counter to one of our bids if it is close to the bid."""
    if COUNTER_MAX <= 0:
        return
    for oid in sorted(world.market.offers):
        o = world.market.offers[oid]
        if o.buyer_cid != me or o.status != "countered":
            continue
        if _offers_left(game) <= 0:
            return
        cash, _, reserve = _finances(world, me)
        if (o.counter_amount <= int(o.amount * COUNTER_MAX)
                and o.counter_amount <= cash - reserve
                and len(world.seniors_of(me)) < world.params.world.max_squad_size - 1):
            call(game, "respond_to_offer",
                 {"action": "accept_counter", "offer_id": oid})


def _wage_ask(world, p, months: int) -> int:
    """The engine's wage ask on our band (the band it is itself computed on)."""
    year = world.date.year
    return max(1, wage_ask(world.params, _ca(world, p), p.age(year), year,
                           _form(p), months))


def _reservation(world, me: str, p, months: int) -> int:
    """A wage p accepts, in cents.

    His reservation is the ask times a draw between 0.90 and 1.05, fixed per
    player and year and not shown. Until a counter-offer has revealed it (see
    _offer_contract) this is the top of the range.
    """
    demand = _notes(world)["demand"].get((p.pid, world.date.year), _DEMAND_TOP)
    return int(_wage_ask(world, p, months) * demand * _FORM_SLACK)


def _offer_contract(game, world, me: str, p, months: int, years: int) -> None:
    """Offer p a contract at _reservation.

    With WAGE_PROBE, while his demand this year is unknown the first offer is
    just under the bottom of the range. The tool answers such an offer with
    the player's counter (1.05 times his reservation, shown to 0.1M), which
    fixes his demand for the rest of the year; the next offer meets it. The
    low offer costs a renewal 2 morale. Without WAGE_PROBE the first offer is
    the top of the range, and a counter can only follow from form rounding.
    """
    notes = _notes(world)["demand"]
    key = (p.pid, world.date.year)
    ask = _wage_ask(world, p, months)
    for _ in range(3):
        if WAGE_PROBE and key not in notes:
            wage = int(ask * _PROBE_FRAC)
        else:
            wage = _reservation(world, me, p, months)
        d = call(game, "offer_contract",
                 {"player_id": p.pid, "years": years,
                  "wage_m_per_year": (wage + 20_000) / CENTS_PER_M}).get("data") or {}
        counter = d.get("counter_wage_m")
        if d.get("accepted") or counter is None:
            return
        # the counter is rounded to 0.1M: take the top of the rounding interval
        notes[key] = min(_DEMAND_TOP, (counter + 0.05) * CENTS_PER_M / 1.05 / ask)


def _signing_fee(world, me: str, p) -> int:
    """A free agent's signing fee, as the transfer-market view discloses it."""
    return int(world.params.market_ai.free_agent_fee_ratio
               * scouting.perceived_value(world, me, p))


def _emergency(world, me: str) -> bool:
    """Survival mode: the board is drifting toward the fire/vote thresholds."""
    return int(round(world.clubs[me].board_confidence)) < EMERGENCY_CONF


def _arms_race(world, me: str) -> bool:
    """True until our best 16 clearly lead every rival's, on our scout bands."""
    mine = _strength(world, me)
    rival = max(_strength(world, cid) for cid in world.sorted_club_ids()
                if cid != me)
    return mine < rival + DOMINANCE_GAP


def _finances(world, me: str) -> tuple[int, int, int]:
    club = world.clubs[me]
    revenue = max(club.revenue_last_season, club.rev_ytd, 1)
    reserve = max(M(MIN_RESERVE_M), int(RESERVE_REV_FRAC * revenue))
    return club.cash, revenue, reserve


def _offers_left(game) -> int:
    return game.world.params.stops.offer_budget - game.offers_this_stop


def _exposure(world, me: str) -> int:
    """Cash our live bids already commit (the inbox lists them)."""
    return sum(o.amount for o in world.market.offers.values()
               if o.buyer_cid == me and o.status in ("pending", "countered"))


# -- sales -------------------------------------------------------------------------

def _sell_floor(world, p, rank: int, ca_rank: int,
                n_seniors: int) -> int | None:
    """Minimum acceptable fee for p (cents), or None = not for sale.

    ca_rank is the player's rank by current band centre: anyone inside the
    best 16 feeds both the match engine and the board's anti-sandbag strength floor
    (X5), so selling him turns losses into 'upsets' all season — only a
    blow-away bid for an aging star is worth that.
    """
    year = world.date.year
    if p.bought_fee_cents > 0 and (world.date.abs_day - p.bought_abs_day
                                   < world.params.market_ai.flip_owned_days):
        return None  # never flip: sell-side counterpressure taxes the flywheel
    min_depth = FINAL_KEEP_DEPTH if year >= world.years else KEEP_DEPTH
    if n_seniors <= min_depth:
        return None
    age = p.age(year)
    v = _tv(world, p)
    if age <= 22 and _headroom(world, p) >= 150 and _pa(world, p) >= 1200:
        return int(1.8 * v)               # growth asset: the flywheel core
    if ca_rank < 16:                      # board floor + match strength
        if age >= 31 and rank >= 8 and year < world.years:
            return int(1.6 * v)           # blow-away bid for a fading star
        return None
    if rank >= min_depth:                 # surplus beyond the depth floor
        base = 0.9 if age < 30 else (0.75 if age < 33 else 0.6)
    else:                                 # keep-worthy depth: overpays only
        base = 1.15 if age < 31 else 0.95
    if year >= world.years:               # never hollow the final snapshots
        base = max(base, 1.3)
    return int(base * v)


def _handle_offers(game, world, me: str) -> None:
    """Sell to bids at or above our floor.

    What a bidder would pay beyond his bid is not shown. With SELL_COUNTER the
    policy asks for a fixed mark-up over the bid and loses the sale if that is
    more than he would pay.
    """
    seniors = world.seniors_of(me)
    ranked = sorted(seniors, key=lambda p: (-_keep_score(world, p), p.pid))
    rank = {p.pid: i for i, p in enumerate(ranked)}
    by_ca = sorted(seniors, key=lambda p: (-_ca(world, p), p.pid))
    ca_rank = {p.pid: i for i, p in enumerate(by_ca)}
    # best sale first: the offer budget must go to the highest-value closings
    live = []
    for oid in sorted(world.market.offers):
        o = world.market.offers[oid]
        if o.status != "pending" or o.seller_cid != me:
            continue
        p = world.players.get(o.player_id)
        if p is None or p.club_id != me:
            continue
        live.append((-o.amount, oid, o, p))
    live.sort()
    for _, oid, o, p in live:
        if _offers_left(game) <= 0:
            return
        if world.players.get(p.pid) is None or p.club_id != me:
            continue  # already sold to a better bidder this stop
        floor = _sell_floor(world, p, rank.get(p.pid, 99),
                            ca_rank.get(p.pid, 99),
                            len(world.seniors_of(me)))
        if floor is None or o.amount < floor:
            continue  # let it expire; rejecting would waste offer budget
        if SELL_COUNTER > 0:
            call(game, "respond_to_offer",
                 {"action": "counter", "offer_id": oid,
                  "counter_amount_m": o.amount * (1.0 + SELL_COUNTER) / CENTS_PER_M})
        else:
            call(game, "respond_to_offer",
                 {"action": "accept", "offer_id": oid})


def _manage_listings(game, world, me: str) -> None:
    """The shop window: exactly the players _sell_floor is willing to move."""
    seniors = world.seniors_of(me)
    ranked = sorted(seniors, key=lambda p: (-_keep_score(world, p), p.pid))
    rank = {p.pid: i for i, p in enumerate(ranked)}
    by_ca = sorted(seniors, key=lambda p: (-_ca(world, p), p.pid))
    ca_rank = {p.pid: i for i, p in enumerate(by_ca)}
    for p in seniors:
        want = _sell_floor(world, p, rank[p.pid], ca_rank[p.pid],
                           len(seniors)) is not None
        if p.listed != want:
            call(game, "list_player", {"listed": want, "player_id": p.pid})


# -- contracts ---------------------------------------------------------------------

def _renewals(game, world, me: str) -> None:
    year = world.date.year
    seniors = world.seniors_of(me)
    ranked = sorted(seniors, key=lambda p: (-_keep_score(world, p), p.pid))
    rank = {p.pid: i for i, p in enumerate(ranked)}
    by_ca = sorted(seniors, key=lambda p: (-_ca(world, p), p.pid))
    ca_rank = {p.pid: i for i, p in enumerate(by_ca)}
    _, revenue, _ = _finances(world, me)
    emergency = _emergency(world, me)
    race = _strength(world, me) < FARM_GAP + max(
        _strength(world, c) for c in world.sorted_club_ids() if c != me)
    for p in sorted(seniors, key=lambda q: q.pid):
        months = _months_left(world, p)
        age = p.age(year)
        if age >= 33:
            continue  # decline/retirement zone: sell, never extend
        if world.date.abs_day < p.renewal_cooldown_until:
            continue  # talks stalled earlier: he will not answer yet
        res = _reservation(world, me, p, months)
        wage_cut = res < int(p.wage_cents * 0.9)
        due = months <= RENEW_DUE_MONTHS
        # morale farm: offer_contract is outside the per-stop offer budget,
        # and an accepted renewal is +5 morale (engine: renewal_response).
        # An offer at _reservation is accepted. Morale is shown as a band,
        # not a number, so the farm cannot see a player reach 100 and goes
        # on while the wage test below holds. A ~95-morale XI plays ~+8%
        # stronger (morale_mult 0.9 + m/500) — team-wide, that beats any transfer at
        # the price of bumping the best-16's wages to today's reservation a
        # little early (the due renewal would pay it anyway; the wage-cap
        # check below still gates every offer). Farming a BOUGHT player also
        # re-books his unamortized fee at the next snapshots (~1 VA pt), a
        # fair trade against title odds (~+100 H per flipped race), so the
        # farm covers the best 16 by band centre, who feed the match engine.
        farm = (ca_rank.get(p.pid, 99) < 16 and _morale(p) <= MORALE_FARM_BELOW
                and ((res <= int(p.wage_cents * (FARM_BUMP_MAX
                                                 + (FARM_RACE_BUMP if race else 0.0)))
                      and (p.bought_fee_cents == 0
                           or world.years - year >= FARM_BOUGHT_YEARS_LEFT))
                     # survival mode: +5 morale on the whole XI, whatever the
                     # wage bump or fee re-booking costs — VA points are
                     # worthless to a fired manager
                     or emergency))
        if not (due or wage_cut or farm):
            continue
        if p.bought_fee_cents > 0 and p.contract_end_year > world.years \
                and not farm:
            continue  # renewal would resurrect the fee liability for nothing
        keeper = rank.get(p.pid, 99) < KEEP_DEPTH or (
            age <= PROSPECT_AGE and _headroom(world, p) >= PROSPECT_GAP)
        v = _tv(world, p, 30)
        if not keeper and not farm:
            # fringe: extend only for a wage cut, or to keep a sellable asset
            # on the books through its expiry (both are pure wins)
            if due and v < M(1.5):
                continue
            if not due and not wage_cut:
                continue
            if v < M(1.0):
                continue
        bill = world.annual_wage_bill(me)
        cap = (RENEW_WAGE_CAP if (due or wage_cut or emergency)
               else FARM_WAGE_CAP)
        if bill - p.wage_cents + res > cap * revenue:
            continue
        years = 5 if age <= 27 else (3 if age <= 30 else 2)
        _offer_contract(game, world, me, p, months, years)


def _sign_free_agents(game, world, me: str) -> None:
    params = world.params
    year = world.date.year
    seniors = world.seniors_of(me)
    bar11 = _nth_ca(world, seniors, 10)
    bar16 = _nth_ca(world, seniors, 15)
    contested = _arms_race(world, me) or _emergency(world, me)
    cands = []
    for p in world.free_agents():
        age = p.age(year)
        if age >= 31:
            continue
        fee = _signing_fee(world, me, p)
        res = _reservation(world, me, p, 0)
        worth = _hold_worth(world, p, bar11)
        cost = fee + int(1.3 * res)  # signings carry NO fee liability
        upgrade = _ca(world, p) > bar16
        prospect = (age <= PROSPECT_AGE and _headroom(world, p) >= PROSPECT_GAP
                    and _pa(world, p) >= bar16)
        # pure trading stock: a free agent worth well over his fee and wage.
        # While the title race (or the board) is undecided, fringe stock must
        # not gorge on the wage/cash headroom that buys real XI strength.
        inventory = (worth >= int(2.2 * cost) and worth >= M(2.0)
                     and not contested)
        if not (upgrade or prospect or inventory):
            continue
        if worth < int(cost * 1.1) + M(1.0):
            continue
        max_seniors = (params.world.max_squad_size - 1
                       if upgrade or prospect else INVENTORY_MAX_SENIORS)
        cands.append((-(worth - cost), p.pid, fee, res, max_seniors,
                      upgrade, p))
    cands.sort()
    for _, _, fee, res, max_seniors, upgrade, p in cands:
        if len(world.seniors_of(me)) >= max_seniors:
            continue
        cash, revenue, reserve = _finances(world, me)
        if fee > cash - reserve:
            continue
        wage_cap = WAGE_CAP if upgrade else FRINGE_WAGE_CAP
        if world.annual_wage_bill(me) + res > wage_cap * revenue:
            continue
        yrs = 4 if p.age(year) <= 26 else 2
        _offer_contract(game, world, me, p, 0, yrs)


# -- purchases ---------------------------------------------------------------------

def _buy_margin(world, me: str, race: bool, emergency: bool, upgrade: bool,
                star: bool, prospect: bool, raid: bool,
                seniors_n: int) -> float | None:
    """Required worth/eff_cost margin for a candidate, None = ineligible."""
    if emergency:
        # survival mode: XI strength at almost any price, nothing else
        return EMERGENCY_MARGIN if (upgrade or raid) else None
    if raid:
        return RAID_MARGIN
    if upgrade:
        return BUY_MARGIN_RACE if race else BUY_MARGIN
    if prospect:
        # fills spare slots only, steeper bar while racing for the title
        if seniors_n >= PROSPECT_MAX_SENIORS:
            return None
        return 1.5 if race else BUY_MARGIN
    # depth bargain / trading stock: only screaming mispricings
    if seniors_n >= INVENTORY_MAX_SENIORS:
        return None
    return 1.65


def _is_raid(world, me: str, p, bar11: int) -> bool:
    """A title rival's best-XI player: buying him swings the race twice over."""
    if _ca(world, p) <= bar11 + 20:
        return False
    rival = _strength(world, p.club_id)
    if rival < _strength(world, me) - 25:
        return False
    top11 = _nth_ca(world, world.seniors_of(p.club_id), 10)
    return _ca(world, p) >= top11


def _buy(game, world, me: str) -> None:
    params = world.params
    year = world.date.year
    squad_sizes: dict[str, int] = {}
    cands = []
    race = _arms_race(world, me)
    emergency = _emergency(world, me)
    bar11 = _nth_ca(world, world.seniors_of(me), 10)
    bar16 = _nth_ca(world, world.seniors_of(me), 15)
    seniors_n = len(world.seniors_of(me))
    for pid in sorted(world.players):
        p = world.players[pid]
        if p.club_id in (None, me) or p.is_youth:
            continue
        age = p.age(year)
        if age > BUY_MAX_AGE:
            continue
        n = squad_sizes.get(p.club_id)
        if n is None:
            n = len(world.seniors_of(p.club_id))
            squad_sizes[p.club_id] = n
        if n <= params.world.min_squad_size:
            continue  # seller would auto-reject
        upgrade = _ca(world, p) > bar11 + UPGRADE_GAP
        star = _ca(world, p) > bar11 + 60
        prospect = (age <= PROSPECT_AGE and _headroom(world, p) >= PROSPECT_GAP
                    and _pa(world, p) >= bar16)
        bargain = _ca(world, p) > bar16 + 20 and age <= 29
        if not (upgrade or prospect or bargain):
            continue
        raid = race and age <= 30 and _is_raid(world, me, p, bar11)
        margin = _buy_margin(world, me, race, emergency, upgrade, star,
                             prospect, raid, seniors_n)
        if margin is None:
            continue
        price = _bid_price(world, me, p)
        cy = 4 if age <= 25 else 3
        eff_cost = int(price * (1.0 + _fee_drag(world, cy)))
        worth = _hold_worth(world, p, bar11)
        if worth < int(eff_cost * margin):
            continue
        # while racing, the budget goes to title-swinging strength FIRST
        # (raids, then XI upgrades), value ratio second; once dominant the
        # ordering is pure arbitrage yield
        pri = (0 if raid else 1 if upgrade else 2) if race else 0
        cands.append((pri, -(worth / max(eff_cost, 1)), pid, p))
    cands.sort()
    for _, _, _, p in cands:
        if _offers_left(game) <= 0:
            return
        if len(world.seniors_of(me)) >= params.world.max_squad_size - 1:
            return
        cash, revenue, reserve = _finances(world, me)
        price = _bid_price(world, me, p)
        if price > cash - reserve or price + _exposure(world, me) > cash:
            continue  # the engine refuses bids beyond our uncommitted cash
        race = _arms_race(world, me)
        my_seniors = world.seniors_of(me)
        bar11 = _nth_ca(world, my_seniors, 10)
        bar16 = _nth_ca(world, my_seniors, 15)
        age = p.age(year)
        upgrade = _ca(world, p) > bar11 + UPGRADE_GAP
        star = _ca(world, p) > bar11 + 60
        prospect = (age <= PROSPECT_AGE and _headroom(world, p) >= PROSPECT_GAP
                    and _pa(world, p) >= bar16)
        raid = race and age <= 30 and _is_raid(world, me, p, bar11)
        margin = _buy_margin(world, me, race, emergency, upgrade, star,
                             prospect, raid, len(my_seniors))
        if margin is None:
            continue
        wage_cap = (WAGE_CAP_RACE if (race and (star or raid)) or emergency
                    else WAGE_CAP)
        new_wage = int(_wage_ask(world, p, 24) * _DEMAND_TOP)
        if world.annual_wage_bill(me) + new_wage > wage_cap * revenue:
            continue
        cy = 4 if p.age(year) <= 25 else 3
        worth = _hold_worth(world, p, bar11)
        if worth < int(price * (1.0 + _fee_drag(world, cy)) * margin):
            continue
        # the answer (accepted, countered or rejected) is there by the next
        # stop; _answer_counters deals with a counter
        call(game, "make_transfer_offer",
             {"amount_m": price / CENTS_PER_M, "player_id": p.pid})


# -- academy -----------------------------------------------------------------------

def _youth(game, world, me: str) -> None:
    params = world.params
    year = world.date.year
    day = world.date.day
    seniors = world.seniors_of(me)
    bar11 = _nth_ca(world, seniors, 10)
    bar16 = _nth_ca(world, seniors, 15)
    for p in sorted(world.youths_of(me), key=lambda q: (-_pa(world, q), q.pid)):
        if len(world.seniors_of(me)) >= params.world.max_squad_size - 1:
            return
        last_chance = p.contract_end_year <= year and day >= 240
        monster = _ca(world, p) >= bar11  # already an XI player: play him now
        keeper = _pa(world, p) >= max(PROMOTE_PA_FLOOR, bar16 - 50)
        if not (monster or (last_chance and keeper)):
            continue
        _notes(world)["potential"][p.pid] = _pa(world, p)
        call(game, "promote_youth", {"player_id": p.pid})


def _release_junk(game, world, me: str) -> None:
    """Squad slots are trading capital: shed sub-scale assets blocking them."""
    seniors = world.seniors_of(me)
    if len(seniors) < INVENTORY_MAX_SENIORS:
        return
    ranked = sorted(seniors, key=lambda p: (-_keep_score(world, p), p.pid))
    by_ca = sorted(seniors, key=lambda p: (-_ca(world, p), p.pid))
    ca_rank = {p.pid: i for i, p in enumerate(by_ca)}
    released = 0
    for p in reversed(ranked):  # worst first
        if released >= 2 or len(world.seniors_of(me)) <= KEEP_DEPTH + 2:
            return
        age = p.age(world.date.year)
        prospect = age <= 22 and _headroom(world, p) >= 150 and _pa(world, p) >= 1200
        if (prospect or ca_rank[p.pid] < 20 or age < 20
                or _tv(world, p) >= M(JUNK_VALUE_M)
                or p.wage_cents >= M(1.5)):
            continue
        call(game, "release_player", {"player_id": p.pid})
        released += 1


# -- facilities: recycle 0.3-discounted excess cash into book value -------------

def _invest(game, world, me: str) -> None:
    params = world.params
    club = world.clubs[me]
    in_prog = {pr["kind"] for pr in club.facility_projects}
    cash, revenue, _ = _finances(world, me)
    reserve = max(M(MIN_RESERVE_M), int(0.15 * revenue))
    if club.academy_level < 3 and "academy" not in in_prog:
        cost = M(params.academy.cost_upgrade_M[club.academy_level + 1])
        if cash - cost >= reserve:
            call(game, "invest", {"kind": "academy"})
            cash -= cost
    if club.training_level < 3 and "training" not in in_prog:
        cost = M(params.training_facility.cost_upgrade_M[club.training_level + 1])
        if cash - cost >= reserve:
            call(game, "invest", {"kind": "training"})
            cash -= cost
    if world.years - world.date.year >= STADIUM_MIN_YEARS and "stadium" not in in_prog:
        st = params.stadium
        new_cap = club.stadium_capacity + st.expand_step
        cost = int(M(st.cost_base_M) * (new_cap / st.cap_ref) ** st.cost_pow)
        if cash - cost >= STADIUM_CASH_MULT * world.annual_wage_bill(me) + M(20):
            call(game, "invest", {"kind": "stadium"})


# -- line-up -----------------------------------------------------------------------

def _effective(world, p, slot: str) -> float:
    fat = world.params.fatigue
    m = world.params.match
    mo = world.params.morale
    f = _fatigue(p) + PROJ_FATIGUE
    fit = fat.thresh2_perf if f > fat.thresh2 else \
        (fat.thresh1_perf if f > fat.thresh1 else 1.0)
    t = max(0.0, min(1.0, (_form(p) - 5.8) / 1.4))
    form_m = m.form_mult_min + (m.form_mult_max - m.form_mult_min) * t
    morale_m = mo.effect_base + _morale(p) / mo.effect_span
    mult = pos_fit(world.params, p.pos, slot) * fit * form_m * morale_m
    return _ca(world, p) * mult


def _pick_xi(world, me: str, formation: str):
    """Greedy strongest XI on our bands for a formation: (score, [(slot, p)])."""
    pool = [p for p in world.seniors_of(me) if p.available()]
    xi = []
    used = set()
    for slot in FORMATION_SLOTS[formation]:
        best, best_e = None, -1.0
        for p in pool:
            if p.pid in used:
                continue
            e = _effective(world, p, slot)
            if e > best_e:
                best, best_e = p, e
        if best is None:
            break
        used.add(best.pid)
        xi.append((slot, best))
    if len(xi) < 11:
        return -1e18, xi
    atk_n = atk_d = def_n = def_d = 0.0
    for slot, p in xi:
        e = _effective(world, p, slot)
        atk_n += e * POS_ATK_WEIGHT[slot]
        atk_d += POS_ATK_WEIGHT[slot]
        def_n += e * POS_DEF_WEIGHT[slot]
        def_d += POS_DEF_WEIGHT[slot]
    score = math.log(max(atk_n / atk_d, 1e-6)) + math.log(max(def_n / def_d, 1e-6))
    return score, xi


def _lineup_and_tactics(game, world, me: str) -> None:
    """Best formation for the available players; the playing style stays.

    A player's style preference and the opponents' styles are not shown, so
    nothing visible separates one style from another.
    """
    club = world.clubs[me]
    best = None
    for formation in FORMATIONS:
        score, xi = _pick_xi(world, me, formation)
        if len(xi) < 11:
            continue
        key = (score, formation == club.formation)
        if best is None or key > best[0]:
            best = (key, formation, xi)
    if best is None:
        return
    _, formation, xi = best
    call(game, "set_tactics", {"formation": formation, "style": club.style})
    # natural-position players first so the engine seats everyone at full fit
    natural = [p.pid for slot, p in xi if p.pos == slot]
    off_pos = [p.pid for slot, p in xi if p.pos != slot]
    ids = natural + off_pos
    if len(ids) == 11:
        call(game, "set_lineup", {"player_ids": ids})


# -- fill the counted-cash cap at the scored snapshots ---------------------------
#
# score.cash_excess_wage_mult: cash above 3x the annual wage bill is counted at
# 0.3 in net worth. The bill is read at the day-300 snapshot only, and
# offer_contract accepts ANY wage at or above the reservation, outside the
# offer budget, with no cooldown. So in the last three seasons the oracle
# raises one home-grown player's wage at the last stop before settlement until
# 3x bill covers the projected cash, and _renewals cuts it back to _reservation
# at the post-settlement stop (its wage-cut rule). Cost: the inflated wage for
# the days in between, plus the board's wage-ratio penalty on days 270/300.

def _projected_cash(world, me: str) -> int:
    """Cash at the day-300 snapshot if the wage bill stays as it is now.

    The engine's income and cost formulas on our own books. They use a
    smoothed reputation that is not shown; this uses the reputation in the
    club overview.
    """
    from engine.domain.finance import facility_book_value
    from engine.sim.board import player_club_position
    e = world.params.economy
    st = world.params.stadium
    w = world.params.world
    club = world.clubs[me]
    day = world.date.day
    sd = w.season_settlement_day
    left = sd - day
    infl = world.inflation_idx("revenue")
    rep = round(club.reputation)
    pos = player_club_position(world)
    tv = M(e.tv_base_M[club.division]) \
        + int(M(e.tv_gradient_top_M[club.division]) * (16 - pos) / 15)
    commercial = (M(e.commercial_coef_M) * rep * rep / 100.0
                  * (1.0 if club.division == 1 else e.commercial_div2_scale))
    monthly = int((tv + commercial) * infl) // 12
    months = sum(1 for d in range(day + 1, sd + 1) if d % 30 == 0)
    games = club.tw + club.td + club.tl
    attendance = max(0.35, min(0.99, (
        st.base_attendance + 0.20 * (club.tw / games if games else 0.4)
        + 0.15 * rep / 100.0 + (0.05 if club.division == 1 else 0.0))))
    gate = int(club.stadium_capacity * attendance
               * e.ticket_price * (0.5 + rep / 100.0) * 100 * infl)
    gates = 0
    for rnd in range(w.rounds):
        d = w.first_match_day + rnd * w.match_interval_days
        if day < d <= sd and any(h == me for h, _ in world.fixtures[club.division][rnd]):
            gates += gate
    prize = int(M(e.prize_champion_M[club.division]) * (17 - pos) / 16 * infl)
    book, _ = facility_book_value(world.params, club)
    upkeep = (int(book * e.facility_upkeep_pct)
              + M(world.params.academy.running_cost_M[club.academy_level])
              + M(e.misc_fixed_cost_M[club.division])
              + int(club.revenue_last_season * e.operating_cost_pct))
    cost = (world.annual_wage_bill(me) + upkeep) // 360 * left
    return club.cash + months * monthly + gates + prize - cost


def _capfill(game, world, me: str) -> None:
    sc = world.params.score
    year, day = world.date.year, world.date.day
    sd = world.params.world.season_settlement_day
    if year <= world.years - sc.last_n_seasons or not (CAPFILL_FROM_DAY <= day < sd):
        return
    frac = (sd - day) / 360.0
    bill = world.annual_wage_bill(me)
    mult = sc.cash_excess_wage_mult
    target = int((_projected_cash(world, me) + bill * frac) / (mult + frac)
                 * CAPFILL_MARGIN)
    extra = target - bill
    if extra <= 0:
        return
    cands = [p for p in world.seniors_of(me)
             if p.bought_fee_cents == 0 and p.age(year) <= 30
             and world.date.abs_day >= p.renewal_cooldown_until]
    if not cands:
        return
    v = max(cands, key=lambda p: (_ca(world, p), p.pid))
    age = v.age(year)
    call(game, "offer_contract",
         {"player_id": v.pid, "wage_m_per_year": (v.wage_cents + extra) / CENTS_PER_M,
          "years": 5 if age <= 27 else 3})
