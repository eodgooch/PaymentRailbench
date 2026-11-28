"""The Night as a Scenario, generated from a seed (SPEC §9, ADR 0018).

`night(seed)` is pure: one `random.Random(seed)` draws, in a fixed order, the Customers
(fictional names from the fixed lists below), one Auction Close with its lots and one Payout
per seller, the buyers' ACH pulls that fund it, and the seeded Faults. The result is an
ordinary `Scenario`, so the runner, the Fault Manifest, the Inbox replay and every
determinism guarantee of ADR 0011 apply to it unchanged; `python -m railbench.night --dump`
prints it as YAML.

The shape of a Night, for `payouts` sellers:

- the buyers fund by ACH pull on a Thursday afternoon before the 16:00 New York ACH Cutoff
  (each exactly what they buy), and the auction closes at 17:00;
- about two in five sellers ask for an Instant Payout, over RTP at Mintwharf's risk within
  `INSTANT_PAYOUT_LIMIT`; the few whose proceeds exceed it fall back to a Standard Payout, as
  do the ones RTP declines and buyer-and-sellers (whose own purchases aren't paid for yet);
  the rest wait for Standard Payouts over ACH once their buyers' funds are Available;
- Faults, about one of each per hundred Payouts: Late Returns (R07, R10 or R11, weeks after
  settlement) on buyers whose sellers already took an Instant Payout, Returns inside the
  two-Banking-Day window (R01, R02, R03) before the funds were Available, delivery Faults on
  Payouts and on about one pull in twenty (duplicate, delayed or out-of-order Provider
  Events), a settlement webhook held five days,
  and every Settlement Report Fault: missing line, wrong amount, settlement after Cutoff,
  line listed twice, fee correction, Payout recall and orphan adjustment, each Payment taking
  at most one of them;
- the run goes on until the last pull's extended Return Window (R10's) has closed.
"""

import random
from collections import Counter
from datetime import UTC, datetime, timedelta

from railbench.common.returns import return_code
from railbench.common.settlement_reports import AdjustmentReason
from railbench.marketplace.service import seller_fee
from railbench.scenarios.model import (
    Adjustment,
    AfterCutoff,
    Customer,
    Delay,
    Duplicate,
    ListedTwice,
    MissingLine,
    Orphan,
    OutOfOrder,
    Return,
    Scenario,
    ScenarioAuctionClose,
    ScenarioFault,
    ScenarioLot,
    ScenarioPayment,
    ScenarioPayout,
    WrongAmount,
)
from railbench.simulator.model import EventName
from railbench.simulator.provider import ach_settles_at

DEFAULT_PAYOUTS = 300
DEFAULT_SEED = 2026
# Thursday 3 September 2026, 15:00 New York: the next Monday is Labor Day, so the buyers'
# funds are Available only on Wednesday and the Standard Payouts wait over the long weekend.
# In UTC, so `START + timedelta` is elapsed time across the November change of New York's
# clocks (an aware datetime in a ZoneInfo adds wall-clock time).
START = datetime(2026, 9, 3, 19, 0, tzinfo=UTC)
CLOSE_AT = timedelta(hours=2)  # 17:00 New York
INSTANT_PAYOUT_LIMIT = 500_000  # SPEC §13's default, fixed here so the Night ignores the env
SELLER_FEE_BPS = 1_000  # Mintwharf's fictional 10%
INSTANT_SHARE = 0.4
RTP_DECLINE_SHARE = 0.03
BUYER_AND_SELLER_SHARE = 0.1
BUYERS_PER_SELLER = 0.6
DELIVERY_FAULT_RATE = 0.05
DELIVERY_KINDS = ("duplicate", "delay", "out_of_order")
# The fewest Payouts a Night can have and still give every Fault its own Payment.
MINIMUM_PAYOUTS = 20

FIRST_NAMES = (
    "Adair", "Bettany", "Calloway", "Delphine", "Emrys", "Fenna", "Galen", "Henrike",
    "Isolde", "Jory", "Kestrel", "Linnea", "Marek", "Nerys", "Oriel", "Pilar",
    "Quillon", "Rosalind", "Soren", "Tamsin", "Ulla", "Vesper", "Wilder", "Xanthe",
    "Yestin", "Zuzana", "Ambrose", "Briony", "Caspian", "Dagny", "Evander", "Fable",
    "Greer", "Hollis", "Ines", "Jago", "Kerensa", "Lorcan", "Maelle", "Niamh",
    "Osric", "Perpetua", "Ronan", "Saoirse", "Thaddeus", "Undine", "Valko", "Wynne",
    "Yara", "Zephyr", "Albin", "Bryony", "Corisande", "Dorian", "Elowen", "Florian",
    "Gwenllian", "Hesper", "Ivo", "Juniper", "Kit", "Lysander", "Mireille", "Nico",
)  # fmt: skip
SURNAMES = (
    "Ashgrove", "Brackwater", "Coldharbour", "Dunmere", "Elderwick", "Fallowmere",
    "Gorsefield", "Hartwell", "Ivybridge", "Juniperlow", "Kettlewick", "Larkspur",
    "Mossbank", "Netherby", "Oakhollow", "Pennywhistle", "Quarrington", "Rookwood",
    "Saltmarsh", "Thistlecombe", "Underhay", "Vellacott", "Wexcombe", "Yarrowby",
    "Amberlane", "Birchmoor", "Cinderford", "Drakesby", "Emberley", "Foxmoor",
    "Glenhallow", "Hollowmere", "Inkpen", "Jessamy", "Kingsmere", "Lindqvale",
    "Marrowby", "Nightingale-Rowe", "Orchardson", "Pickerell", "Quenby", "Ravenhill",
    "Sorrelby", "Tidewell", "Umberleigh", "Varnham", "Willowcroft", "Yewdale",
    "Allardyce", "Brindlecombe", "Corriveau", "Dewhurst-Lyle", "Esterbrook", "Fernsby",
    "Grimsditch", "Halloran-Pike", "Ironside-Vale", "Jelliby", "Kilbride-Moss", "Lovibond",
    "Mortensby", "Nettlefold", "Ollerenshaw", "Pellingham",
)  # fmt: skip


def night(seed: int = DEFAULT_SEED, payouts: int = DEFAULT_PAYOUTS) -> Scenario:
    """The Night for `seed`, with one Payout per seller to `payouts` sellers."""
    if payouts < MINIMUM_PAYOUTS:
        raise ValueError(f"a Night needs at least {MINIMUM_PAYOUTS} Payouts for its Faults")
    return _Generator(random.Random(seed), seed, payouts).scenario()


def _proceeds(lots: tuple[ScenarioLot, ...]) -> Counter[str]:
    """What each seller is owed from these lots: hammer prices less Mintwharf's fee."""
    owed: Counter[str] = Counter()
    for lot in lots:
        owed[lot.seller] += lot.hammer_price - seller_fee(lot.hammer_price, SELLER_FEE_BPS)
    return owed


def owed_to(scenario: Scenario, close: ScenarioAuctionClose, seller: str) -> int:
    """What a seller is owed from the Auction Close: their hammer prices less the fee."""
    fee_bps = scenario.seller_fee_bps or 0
    return sum(
        lot.hammer_price - seller_fee(lot.hammer_price, fee_bps)
        for lot in close.lots
        if lot.seller == seller
    )


class _Generator:
    """Draws one Night, in a fixed order, from one Random."""

    def __init__(self, rng: random.Random, seed: int, payouts: int) -> None:
        self._rng = rng
        self._seed = seed
        self._payouts = payouts
        self._faults: list[ScenarioFault] = []
        self._taken: set[str] = set()  # Payments that already carry an exclusive Fault

    def scenario(self) -> Scenario:
        rng = self._rng
        both = max(2, round(self._payouts * BUYER_AND_SELLER_SHARE))
        only_buy = max(4, round(self._payouts * BUYERS_PER_SELLER))
        names = rng.sample(
            [f"{f} {s}" for f in FIRST_NAMES for s in SURNAMES], self._payouts + only_buy
        )
        customers = tuple(
            Customer(id=f"c-{n:04d}", name=name) for n, name in enumerate(names, start=1)
        )
        sellers = [c.id for c in customers[: self._payouts]]
        buyers = [c.id for c in customers[self._payouts :]] + sellers[:both]

        lots = self._lots(sellers, buyers)
        owes: Counter[str] = Counter()
        for lot in lots:
            owes[lot.buyer] += lot.hammer_price
        pulls = self._pulls(owes)
        payouts = self._payouts_for(sellers, lots, buyer_and_sellers=set(sellers[:both]))
        close = ScenarioAuctionClose(id="night-auction", at=CLOSE_AT, lots=lots, payouts=payouts)
        self._seed_faults(close, pulls, buyer_and_sellers=set(sellers[:both]))

        last_settlement = max(ach_settles_at(START + p.at) for p in pulls)
        until = return_code("R10").deadline(last_settlement) - START
        in_use = {lot.buyer for lot in lots} | {lot.seller for lot in lots}
        return Scenario(
            name="night",
            description=(
                f"An Auction Close with {self._payouts} Payouts over ACH and RTP, the buyers' "
                "ACH pulls and the seeded Faults, until the Return Windows have closed."
            ),
            seed=self._seed,
            start=START,
            customers=tuple(c for c in customers if c.id in in_use),
            payments=tuple(pulls),
            auction_closes=(close,),
            faults=tuple(self._faults),
            until=until,
            instant_payout_limit=INSTANT_PAYOUT_LIMIT,
            seller_fee_bps=SELLER_FEE_BPS,
        )

    def _lots(self, sellers: list[str], buyers: list[str]) -> tuple[ScenarioLot, ...]:
        rng = self._rng
        lots: list[ScenarioLot] = []
        for seller in sellers:
            for _ in range(rng.choices((1, 2, 3), weights=(60, 25, 15))[0]):
                buyer = rng.choice(buyers)
                while buyer == seller:
                    buyer = rng.choice(buyers)
                lots.append(
                    ScenarioLot(
                        id=f"lot-{len(lots) + 1:04d}",
                        buyer=buyer,
                        seller=seller,
                        hammer_price=self._hammer_price(),
                    )
                )
        return tuple(lots)

    def _hammer_price(self) -> int:
        """Whole dollars, in cents: mostly modest cards, some mid-range, a few grails worth
        more than the Instant Payout limit."""
        rng = self._rng
        tier = rng.choices(("common", "mid", "grail"), weights=(70, 26, 4))[0]
        low, high = {"common": (15, 400), "mid": (400, 3_500), "grail": (5_600, 14_000)}[tier]
        return rng.randint(low, high) * 100

    def _pulls(self, owes: Counter[str]) -> list[ScenarioPayment]:
        rng = self._rng
        return [
            ScenarioPayment(
                id=f"pull-{n:04d}",
                customer=buyer,
                amount=amount,
                at=timedelta(minutes=rng.randint(0, 55)),
                description="Buyer funds their Customer Balance",
            )
            for n, (buyer, amount) in enumerate(sorted(owes.items()), start=1)
        ]

    def _payouts_for(
        self, sellers: list[str], lots: tuple[ScenarioLot, ...], buyer_and_sellers: set[str]
    ) -> tuple[ScenarioPayout, ...]:
        rng = self._rng
        owed = _proceeds(lots)
        over_limit = sorted(s for s in sellers if owed[s] > INSTANT_PAYOUT_LIMIT)
        # At least one seller over the limit asks for an Instant Payout, so the fall-back
        # shows on every Night that has one.
        asks_over = rng.choice(over_limit) if over_limit else None
        payouts = []
        for n, seller in enumerate(sellers, start=1):
            instant = seller == asks_over or rng.random() < INSTANT_SHARE
            declined = instant and rng.random() < RTP_DECLINE_SHARE
            payouts.append(
                ScenarioPayout(
                    id=f"payout-{n:04d}",
                    seller=seller,
                    speed="instant" if instant else "standard",
                    rtp_outcome="decline" if declined else "settle",
                )
            )
        if not any(p.rtp_outcome == "decline" for p in payouts):
            # And at least one RTP decline: the first Instant Payout RTP would have sent.
            at = next(
                (
                    i
                    for i, p in enumerate(payouts)
                    if p.speed == "instant"
                    and owed[p.seller] <= INSTANT_PAYOUT_LIMIT
                    and p.seller not in buyer_and_sellers
                ),
                None,
            )
            if at is not None:
                payouts[at] = payouts[at].model_copy(update={"rtp_outcome": "decline"})
        return tuple(payouts)

    def _seed_faults(
        self,
        close: ScenarioAuctionClose,
        pulls: list[ScenarioPayment],
        buyer_and_sellers: set[str],
    ) -> None:
        rng = self._rng
        each = max(1, self._payouts // 100)
        owed = _proceeds(close.lots)
        # Payouts that go out over RTP at the close: asked for, within the limit, not
        # declined, and the seller owes nothing for their own purchases.
        over_rtp = [
            p
            for p in close.payouts
            if p.speed == "instant"
            and p.rtp_outcome == "settle"
            and owed[p.seller] <= INSTANT_PAYOUT_LIMIT
            and p.seller not in buyer_and_sellers
        ]
        rtp_sellers = {p.seller for p in over_rtp}
        # Buyers who aren't sellers, so a Return reaches no Payout of their own.
        plain_pulls = [p for p in pulls if p.customer not in buyer_and_sellers]
        behind_rtp = [
            p
            for p in plain_pulls
            if any(lot.buyer == p.customer and lot.seller in rtp_sellers for lot in close.lots)
        ]

        for pull in self._pick(behind_rtp, each):
            code = rng.choice(("R07", "R10", "R11"))
            days = rng.randint(14, 50)
            self._add(
                Return(
                    id=f"late-{code.lower()}-{pull.id}",
                    payment=pull.id,
                    code=code,
                    at=timedelta(days=days),
                )
            )
        for pull in self._pick(plain_pulls, each):
            code = rng.choice(("R01", "R02", "R03"))
            hours = rng.randint(2, 36)
            self._add(
                Return(
                    id=f"{code.lower()}-{pull.id}",
                    payment=pull.id,
                    code=code,
                    at=timedelta(hours=hours),
                )
            )
        # Standard Payouts that go out: none of the seller's buyers had a pull returned (one
        # that did waits for good, and a Fault on it would never show).
        returned = {p.customer for p in pulls if p.id in self._taken}
        standard = [
            p
            for p in close.payouts
            if p.speed == "standard"
            and not any(lot.seller == p.seller and lot.buyer in returned for lot in close.lots)
        ]
        for pull in self._pick(plain_pulls, each):
            self._add(MissingLine(id=f"missing-line-{pull.id}", payment=pull.id))
        for pull in self._pick(plain_pulls, each):
            by = -min(pull.amount - 100, rng.randint(1, 50) * 100)
            self._add(WrongAmount(id=f"wrong-amount-{pull.id}", payment=pull.id, by=by))
        for pull in self._pick(plain_pulls, each):
            self._add(AfterCutoff(id=f"after-cutoff-{pull.id}", payment=pull.id))
        for pull in self._pick(plain_pulls, each):
            amount = min(pull.amount, rng.randint(50, 500))
            self._add(
                Adjustment(
                    id=f"fee-correction-{pull.id}",
                    payment=pull.id,
                    amount=amount,
                    reason=AdjustmentReason.FEE_CORRECTION,
                    after=rng.randint(1, 3),
                )
            )
        for pull in self._pick(plain_pulls, 1):
            self._add(
                Delay(
                    id=f"settled-late-{pull.id}",
                    payment=pull.id,
                    event="settled",
                    by=timedelta(days=5),
                )
            )
        for pull in self._pick(plain_pulls, 1):
            amount = rng.randint(100, 900)
            self._add(Orphan(id=f"orphan-near-{pull.id}", payment=pull.id, amount=amount))
        for payout in self._pick(over_rtp, each):
            self._add(ListedTwice(id=f"listed-twice-{payout.id}", payment=payout.id))
        for payout in self._pick(standard, each):
            amount = max(100, owed[payout.seller] // rng.randint(4, 10))
            self._add(
                Adjustment(
                    id=f"recall-{payout.id}",
                    payment=payout.id,
                    amount=amount,
                    reason=AdjustmentReason.PAYOUT_RECALL,
                )
            )
        # Delivery Faults, which the Inbox and the state machines absorb: on the Payouts,
        # and on a share of the pulls that carry no other Fault.
        for payout in rng.sample(over_rtp, min(each, len(over_rtp))):
            self._faults.append(
                Duplicate(id=f"settled-twice-{payout.id}", payment=payout.id, event="settled")
            )
        for payout in rng.sample(standard, min(each, len(standard))):
            late_by = timedelta(minutes=rng.randint(10, 180))
            self._faults.append(
                Delay(
                    id=f"submitted-late-{payout.id}",
                    payment=payout.id,
                    event="submitted",
                    by=late_by,
                )
            )
        free = [p for p in plain_pulls if p.id not in self._taken]
        hit = rng.sample(free, max(len(DELIVERY_KINDS), round(len(free) * DELIVERY_FAULT_RATE)))
        for n, pull in enumerate(sorted(hit, key=lambda p: p.id)):
            self._faults.append(self._delivery_fault(pull, DELIVERY_KINDS[n % len(DELIVERY_KINDS)]))

    def _delivery_fault(self, pull: ScenarioPayment, kind: str) -> ScenarioFault:
        rng = self._rng
        event: EventName = rng.choice(("submitted", "settled"))
        match kind:
            case "duplicate":
                times = rng.randint(1, 2)
                return Duplicate(
                    id=f"duplicate-{pull.id}", payment=pull.id, event=event, times=times
                )
            case "delay":
                late_by = timedelta(minutes=rng.randint(1, 360))
                return Delay(id=f"delay-{pull.id}", payment=pull.id, event=event, by=late_by)
            case _:
                return OutOfOrder(
                    id=f"out-of-order-{pull.id}",
                    payment=pull.id,
                    event="submitted",
                    after="settled",
                )

    def _pick[T: ScenarioPayment | ScenarioPayout](self, pool: list[T], count: int) -> list[T]:
        """`count` Payments from `pool` that carry no exclusive Fault yet."""
        free = [p for p in pool if p.id not in self._taken]
        if len(free) < count:
            raise ValueError(f"a Night needs at least {MINIMUM_PAYOUTS} Payouts for its Faults")
        return self._rng.sample(free, count)

    def _add(self, fault: ScenarioFault) -> None:
        self._taken.add(fault.payment)
        self._faults.append(fault)
