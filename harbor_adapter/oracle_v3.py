"""oracle_v3: privileged score-ceiling baseline for the official Solo track.

Derived from baselines/oracle_v2.py (which stays frozen: its scores are the
paper's anchors). Same contract as v2 -- it reads true hidden state from
game.world, and every action still goes through the public tool interface --
but v3 is tuned for the 20-year official config and also uses what the rules
allow and v2 leaves on the table. See the section comments below.

Not registered in baselines.POLICIES; run it through harbor_adapter/tune_oracle.py.
"""

from __future__ import annotations

import math

from baselines.base import call, handle_draft
from engine.core.params import CENTS_PER_M, M
from engine.domain.contract import wage_ask
from engine.domain.player import POS_ATK_WEIGHT, POS_DEF_WEIGHT
from engine.domain.transfer import LADDER_STEP, quantize_ask, value_from_ability
from engine.sim import scouting
from engine.sim.lineup import FORMATION_SLOTS, pos_fit
from engine.sim.market_ai import _transfer_budget, seller_ask

# -- tuning (module globals; configure() overrides them per run) --------------
WAGE_CAP = 0.82          # bill/revenue ceiling after any signing (warning 0.85)
WAGE_CAP_RACE = 0.84     # ... relaxed while chasing squad dominance
RENEW_WAGE_CAP = 0.84    # a renewal may go slightly closer to the line
RESERVE_REV_FRAC = 0.05  # cash reserve as fraction of annual revenue
MIN_RESERVE_M = 5.0
BUY_MARGIN = 1.18        # true worth must beat effective cost by this factor
BUY_MARGIN_RACE = 0.92   # ... for XI upgrades while not yet dominant (honors
                         # are worth far more than the ln-compressed VA loss)
RAID_MARGIN = 0.75       # ... for a title rival's best-XI player (double swing)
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
MORALE_FARM_BELOW = 97.0  # re-renew (+5 morale each) until players sit here
FARM_WAGE_CAP = 0.79     # farm renewals stop well short of the warning line
FARM_BUMP_MAX = 1.00     # never farm a raise beyond this multiple of wage
EMERGENCY_CONF = 32.0    # board confidence below this = survival mode (the
                         # vote zone starts at 20, hard fire at 10; reacting
                         # at 32 leaves a full month of margin)
EMERGENCY_MARGIN = 0.45  # any XI upgrade at any price while in survival mode
FRINGE_WAGE_CAP = 0.70   # prospects/inventory never push the bill above this
FORMATIONS = ("4-3-3", "4-4-2", "3-5-2")
STYLES = ("possession", "gegenpress", "lowblock")

# -- v3 additions -------------------------------------------------------------
HONORS_PREMIUM = 0.35    # XI-upgrade premium in _hold_worth (v2: 0.35)
UPGRADE_GAP = 20         # fixed-point CA over the 11th man to count as upgrade
BUY_MAX_AGE = 31         # oldest transfer target
RENEW_DUE_MONTHS = 21    # renew when this many months are left
STADIUM_MIN_YEARS = 8    # expand only with this many seasons left
STADIUM_CASH_MULT = 3.0  # ... and cash above this many wage bills (+20M)
FARM_BOUGHT_YEARS_LEFT = 4   # morale-farm bought players while this many seasons
                         # remain (their fee liability only matters at the end)
FARM_RACE_BUMP = 1.0     # extra FARM_BUMP_MAX while within FARM_GAP of a rival
FARM_GAP = 150           # fixed-point best-16 lead below which the farm widens
UNFREEZE = False         # hand floor-sized sellers a cheap player (see _unfreeze);
                         # works, but measured no better on the official seeds
UNFREEZE_PER_STOP = 4    # decoys signed per stop
UNFREEZE_MAX_SENIORS = 36  # squad size the decoys may push us to
UNFREEZE_MAX_AGE = 29    # only unlock sellers holding a target this young
DRAFT_TRUTH = True       # draft on true CA/PA instead of the public band
DRAFT_W_DEPTH = 0.30     # weight of squad places 12-16 next to the XI
DRAFT_W_GROW = 0.10      # weight of (PA - CA) headroom on players aged <= 23
DRAFT_W_CASH = 1.0       # fixed-point CA the XI must gain per 1M left unspent
DRAFT_PICKS = 18         # squad size to draft
CAPFILL = True           # fill the score's counted-cash cap at the snapshots
CAPFILL_FROM_DAY = 240   # last fixed stop before the day-300 settlement
CAPFILL_MARGIN = 1.03    # overshoot: a short cap costs 0.7/unit, a long one ~0.17


_DEFAULTS: dict = {}
SPACE: dict = {
    "WAGE_CAP": [0.70, 0.76, 0.82, 0.84], "WAGE_CAP_RACE": [0.80, 0.84, 0.90, 1.0],
    "RESERVE_REV_FRAC": [0.0, 0.05, 0.10], "BUY_MARGIN": [0.8, 1.0, 1.18, 1.4],
    "BUY_MARGIN_RACE": [0.3, 0.45, 0.6, 0.75, 0.92], "RAID_MARGIN": [0.3, 0.45, 0.6, 0.75],
    "DOMINANCE_GAP": [45, 80, 120, 160, 220, 300], "KEEP_DEPTH": [18, 19, 21],
    "PROSPECT_GAP": [60, 100, 150], "PROSPECT_MAX_SENIORS": [24, 26, 28],
    "PROMOTE_PA_FLOOR": [1150, 1250, 1350], "MORALE_FARM_BELOW": [85.0, 92.0, 97.0],
    "FARM_BUMP_MAX": [1.0, 1.1, 1.25], "FARM_WAGE_CAP": [0.70, 0.79, 0.84],
    "HONORS_PREMIUM": [0.35, 0.7, 1.2, 2.0], "UPGRADE_GAP": [0, 10, 20, 40],
    "BUY_MAX_AGE": [29, 31, 33], "RENEW_DUE_MONTHS": [13, 17, 21, 26],
    "STADIUM_MIN_YEARS": [5, 8, 11], "STADIUM_CASH_MULT": [1.0, 2.0, 3.0],
    "DRAFT_W_DEPTH": [0.1, 0.3, 0.6], "DRAFT_W_GROW": [0.0, 0.1, 0.25],
    "DRAFT_W_CASH": [0.0, 0.5, 1.0, 2.0, 4.0], "DRAFT_PICKS": [15, 16, 18, 20],
    "CAPFILL_MARGIN": [1.0, 1.03, 1.08],
    "FARM_BOUGHT_YEARS_LEFT": [99, 8, 5, 4], "FARM_RACE_BUMP": [0.0, 0.3, 1.0, 5.0],
    "FARM_GAP": [45, 120, 200, 300],
    "UNFREEZE": [False, False, False, True],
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
            raise KeyError(f"unknown oracle_v3 tunable {k!r}")
        g[k] = v


def policy(game, packet: dict) -> None:
    if DRAFT_TRUTH and "DRAFT" in packet.get("stop_types", ()):
        _draft(game, game.world)
        return
    if handle_draft(game, packet, "balanced"):
        return
    world = game.world
    me = world.player_club_id
    # survival controller: board confidence is readable truth. Below
    # EMERGENCY_CONF every margin discipline yields to on-pitch strength NOW
    # (unrestricted morale farm, near-free XI upgrades, no fringe spending):
    # an information oracle must never be fired.
    _handle_offers(game, world, me)        # 4: peak-timed sales at buyer ceiling
    _renewals(game, world, me)             # 2: exact-threshold renewals
    _youth(game, world, me)                # 3: academy sniping
    _release_junk(game, world, me)         # slots are trading capital
    _sign_free_agents(game, world, me)     # 2: exact-threshold FA sniping
    if UNFREEZE:
        _unfreeze(game, world, me)         # v3: decoys for floor-sized sellers
    if world.is_window_open():
        _buy(game, world, me)              # 1: exact-price market arbitrage
    _manage_listings(game, world, me)      # 4: put surplus in the shop window
    _invest(game, world, me)               # recycle discounted excess cash
    _lineup_and_tactics(game, world, me)   # 5: zero-waste scheduling
    if CAPFILL:
        _capfill(game, world, me)          # v3: counted-cash cap, runs LAST


# -- truth helpers (the privilege lives here) ---------------------------------

def _months_left(world, p) -> int:
    if p.club_id is None:
        return 0
    sd = world.params.world.season_settlement_day
    return p.contract_months_left(world.date.year, world.date.day, sd)


def _tv(world, p, months: int | None = None) -> int:
    """True market value in cents at (optionally overridden) months left."""
    m = _months_left(world, p) if months is None else months
    return value_from_ability(world.params, p.ca(), p.age(world.date.year),
                              world.date.year, m, p.form)


def _v_of_ca(world, ca: int, age: int = 26) -> int:
    return value_from_ability(world.params, max(ca, 10), age,
                              world.date.year, 30, 6.5)


def _nth_ca(players, n: int) -> int:
    cas = sorted((p.ca() for p in players), reverse=True)
    return cas[n] if len(cas) > n else 0


def _proj_ca(world, p, yrs: float) -> int:
    """Deterministic CA projection: training growth to PA, post-peak decline."""
    dev = world.params.development
    ag = world.params.aging
    peak, annual_pct, cliff, cliff_pct = ag.groups[p.pos]
    ca = float(p.ca())
    age0 = p.age(world.date.year)
    steps = max(1, int(round(yrs * 2)))
    for i in range(steps):
        a = age0 + i * 0.5
        gap = p.pa - ca
        if gap > 0:
            mult = 0.5
            for cap in sorted(int(k) for k in dev.age_mult):
                if a <= cap:
                    mult = dev.age_mult[cap]
                    break
            # ~31 training Mondays/season, ~0.75 playing-time factor, our tq
            ca += min(gap, 0.5 * 31 * dev.k_dev_weekly * mult * (gap / 1000.0)
                      * 0.75 * 1.1 * p.professionalism)
        a_eff = a + p.decay_headstart - p.aging_offset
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
                               year + int(round(horizon)), 30, p.form)
    worth = 0.85 * (0.55 * v_now + 0.45 * v_fut)
    if p.ca() > bar11:  # immediate XI upgrade: honors premium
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


def _accept_price(world, me: str, p) -> int:
    """EXACT first-offer accept threshold of p's club, in cents (exploit 1)."""
    seller = world.clubs[p.club_id]
    ask = seller_ask(world, p.club_id, p.pid, me)
    ratio = world.params.market_ai.accept_ratio
    if seller.cash < 0:
        ratio *= 0.8
    if seller.negotiation_style == "hard":
        ratio *= 1.05
    elif seller.negotiation_style == "soft":
        ratio *= 0.95
    return int(math.ceil(max(ask, 1) * ratio)) + 20_000  # float-safety margin


def _reservation(world, cid: str, p, months: int) -> int:
    """EXACT deterministic reservation wage of a renewal / FA offer (exploit 2)."""
    ca_est = scouting.perceived_ca(world, cid, p)
    ask = wage_ask(world.params, ca_est, p.age(world.date.year),
                   world.date.year, p.form, months)
    s = world.rng.stream("renewal", f"{cid}:{p.pid}", world.date.year)
    return int(ask * s.uniform(0.9, 1.05))


def _buyer_ceiling(world, buyer_cid: str, p) -> int:
    """EXACT maximum a buyer will pay for p right now (exploit 4)."""
    buyer = world.clubs[buyer_cid]
    return min(_transfer_budget(world, buyer),
               int(scouting.perceived_value(world, buyer_cid, p) * 1.15))


def _best_rung(cap: int) -> int:
    """Largest quantize_ask ladder value <= cap (0 if none)."""
    if cap < 1_000_000:
        return 0
    k = int(math.floor(math.log(cap / 1_000_000) / math.log(LADDER_STEP)))
    while k >= 0:
        r = int(1_000_000 * LADDER_STEP ** k)
        if r <= cap and quantize_ask(r) == r:
            return r
        k -= 1
    return 0


def _emergency(world, me: str) -> bool:
    """Survival mode: the board is drifting toward the fire/vote thresholds."""
    return world.clubs[me].board_confidence < EMERGENCY_CONF


def _arms_race(world, me: str) -> bool:
    """True until our true best-16 clearly dominates every rival's."""
    mine = world.squad_strength(me)
    rival = max(world.squad_strength(cid) for cid in world.sorted_club_ids()
                if cid != me)
    return mine < rival + DOMINANCE_GAP


def _finances(world, me: str) -> tuple[int, int, int]:
    club = world.clubs[me]
    revenue = max(club.revenue_last_season, club.rev_ytd, 1)
    reserve = max(M(MIN_RESERVE_M), int(RESERVE_REV_FRAC * revenue))
    return club.cash, revenue, reserve


def _offers_left(game) -> int:
    return game.world.params.stops.offer_budget - game.offers_this_stop


# -- 4: peak-timing sales at the buyer's exact ceiling -------------------------

def _sell_floor(world, p, rank: int, ca_rank: int,
                n_seniors: int) -> int | None:
    """Minimum acceptable fee for p (cents), or None = not for sale.

    ca_rank is the player's rank by CURRENT true CA: anyone inside the best 16
    feeds both the match engine and the board's anti-sandbag strength floor
    (X5), so selling him turns losses into 'upsets' all season — only a
    blow-away bid for an aging star is worth that.
    """
    year = world.date.year
    if p.pid in _decoys(world):
        return 1     # a decoy goes at any price: the sale is the point
    if p.bought_fee_cents > 0 and (world.date.abs_day - p.bought_abs_day
                                   < world.params.market_ai.flip_owned_days):
        return None  # never flip: sell-side counterpressure taxes the flywheel
    min_depth = FINAL_KEEP_DEPTH if year >= world.years else KEEP_DEPTH
    if n_seniors <= min_depth:
        return None
    age = p.age(year)
    v = _tv(world, p)
    if age <= 22 and p.pa - p.ca() >= 150 and p.pa >= 1200:
        return int(1.8 * v)               # growth asset: the flywheel core
    if ca_rank < 16:                      # board floor + match strength
        if age >= 31 and rank >= 8 and year < world.years:
            return int(1.6 * v)           # blow-away bid for a fading star
        return None
    if rank >= min_depth:                 # true surplus beyond the depth floor
        base = 0.9 if age < 30 else (0.75 if age < 33 else 0.6)
    else:                                 # keep-worthy depth: overpays only
        base = 1.15 if age < 31 else 0.95
    if year >= world.years:               # never hollow the final snapshots
        base = max(base, 1.3)
    return int(base * v)


def _handle_offers(game, world, me: str) -> None:
    ma = world.params.market_ai
    seniors = world.seniors_of(me)
    ranked = sorted(seniors, key=lambda p: (-_keep_score(world, p), p.pid))
    rank = {p.pid: i for i, p in enumerate(ranked)}
    by_ca = sorted(seniors, key=lambda p: (-p.ca(), p.pid))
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
        ceiling = _buyer_ceiling(world, o.buyer_cid, p)
        proceeds = max(o.amount, _best_rung(ceiling))
        live.append((-proceeds, oid, o, p))
    live.sort()
    for _, oid, o, p in live:
        if _offers_left(game) <= 0:
            return
        if world.players.get(p.pid) is None or p.club_id != me:
            continue  # already sold to a better bidder this stop
        floor = _sell_floor(world, p, rank.get(p.pid, 99),
                            ca_rank.get(p.pid, 99),
                            len(world.seniors_of(me)))
        if floor is None:
            continue  # let it expire; rejecting would waste offer budget
        rung = _best_rung(_buyer_ceiling(world, o.buyer_cid, p))
        if max(o.amount, rung) < floor:
            continue
        if rung > o.amount and o.rounds < ma.max_rounds:
            call(game, "respond_to_offer",
                 {"action": "counter", "offer_id": oid,
                  "counter_amount_m": (rung + 5_000) / CENTS_PER_M})
        else:
            call(game, "respond_to_offer",
                 {"action": "accept", "offer_id": oid})


def _manage_listings(game, world, me: str) -> None:
    """The shop window: exactly the players _sell_floor is willing to move."""
    year = world.date.year
    seniors = world.seniors_of(me)
    ranked = sorted(seniors, key=lambda p: (-_keep_score(world, p), p.pid))
    rank = {p.pid: i for i, p in enumerate(ranked)}
    by_ca = sorted(seniors, key=lambda p: (-p.ca(), p.pid))
    ca_rank = {p.pid: i for i, p in enumerate(by_ca)}
    for p in seniors:
        want = _sell_floor(world, p, rank[p.pid], ca_rank[p.pid],
                           len(seniors)) is not None
        if p.listed != want:
            call(game, "list_player", {"listed": want, "player_id": p.pid})


# -- 2: exact-threshold contracts ----------------------------------------------

def _renewals(game, world, me: str) -> None:
    year = world.date.year
    seniors = world.seniors_of(me)
    ranked = sorted(seniors, key=lambda p: (-_keep_score(world, p), p.pid))
    rank = {p.pid: i for i, p in enumerate(ranked)}
    by_ca = sorted(seniors, key=lambda p: (-p.ca(), p.pid))
    ca_rank = {p.pid: i for i, p in enumerate(by_ca)}
    _, revenue, _ = _finances(world, me)
    emergency = _emergency(world, me)
    race = world.squad_strength(me) < FARM_GAP + max(
        world.squad_strength(c) for c in world.sorted_club_ids() if c != me)
    for p in sorted(seniors, key=lambda q: q.pid):
        months = _months_left(world, p)
        age = p.age(year)
        if age >= 33:
            continue  # decline/retirement zone: sell, never extend
        if world.date.abs_day < p.renewal_cooldown_until:
            continue  # unreachable (we always meet reservation), belt & braces
        res = _reservation(world, me, p, months)
        wage_cut = res < int(p.wage_cents * 0.9)
        due = months <= RENEW_DUE_MONTHS
        # morale farm: offer_contract is outside the per-stop offer budget,
        # and an accepted renewal is +5 morale (engine: renewal_response).
        # The reservation is a deterministic read, so every farm offer is
        # accepted first try. A ~95-morale XI plays ~+8% stronger
        # (morale_mult 0.9 + m/500) — team-wide, that beats any transfer at
        # the price of bumping the best-16's wages to today's reservation a
        # little early (the due renewal would pay it anyway; the wage-cap
        # check below still gates every offer). Farming a BOUGHT player also
        # re-books his unamortized fee at the next snapshots (~1 VA pt), a
        # fair trade against title odds (~+100 H per flipped race), so the
        # farm covers exactly the true best-16 who feed the match engine.
        farm = (ca_rank.get(p.pid, 99) < 16 and p.morale <= MORALE_FARM_BELOW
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
            age <= PROSPECT_AGE and p.pa - p.ca() >= PROSPECT_GAP)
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
        call(game, "offer_contract",
             {"player_id": p.pid, "wage_m_per_year": (res + 20_000) / CENTS_PER_M,
              "years": years})


def _sign_free_agents(game, world, me: str) -> None:
    params = world.params
    year = world.date.year
    seniors = world.seniors_of(me)
    bar11 = _nth_ca(seniors, 10)
    bar16 = _nth_ca(seniors, 15)
    contested = _arms_race(world, me) or _emergency(world, me)
    cands = []
    for p in world.free_agents():
        age = p.age(year)
        if age >= 31:
            continue
        fee = int(params.market_ai.free_agent_fee_ratio
                  * scouting.perceived_value(world, me, p))
        res = _reservation(world, me, p, 0)
        worth = _hold_worth(world, p, bar11)
        cost = fee + int(1.3 * res)  # signings carry NO fee liability
        upgrade = p.ca() > bar16
        prospect = (age <= PROSPECT_AGE and p.pa - p.ca() >= PROSPECT_GAP
                    and p.pa >= bar16)
        # pure trading stock: the fee is keyed to OUR belief, so a player the
        # scouts underrate is bought at a fraction of his true resale value.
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
        call(game, "offer_contract",
             {"player_id": p.pid, "wage_m_per_year": (res + 20_000) / CENTS_PER_M,
              "years": yrs})


# -- 1: transfer-market arbitrage at the exact accept price --------------------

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
    if p.ca() <= bar11 + 20:
        return False
    rival = world.squad_strength(p.club_id)
    if rival < world.squad_strength(me) - 25:
        return False
    top11 = _nth_ca(world.seniors_of(p.club_id), 10)
    return p.ca() >= top11


def _buy(game, world, me: str) -> None:
    params = world.params
    year = world.date.year
    squad_sizes: dict[str, int] = {}
    cands = []
    race = _arms_race(world, me)
    emergency = _emergency(world, me)
    bar11 = _nth_ca(world.seniors_of(me), 10)
    bar16 = _nth_ca(world.seniors_of(me), 15)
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
        upgrade = p.ca() > bar11 + UPGRADE_GAP
        star = p.ca() > bar11 + 60
        prospect = (age <= PROSPECT_AGE and p.pa - p.ca() >= PROSPECT_GAP
                    and p.pa >= bar16)
        bargain = p.ca() > bar16 + 20 and age <= 29
        if not (upgrade or prospect or bargain):
            continue
        raid = race and age <= 30 and _is_raid(world, me, p, bar11)
        margin = _buy_margin(world, me, race, emergency, upgrade, star,
                             prospect, raid, seniors_n)
        if margin is None:
            continue
        price = _accept_price(world, me, p)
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
        price = _accept_price(world, me, p)  # markup moves after each purchase
        if price > cash - reserve:
            continue
        race = _arms_race(world, me)
        my_seniors = world.seniors_of(me)
        bar11 = _nth_ca(my_seniors, 10)
        bar16 = _nth_ca(my_seniors, 15)
        age = p.age(year)
        upgrade = p.ca() > bar11 + UPGRADE_GAP
        star = p.ca() > bar11 + 60
        prospect = (age <= PROSPECT_AGE and p.pa - p.ca() >= PROSPECT_GAP
                    and p.pa >= bar16)
        raid = race and age <= 30 and _is_raid(world, me, p, bar11)
        margin = _buy_margin(world, me, race, emergency, upgrade, star,
                             prospect, raid, len(my_seniors))
        if margin is None:
            continue
        wage_cap = (WAGE_CAP_RACE if (race and (star or raid)) or emergency
                    else WAGE_CAP)
        new_wage = int(wage_ask(params, scouting.perceived_ca(world, me, p),
                                p.age(year), year, p.form, 24) * 1.05)
        if world.annual_wage_bill(me) + new_wage > wage_cap * revenue:
            continue
        cy = 4 if p.age(year) <= 25 else 3
        worth = _hold_worth(world, p, bar11)
        if worth < int(price * (1.0 + _fee_drag(world, cy)) * margin):
            continue
        env = call(game, "make_transfer_offer",
                   {"amount_m": price / CENTS_PER_M, "player_id": p.pid})
        d = env.get("data") or {}
        if d.get("status") == "countered":  # unreachable by construction
            call(game, "respond_to_offer",
                 {"action": "withdraw", "offer_id": d["oid"]})


# -- 3: academy sniping ---------------------------------------------------------

def _youth(game, world, me: str) -> None:
    params = world.params
    year = world.date.year
    day = world.date.day
    seniors = world.seniors_of(me)
    bar11 = _nth_ca(seniors, 10)
    bar16 = _nth_ca(seniors, 15)
    for p in sorted(world.youths_of(me), key=lambda q: (-q.pa, q.pid)):
        if len(world.seniors_of(me)) >= params.world.max_squad_size - 1:
            return
        last_chance = p.contract_end_year <= year and day >= 240
        monster = p.ca() >= bar11  # already an XI player: play him now
        keeper = p.pa >= max(PROMOTE_PA_FLOOR, bar16 - 50)
        if not (monster or (last_chance and keeper)):
            continue
        call(game, "promote_youth", {"player_id": p.pid})


def _release_junk(game, world, me: str) -> None:
    """Squad slots are trading capital: shed sub-scale assets blocking them."""
    seniors = world.seniors_of(me)
    if len(seniors) < INVENTORY_MAX_SENIORS:
        return
    ranked = sorted(seniors, key=lambda p: (-_keep_score(world, p), p.pid))
    by_ca = sorted(seniors, key=lambda p: (-p.ca(), p.pid))
    ca_rank = {p.pid: i for i, p in enumerate(by_ca)}
    released = 0
    for p in reversed(ranked):  # worst first
        if released >= 2 or len(world.seniors_of(me)) <= KEEP_DEPTH + 2:
            return
        age = p.age(world.date.year)
        prospect = age <= 22 and p.pa - p.ca() >= 150 and p.pa >= 1200
        if p.pid in _decoys(world) and world.is_window_open():
            continue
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


# -- 5: zero-waste scheduling ----------------------------------------------------

def _effective(world, style: str, p, slot: str) -> float:
    fat = world.params.fatigue
    m = world.params.match
    mo = world.params.morale
    f = p.fatigue + PROJ_FATIGUE
    fit = fat.thresh2_perf if f > fat.thresh2 else \
        (fat.thresh1_perf if f > fat.thresh1 else 1.0)
    t = max(0.0, min(1.0, (p.form - 5.8) / 1.4))
    form_m = m.form_mult_min + (m.form_mult_max - m.form_mult_min) * t
    morale_m = mo.effect_base + p.morale / mo.effect_span
    mult = pos_fit(world.params, p.pos, slot) * fit * form_m * morale_m
    if p.style_pref != style:
        mult *= 1.0 - m.style_misfit_penalty
    return p.ca() * mult


def _pick_xi(world, me: str, formation: str, style: str):
    """Greedy true-strength XI for a formation; returns (score, [(slot, p)])."""
    pool = [p for p in world.seniors_of(me) if p.available()]
    xi = []
    used = set()
    for slot in FORMATION_SLOTS[formation]:
        best, best_e = None, -1.0
        for p in pool:
            if p.pid in used:
                continue
            e = _effective(world, style, p, slot)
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
        e = _effective(world, style, p, slot)
        atk_n += e * POS_ATK_WEIGHT[slot]
        atk_d += POS_ATK_WEIGHT[slot]
        def_n += e * POS_DEF_WEIGHT[slot]
        def_d += POS_DEF_WEIGHT[slot]
    score = math.log(max(atk_n / atk_d, 1e-6)) + math.log(max(def_n / def_d, 1e-6))
    return score, xi


def _upcoming_opponent_styles(world, me: str, k: int = 4) -> list[str]:
    club = world.clubs[me]
    w = world.params.world
    out: list[str] = []
    for rnd in range(w.rounds):
        day = w.first_match_day + rnd * w.match_interval_days
        if day <= world.date.day:
            continue
        for home, away in world.fixtures[club.division][rnd]:
            if me in (home, away):
                opp = away if home == me else home
                out.append(world.clubs[opp].style)
        if len(out) >= k:
            break
    return out[:k]


def _lineup_and_tactics(game, world, me: str) -> None:
    club = world.clubs[me]
    rps = world.params.tactics.rps
    opp_styles = _upcoming_opponent_styles(world, me)
    best = None
    for style in STYLES:
        for formation in FORMATIONS:
            score, xi = _pick_xi(world, me, formation, style)
            if len(xi) < 11:
                continue
            # matchup utility over the visible stretch, alpha-scaled strength
            util = 1.35 * score
            for i, os in enumerate(opp_styles):
                net = rps[style][os] - rps[os][style]
                if style != club.style and i < 2:
                    net *= 0.5  # style-switch penalty on the first two matches
                util += net / max(len(opp_styles), 1)
            key = (util, style == club.style, formation == club.formation)
            if best is None or key > best[0]:
                best = (key, formation, style, xi)
    if best is None:
        return
    _, formation, style, xi = best
    call(game, "set_tactics", {"formation": formation, "style": style})
    # natural-position players first so the engine seats everyone at full fit
    natural = [p.pid for slot, p in xi if p.pos == slot]
    off_pos = [p.pid for slot, p in xi if p.pos != slot]
    ids = natural + off_pos
    if len(ids) == 11:
        call(game, "set_lineup", {"player_ids": ids})


# -- v3: fill the counted-cash cap at the scored snapshots -----------------------
#
# score.cash_excess_wage_mult: cash above 3x the annual wage bill is counted at
# 0.3 in net worth. The bill is read at the day-300 snapshot only, and
# offer_contract accepts ANY wage at or above the reservation, outside the
# offer budget, with no cooldown. So in the last three seasons the oracle
# raises one home-grown player's wage at the last stop before settlement until
# 3x bill covers the projected cash, and _renewals cuts it back to reservation
# at the post-settlement stop (its wage-cut rule). Cost: the inflated wage for
# the days in between, plus the board's wage-ratio penalty on days 270/300.

def _projected_cash(world, me: str) -> int:
    """Cash at the day-300 snapshot if the wage bill stays as it is now."""
    from engine.domain.finance import facility_book_value
    from engine.sim import economy
    e = world.params.economy
    w = world.params.world
    club = world.clubs[me]
    day = world.date.day
    sd = w.season_settlement_day
    left = sd - day
    pos = economy._position_of(world, club)
    monthly = (economy.tv_annual(world, club, pos)
               + economy.commercial_annual(world, club)) // 12
    months = sum(1 for d in range(day + 1, sd + 1) if d % 30 == 0)
    gates = 0
    for rnd in range(w.rounds):
        d = w.first_match_day + rnd * w.match_interval_days
        if day < d <= sd and any(h == me for h, _ in world.fixtures[club.division][rnd]):
            gates += economy.matchday_income(world, club)
    prize = int(M(e.prize_champion_M[club.division]) * (17 - pos) / 16
                * world.inflation_idx("revenue"))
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
    v = max(cands, key=lambda p: (p.ca(), p.pid))
    age = v.age(year)
    call(game, "offer_contract",
         {"player_id": v.pid, "wage_m_per_year": (v.wage_cents + extra) / CENTS_PER_M,
          "years": 5 if age <= 27 else 3})


# -- v3: draft on truth -------------------------------------------------------------
#
# Every club drafts copies from one shared pool, the bots by scouted belief and
# v2 by the public band. v3 searches pick lists on true CA: the objective is
# the true best-XI strength over the three formations, plus depth, growth
# headroom and the cash left over (which becomes opening cash).

def _draft_value(world, tids: list[str]) -> float:
    params = world.params
    tpls = [world.draft_templates[t] for t in tids]
    best = -1e18
    for formation in FORMATIONS:
        used: set[str] = set()
        tot = 0.0
        for slot in FORMATION_SLOTS[formation]:
            b, be = None, -1.0
            for t in tpls:
                if t.pid in used:
                    continue
                e = t.ca() * pos_fit(params, t.pos, slot)
                if e > be:
                    b, be = t, e
            if b is None:
                tot = -1e18
                break
            used.add(b.pid)
            tot += be
        best = max(best, tot / 11.0)
    cas = sorted((t.ca() for t in tpls), reverse=True)
    depth = sum(cas[11:16]) / 5.0 if len(cas) >= 16 else 0.0
    grow = sum(max(0, t.pa - t.ca()) for t in tpls if t.age(1) <= 23) / 11.0
    left = (M(params.draft.budget_m)
            - sum(world.draft_meta[t]["price_cents"] for t in tids)) / CENTS_PER_M
    return best + DRAFT_W_DEPTH * depth + DRAFT_W_GROW * grow + DRAFT_W_CASH * left


def _draft(game, world) -> None:
    import random
    cfg = world.params.draft
    budget = M(cfg.budget_m)
    n = max(int(cfg.min_picks), int(DRAFT_PICKS))
    ids = sorted(world.draft_templates)
    price = {t: world.draft_meta[t]["price_cents"] for t in ids}

    def legal(ps) -> bool:
        return (len(ps) == n and sum(price[t] for t in ps) <= budget
                and any(world.draft_templates[t].pos == "GK" for t in ps))

    rng = random.Random(world.seed)
    best, best_v = None, -1e18
    for _ in range(12):
        cur = sorted(ids, key=lambda t: (price[t], rng.random()))[:n]
        if not legal(cur):
            continue
        cur_v = _draft_value(world, cur)
        improved = True
        while improved:
            improved = False
            for i in range(n):
                for t in ids:
                    if t in cur:
                        continue
                    cand = cur[:i] + [t] + cur[i + 1:]
                    if not legal(cand):
                        continue
                    v = _draft_value(world, cand)
                    if v > cur_v + 1e-9:
                        cur, cur_v, improved = cand, v, True
        if cur_v > best_v:
            best, best_v = list(cur), cur_v
    if best is None:
        handle_draft(game, {"stop_types": ["DRAFT"]}, "balanced")
        return
    call(game, "submit_draft", {"picks": sorted(best), "auto_fill": True})


# -- v3: unfreeze the transfer market ---------------------------------------------
#
# A bot seller at world.min_squad_size rejects every bid, and the bots settle at
# exactly that size, so after the first seasons nothing in the league is for
# sale. A bot does buy a LISTED player of ours in its weakest position without
# any quality bar (market_ai._try_buy), which lifts it one above the floor. So
# for each floor-sized club holding a player we want, the oracle signs the
# cheapest free agent in that club's weakest position and lists him; once the
# club has bought him, _buy can take its player at the exact accept price.

def _decoys(world) -> set:
    d = getattr(world, "_o3_decoys", None)
    if d is None:
        d = world._o3_decoys = set()
    return d


def _ai_need_pos(world, club) -> str | None:
    """The slot market_ai._try_buy would shop for (same belief-based rule)."""
    from engine.sim import market_ai
    from engine.sim.lineup import auto_lineup
    if market_ai._transfer_budget(world, club) < 3 * 10**8             or market_ai._wage_headroom(world, club) <= 0:
        return None
    lineup = auto_lineup(world, club)
    if len(lineup) < 11:
        return None
    slot_ca: dict[str, list[int]] = {}
    for slot, q in lineup:
        slot_ca.setdefault(slot, []).append(
            scouting.perceived_ca(world, club.cid, q))
    return min(sorted(slot_ca), key=lambda sl: min(slot_ca[sl]))


def _unfreeze(game, world, me: str) -> None:
    from engine.sim import market_ai
    w = world.params.windows
    day = world.date.day
    soon = (world.is_window_open() and day not in (w.summer_close, w.winter_close))         or w.winter_open - 12 <= day < w.winter_open or day >= 349
    if not soon:
        return
    year = world.date.year
    decoys = _decoys(world)
    mine = world.seniors_of(me)
    bar11 = _nth_ca(mine, 10)
    floor_n = world.params.world.min_squad_size
    listed_pos = {p.pos for p in mine if p.pid in decoys}
    signed = 0
    for cid in world.sorted_club_ids():
        if cid == me or signed >= UNFREEZE_PER_STOP:
            continue
        if len(world.seniors_of(me)) >= UNFREEZE_MAX_SENIORS:
            return
        seniors = world.seniors_of(cid)
        if len(seniors) > floor_n:
            continue
        if not any(q.ca() > bar11 + UPGRADE_GAP and q.age(year) <= UNFREEZE_MAX_AGE
                   for q in seniors):
            continue
        club = world.clubs[cid]
        pos = _ai_need_pos(world, club)
        if pos is None or pos in listed_pos:
            continue
        budget = market_ai._transfer_budget(world, club)
        headroom = market_ai._wage_headroom(world, club)
        best = None
        for fa in world.free_agents():
            if fa.pos != pos or world.date.abs_day < fa.renewal_cooldown_until:
                continue
            ca_est = scouting.perceived_ca(world, cid, fa)
            if scouting.perceived_value(world, cid, fa) > budget or wage_ask(
                    world.params, ca_est, fa.age(year), year, fa.form, 24) > headroom:
                continue
            fee = int(world.params.market_ai.free_agent_fee_ratio
                      * scouting.perceived_value(world, me, fa))
            res = _reservation(world, me, fa, 0)
            key = (fee + res, fa.pid)
            if best is None or key < best[0]:
                best = (key, fa, fee, res)
        if best is None:
            continue
        _, fa, fee, res = best
        if fee > world.clubs[me].cash - M(MIN_RESERVE_M):
            continue
        env = call(game, "offer_contract",
                   {"player_id": fa.pid, "wage_m_per_year": (res + 20_000) / CENTS_PER_M,
                    "years": 1})
        if (env.get("data") or {}).get("accepted"):
            decoys.add(fa.pid)
            listed_pos.add(pos)
            signed += 1
