"""CGT events: one flat row per capital gain or loss, which every CGT report reads from.

Sources:
* a disposal (one SellAllocation), split into two rows by s112-155 when a parcel held
  across 1 July 2027 is sold after it and the 2027 regime is modelled
* a gain attributed by a managed investment trust's annual statement
* a parcel still held, as if sold today (`unrealised_events`, a guide only)
"""

from dataclasses import dataclass, fields, replace
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast, overload

from django.db.models import Sum
from djmoney.money import Money

from share_dinkum_app.cgt import (
    classification,
    cutover as cutover_module,
    discount as discount_module,
    indexation as indexation_module,
    residency as residency_module,
    tap as tap_module,
)
from share_dinkum_app import constants
from share_dinkum_app.choices import CostBaseBasis, TaxpayerType
from share_dinkum_app.constants import (
    CGT_CUTOVER_DATE,
    CGT_GAIN_DEFERRED_NON_RESIDENTIAL,
    CGT_GAIN_NON_RESIDENTIAL,
    CGT_GAIN_RESIDENTIAL,
)

if TYPE_CHECKING:
    from share_dinkum_app.models import (
        Account, AttributionStatement, CurrentExchangeRate, FiscalYear, Instrument, Parcel, Buy, Sell,
        SellAllocation,
    )

#: A disposal of a parcel: one SellAllocation.
SOURCE_DISPOSAL = 'disposal'

#: A capital gain attributed by a managed investment trust, from its annual statement.
SOURCE_ATTRIBUTION = 'trust_attribution'

#: A parcel still held, as if sold today. Never part of `all_events`.
SOURCE_UNREALISED = 'unrealised'

#: Takes Money to the account currency, or None if there is no rate.
Converter = Callable[[Money], Money | None]

#: Shares sold within 30 days after their deferred employee scheme taxing point make no capital
#: gain or loss: the taxing point moves to the sale (s83A-120(3)), and a CGT event on or before it
#: is disregarded (s130-80(1)(d)(ii)). The whole gain is employee share scheme income.
REASON_ESS_30_DAYS = ('s83A-120(3) and s130-80(1): sold within 30 days of the employee share scheme '
                      'taxing point, so the gain is ESS income, not a capital gain')
ESS_30_DAYS = timedelta(days=30)


def _within_ess_30_days(buy: 'Buy', sale_date: date) -> bool:
    taxing_point = buy.ess_taxing_point
    return taxing_point is not None and sale_date <= taxing_point + ESS_30_DAYS

#: Why an unrealised row has no figures.
PENDING_NO_PRICE = 'No current price for {instrument}, so its value is unknown.'
PENDING_NO_RATE = 'No exchange rate from {currency} to {account_currency}, so its value is unknown.'

#: Why a holding kept through a return to Australian residency is not final.
PENDING_RETURNED = (
    'Held on {day:%d %B %Y}, when you became an Australian resident, which this figure does not '
    'allow for, so it is not final. Unless it was then taxable Australian property, or an employee '
    'share scheme interest the rule excepts, it is taken to be acquired that day at its market value '
    '(s855-45, or s768-955 after temporary residency). That changes the cost base, the discount and '
    'the 12-month rule.'
)

#: TAP status values, re-exported from cgt.tap for reports.
TAP = tap_module.TAP
NTAP = tap_module.NTAP

#: The gain is eligible for the CGT discount.
METHOD_DISCOUNT = 'discount'

#: No discount: held 12 months or less, indexed, post-cutover, or a trust's other-method gain.
METHOD_OTHER = 'other'

REGIME_PRE_CUTOVER = 'pre_2027'
REGIME_POST_CUTOVER = 'post_2027'

#: A disposal not split by s112-155.
SLICE_WHOLE = 'whole'

#: The two halves of a disposal split by s112-155. They share a sell allocation id and,
#: before indexation, sum to the whole gain.
SLICE_PRE_CUTOVER = 'pre_cutover'
SLICE_POST_CUTOVER = 'post_cutover'

#: No indexation applied. Distinct from 1.000, which means indexed with flat CPI.
NO_INDEXATION = None


@dataclass(frozen=True)
class CGTEvent:
    """One capital gains event, with everything needed to characterise and trace it.

    Frozen, so reports cannot alter figures.
    """

    # --- what and when -----------------------------------------------------
    source: str
    event_date: date
    fiscal_year: str | None
    instrument: str
    #: The CGT schedule category, from the instrument's legal form and market.
    asset_category: str
    #: False if the instrument's legal form is not confirmed by the user.
    asset_category_confirmed: bool

    # --- traceability, so any figure can be followed back to its records ----
    #: Primary key values, not strings.
    sell_allocation_id: object | None
    parcel_id: object | None
    buy_id: object | None
    sell_id: object | None
    legacy_buy_id: str | None
    legacy_sell_id: str | None

    # --- holding period ----------------------------------------------------
    purchase_date: date | None
    sale_date: date | None
    quantity: Decimal | None
    days_held: int | None

    # --- cost base build-up, which must sum to cost_base --------------------
    unit_buy_price: Money | None
    buy_consideration: Money | None
    buy_brokerage: Money | None
    #: What the options exercised into the shares cost (s134-1(1) item 1), with any of the
    #: exercise price their rounded unit price leaves out; zero for a purchase.
    option_cost_base: Money | None
    cost_base_adjustments: Money | None
    cost_base: Money | None

    # --- proceeds ----------------------------------------------------------
    unit_sale_price: Money | None
    gross_proceeds: Money | None
    sell_brokerage: Money | None
    net_proceeds: Money | None

    # --- outcome -----------------------------------------------------------
    #: Signed: negative is a loss.
    capital_gain: Money | None
    #: Each non-negative, at most one non-zero. The schedule reports them separately.
    gross_gain: Money | None
    gross_loss: Money | None

    # --- characterisation --------------------------------------------------
    method: str
    discount_percentage: Decimal
    regime: str
    #: TAP, NTAP, mixed, or None where residency has not been declared.
    tap_status: str | None = None
    #: Australian residency status on the day of the event, or None where undeclared.
    residency_status: str | None = None
    #: Whether the gain is excluded from the Australian return. Kept, not filtered out, so
    #: reports can explain it.
    is_disregarded: bool = False
    #: The provision that disregards it.
    disregard_reason: str | None = None
    #: Whether the discount used declared residency or was assumed.
    discount_basis: str = residency_module.BASIS_LEGACY
    #: True if only the instrument's TAP override makes this disposal non-taxable.
    tap_override_suppressed_deeming: bool = False

    # --- the 2027 regime ---------------------------------------------------
    #: Whole disposal, or one half of an s112-155 split.
    slice: str = SLICE_WHOLE
    #: The s102-6 category, which sets the order losses are applied. Set from the cutover only.
    gain_category: str | None = None
    #: The Division 114 factor applied to the cost base, or None if not indexed.
    indexation_factor: Decimal | None = None
    #: Why this row is not final, e.g. a missing valuation or CPI quarter, or an outcome that
    #: needs explaining. Makes the schedule a draft.
    pending_reason: str | None = None
    #: Whether the source statement reconciles; None if there was nothing to check.
    source_reconciles: bool | None = None


#: Reported precision: totals at four places, unit prices at six, matching storage. Rounds
#: away Decimal division residue (e.g. 2019.106200000001099999999996).
TOTAL_PLACES = Decimal('0.0001')
UNIT_PLACES = Decimal('0.000001')


@overload
def _money(value: Money, places: Decimal = ...) -> Money: ...


@overload
def _money(value: None, places: Decimal = ...) -> None: ...


def _money(value: Money | None, places: Decimal = TOTAL_PLACES) -> Money | None:
    """Round a Money to `places`, ROUND_HALF_UP to match `convert_to_decimal_field`."""
    if value is None:
        return None
    return Money(value.amount.quantize(places, rounding=ROUND_HALF_UP), value.currency)


def event_fields() -> list[str]:
    """CGTEvent field names in declaration order, for report columns."""
    return [f.name for f in fields(CGTEvent)]


def event_key(source: str | None, sell_allocation_id: object | None, slice: str | None,
              instrument: str | None, event_date: date | None, method: str | None,
              tap_status: str | None) -> str:
    """What names one event across recalculations, so a snapshot row can be matched to today's.

    A disposal by its sell allocation and slice, since both halves of a sale split at 1 July
    2027 share an allocation. A trust's gain by its statement (instrument and year end), method
    and TAP status, which is one event each. A blank source is a row captured before the source
    was recorded, which was always a whole disposal.
    """
    if source == SOURCE_ATTRIBUTION:
        day = event_date.isoformat() if event_date else ''
        # A blank and a None TAP status are the same: stored rows hold blank for an unknown one.
        return f'{SOURCE_ATTRIBUTION}|{instrument}|{day}|{method or ""}|{tap_status or ""}'
    return f'{SOURCE_DISPOSAL}|{sell_allocation_id}|{slice or SLICE_WHOLE}'


def _gain_category(instrument: 'Instrument | None', deferred: bool = False) -> str:
    """The s102-6 category a gain falls into.

    Residential only for real property; the Subdivision 26-155 quarantining that category
    needs is not implemented.
    """
    if classification.is_real_property(instrument):
        return CGT_GAIN_RESIDENTIAL
    return CGT_GAIN_DEFERRED_NON_RESIDENTIAL if deferred else CGT_GAIN_NON_RESIDENTIAL


def models_2027_regime(account: 'Account | None') -> bool:
    """Whether this portfolio models the 2027 regime. False for None."""
    return bool(getattr(account, 'model_2027_regime', False))


def _regime_for(event_date: date | None) -> str:
    if event_date is None:
        return REGIME_PRE_CUTOVER
    return REGIME_POST_CUTOVER if event_date >= CGT_CUTOVER_DATE else REGIME_PRE_CUTOVER


def _events_from_allocation(allocation: 'SellAllocation', account: 'Account | None' = None,
                            declared: residency_module.Periods | None = None) -> list[CGTEvent]:
    """Events for one SellAllocation: one row, or two if split at the 2027 cutover.

    Proceeds are the sale's apportioned by quantity; the cost base is the parcel's total.
    """
    parcel = allocation.parcel
    sell = allocation.sell
    buy = parcel.buy

    quantity = allocation.quantity
    share_of_sale = (quantity / sell.quantity) if sell.quantity else Decimal('0')

    # Multiply before dividing, which is how SellAllocation.total_capital_gain does it.
    # Dividing first and multiplying after gives an answer that differs in the last digit,
    # so the two routes disagreed about the same quantity -- the exact class of drift this
    # package exists to remove.
    net_proceeds = _money(
        (sell.proceeds * quantity / sell.quantity) if sell.quantity
        else Money(Decimal('0'), sell.proceeds.currency))
    cost_base = _money(parcel.total_cost_base)
    capital_gain = _money(allocation.total_capital_gain)

    gain_amount = getattr(capital_gain, 'amount', Decimal('0'))
    zero = Money(Decimal('0'), sell.proceeds.currency)
    gross_gain = capital_gain if gain_amount > 0 else zero
    gross_loss = -capital_gain if gain_amount < 0 else zero

    # The buy's date for shares bought as shares; see `Buy.acquired_for_cgt` for the others.
    acquired, discount_from = buy.acquired_for_cgt, buy.discount_counted_from
    eligible = discount_module.is_discount_eligible(discount_from, sell.date)

    tap_status = tap_module.parcel_tap_status(
        account, sell.instrument, acquired, sell.date, declared=declared)
    is_disregarded, disregard_reason = tap_module.disregard(
        account, tap_status, sell.date, declared=declared)

    whole = CGTEvent(
        source=SOURCE_DISPOSAL,
        event_date=sell.date,
        fiscal_year=allocation.fiscal_year.name if allocation.fiscal_year else None,
        instrument=sell.instrument.name,
        asset_category=classification.asset_category(sell.instrument),
        asset_category_confirmed=bool(sell.instrument.is_classified),

        sell_allocation_id=allocation.id,
        parcel_id=parcel.id,
        buy_id=buy.id,
        sell_id=sell.id,
        legacy_buy_id=buy.legacy_id,
        legacy_sell_id=sell.legacy_id,

        purchase_date=discount_from,
        sale_date=sell.date,
        quantity=quantity,
        days_held=(sell.date - discount_from).days,

        unit_buy_price=_money(parcel.adjusted_buy_price, UNIT_PLACES),
        buy_consideration=_money(parcel.adjusted_buy_price * quantity),
        buy_brokerage=_money(parcel.adjusted_unit_brokerage * quantity),
        option_cost_base=_money(parcel.adjusted_unit_option_cost_base * quantity),
        cost_base_adjustments=_money(
            parcel.total_adjustments * share_of_parcel(parcel, quantity)),
        cost_base=cost_base,

        unit_sale_price=_money(sell.unit_price_converted, UNIT_PLACES),
        gross_proceeds=_money(sell.unit_price_converted * quantity),
        sell_brokerage=_money(sell.total_brokerage_converted * share_of_sale),
        net_proceeds=net_proceeds,

        capital_gain=capital_gain,
        gross_gain=gross_gain,
        gross_loss=gross_loss,

        method=METHOD_DISCOUNT if eligible else METHOD_OTHER,
        discount_percentage=discount_module.discount_percentage(
            discount_from, sell.date, account=account, declared=declared),
        regime=_regime_for(sell.date),
        tap_status=tap_status,
        source_reconciles=None,
        residency_status=residency_module.status_on(account, sell.date, declared=declared),
        is_disregarded=is_disregarded,
        disregard_reason=disregard_reason,
        discount_basis=residency_module.basis(account, declared=declared),
        tap_override_suppressed_deeming=tap_module.override_suppresses_deeming(
            account, sell.instrument, acquired, sell.date, declared=declared),
    )

    if sell.exercise_id is not None:
        events = _exercise_events(whole, allocation, account=account, declared=declared)
        # s855-45(4)(b) leaves start-up options as they were on a return to residency.
        if sell.exercise is not None and sell.exercise.cost_base_basis == CostBaseBasis.START_UP:
            return events
    elif _within_ess_30_days(buy, sell.date):
        return [replace(whole, is_disregarded=True, disregard_reason=REASON_ESS_30_DAYS)]
    elif sell.date < CGT_CUTOVER_DATE or not models_2027_regime(account):
        # Two gates, and only one of them is a setting. The account's is read here rather than
        # from a module constant, which is what makes it something a person can actually change.
        # The legal gate and the rollout gate. The first is permanent: a CGT event before
        # 1 July 2027 is governed by the old regime whatever this application later learns.
        # The second is a safety switch, and it is inert in practice for as long as no
        # disposal can have happened after the cutover.
        events = [whole]
    else:
        events = _apply_cutover(whole, parcel, quantity, sell.date, sell.instrument, account=account,
                                declared=declared)

    returned = _pending_return(account, buy, sell.instrument, sell.date, declared=declared)
    return [_with_pending(event, returned) for event in events]


def _pending_return(account: 'Account | None', buy: 'Buy', instrument: 'Instrument', held_until: date,
                    declared: residency_module.Periods | None = None) -> str | None:
    """Why a holding kept through a return to Australian residency is not final, or None.

    s855-45, and s768-955 on ceasing to be a temporary resident, take an asset owned just before
    and not then taxable Australian property to be acquired that day at its market value. That is
    not modelled. The options exercised into shares count too, as their cost went into the shares'.
    """
    if declared is None:
        declared = residency_module.periods(account)
    arrivals = [day for day, purpose in cutover_module.deemed_reset_dates(account, declared)
                if purpose == cutover_module.PURPOSE_ARRIVAL]
    if not arrivals:
        return None
    holdings = [(instrument, buy.acquired_for_cgt, held_until)]
    if (buy.exercise is not None and buy.option_buy is not None
            and buy.exercise.cost_base_basis == CostBaseBasis.ROLLOVER):
        holdings.append((buy.option_buy.instrument, buy.option_buy.date, buy.acquired_for_cgt))
    reached = [
        day for day in arrivals for held, acquired, until in holdings
        if acquired < day <= until and tap_module.parcel_tap_status(
            account, held, acquired, day - timedelta(days=1), declared=declared) == tap_module.NTAP
    ]
    return PENDING_RETURNED.format(day=max(reached)) if reached else None


def _exercise_events(whole: CGTEvent, allocation: 'SellAllocation', account: 'Account | None' = None,
                     declared: residency_module.Periods | None = None) -> list[CGTEvent]:
    """Options exercised make no capital gain (s134-1(4)), except one deferred from 2027.

    From 1 July 2027, exercising options held on 30 June 2027 realises the gain or loss from their
    deemed sale that day (s112-155, s112-160): exercise is CGT event C2, and every CGT event but
    E4, E10 and G1 is a realisation event (s977-5). That gain is the deferred slice of a sale split
    at the cutover. A deferred employee scheme's options whose taxing point is still to come have
    none, as every CGT event before it is disregarded (s130-80(1)(d)(ii)); the market value basis
    is for those.
    """
    sell = allocation.sell
    if sell.date < CGT_CUTOVER_DATE or not models_2027_regime(account):
        return []
    if sell.exercise is None or sell.exercise.cost_base_basis == CostBaseBasis.MARKET_VALUE:
        return []
    parcel = allocation.parcel
    applies, reason = cutover_module.deemed_sale_applies(
        account, parcel.buy.acquired_for_cgt, sell.date, declared=declared,
        testing_from=parcel.buy.discount_counted_from)
    # A row with no gain, saying why the figure is not known, as a share sale has.
    unknown = replace(whole, slice=SLICE_PRE_CUTOVER, sale_date=cutover_module.DEEMED_SALE_DATE,
                      gain_category=_gain_category(sell.instrument, deferred=True))
    if not applies:
        # A reason means residency still to be declared leaves open whether the options were
        # deemed sold.
        return [replace(unknown, pending_reason=reason)] if reason else []
    market_value, _source = parcel.market_value_at(
        cutover_module.DEEMED_SALE_DATE, purpose=cutover_module.PURPOSE_CUTOVER)
    if market_value is None:
        return [replace(unknown, pending_reason=cutover_module.PENDING_NO_VALUATION.format(
            instrument=sell.instrument.name, day=cutover_module.DEEMED_SALE_DATE.isoformat()))]
    market_value = _money(market_value * share_of_parcel(parcel, allocation.quantity))
    deferred, _post = _split_events(
        whole, parcel.buy, sell.date, sell.instrument, market_value, False, [],
        account=account, declared=declared)
    return [deferred]


@dataclass(frozen=True)
class _OptionElement:
    """The cost of the options exercised into shares, as a part of their cost base."""
    #: As `Parcel.total_cost_base` has it: what the options cost.
    stored: Money
    #: As the 2027 rules have it: their value on 30 June 2027, if they were deemed sold then.
    amount: Money
    #: When it is indexed from (s114-15(5)): when the options were bought, or 1 July 2027.
    incurred: date
    pending_reason: str | None = None


def _option_element(parcel: 'Parcel', quantity: Decimal, account: 'Account | None' = None,
                    declared: residency_module.Periods | None = None) -> _OptionElement | None:
    """The options' part of `quantity` units of `parcel`, or None for shares bought as shares.

    Options held on 30 June 2027 and exercised after it were deemed sold that day and rebought for
    their market value (s112-155(2)), so that value, rather than what they cost, goes into the
    shares, indexed from 1 July 2027. Their deferred gain is the exercise's (`_exercise_events`).
    """
    buy = parcel.buy
    exercise, option_buy = buy.exercise, buy.option_buy
    if exercise is None or option_buy is None or exercise.cost_base_basis == CostBaseBasis.MARKET_VALUE:
        return None
    stored = _money(parcel.adjusted_unit_option_cost_base * quantity)
    applies, reason = cutover_module.deemed_sale_applies(
        account, option_buy.date, buy.date, declared=declared)
    if not applies:
        # A reason means residency still to be declared leaves open whether the options were
        # deemed sold, and so which figure is right.
        return _OptionElement(stored, stored, option_buy.date, reason)

    # The share of the buy's options in these units: the buy's units are today's, after splits.
    fraction = quantity / (buy.quantity * parcel.cumulative_split_multiplier)
    total = _zero_like(stored)
    for allocation in exercise.sale.sale_allocation.filter(
            is_active=True, parcel__buy_id=option_buy.pk).select_related('parcel__buy'):
        value, _source = allocation.parcel.market_value_at(
            cutover_module.DEEMED_SALE_DATE, purpose=cutover_module.PURPOSE_CUTOVER)
        if value is None:
            return _OptionElement(stored, stored, option_buy.date, cutover_module.PENDING_NO_VALUATION.format(
                instrument=option_buy.instrument.name, day=cutover_module.DEEMED_SALE_DATE.isoformat()))
        total = total + value
    # The exercise price the rounded unit price leaves out stays, as it is not the options' cost.
    return _OptionElement(stored, _money((total + buy.exercise_price_rounding) * fraction), CGT_CUTOVER_DATE)


def _with_option_element(whole: CGTEvent, element: _OptionElement) -> CGTEvent:
    """`whole` with the options' part of its cost base as the 2027 rules have it."""
    if element.amount == element.stored:
        return whole
    assert whole.cost_base is not None  # set on every disposal and open parcel
    cost_base = whole.cost_base - element.stored + element.amount
    if whole.net_proceeds is None:
        return replace(whole, option_cost_base=element.amount, cost_base=cost_base)
    gain = whole.net_proceeds - cost_base
    zero = _zero_like(gain)
    return replace(
        whole, option_cost_base=element.amount, cost_base=cost_base, capital_gain=gain,
        gross_gain=gain if gain.amount > 0 else zero, gross_loss=-gain if gain.amount < 0 else zero)


def _with_pending(event: CGTEvent, reason: str | None) -> CGTEvent:
    if reason is None:
        return event
    joined = f'{event.pending_reason} {reason}' if event.pending_reason else reason
    return replace(event, pending_reason=joined)


def _apply_cutover(whole: CGTEvent, parcel: 'Parcel', quantity: Decimal, sale_date: date,
                   instrument: 'Instrument', account: 'Account | None' = None,
                   declared: residency_module.Periods | None = None) -> list[CGTEvent]:
    """Characterise `quantity` of `parcel` disposed of on `sale_date`, on or after 1 July 2027.

    Two rows where s112-155 deems the parcel sold at the cutover: a deferred slice keeping the
    discount and a post-cutover slice indexed instead. One row where the deemed sale does not
    apply, or no cutover valuation exists (marked pending). Shared by real sales and the
    hypothetical ones of `unrealised_events`, so the two cannot be characterised differently.
    """
    buy = parcel.buy
    acquired = buy.acquired_for_cgt

    indexation_eligible = indexation_module.is_indexation_eligible(
        account, acquired, sale_date, declared=declared, testing_from=buy.discount_counted_from)
    fraction = indexation_module.resident_fraction(
        account, buy.discount_counted_from, sale_date, declared=declared)

    applies, reason = cutover_module.deemed_sale_applies(
        account, acquired, sale_date, declared=declared, testing_from=buy.discount_counted_from)

    if not applies:
        element = _option_element(parcel, quantity, account=account, declared=declared)
        if element is not None:
            whole = _with_option_element(whole, element)
        event = _single_post_cutover_event(
            whole, buy, sale_date, instrument, indexation_eligible, reason,
            adjustments_by_year(parcel, quantity), account=account, declared=declared,
            incurred=[(element.incurred, element.amount)] if element is not None else [],
            fraction=fraction)
        return [_with_pending(event, element.pending_reason if element is not None else None)]

    market_value, _source = parcel.market_value_at(
        cutover_module.DEEMED_SALE_DATE, purpose=cutover_module.PURPOSE_CUTOVER)
    if market_value is None:
        return [replace(
            whole,
            gain_category=_gain_category(instrument),
            pending_reason=cutover_module.PENDING_NO_VALUATION.format(
                instrument=instrument.name,
                day=cutover_module.DEEMED_SALE_DATE.isoformat()),
        )]

    market_value = _money(market_value * share_of_parcel(parcel, quantity))
    later_adjustments = adjustments_by_year(parcel, quantity, since=CGT_CUTOVER_DATE)
    deferred, post = _split_events(
        whole, buy, sale_date, instrument, market_value, indexation_eligible, later_adjustments,
        fraction=fraction, account=account, declared=declared)
    if _indexation_turns_on_gap(account, buy, sale_date, declared):
        post = _with_pending(post, PENDING_UNDECLARED_SPLIT_INDEXATION)
    return [deferred, post]


def adjustments_by_year(parcel: 'Parcel', quantity: Decimal,
                        since: date | None = None) -> list[indexation_module.Adjustment]:
    """`quantity`'s share of the parcel's cost base adjustments, by income year end.

    `since` keeps only the years ending on or after it. Those ending after 30 June 2027
    belong to the asset reacquired at the cutover, not the one deemed sold; one for the year
    ending 30 June 2027 stays with the deemed sale, since s104-107B applies it at the end of
    that year. Picked by the adjustment's year rather than the allocation's
    `activation_date`, which becomes the sale or split date whenever an allocation is split.
    Amounts are unrounded; round their total.
    """
    allocations = parcel.cost_base_adjustment_allocation.filter(deactivation_date__isnull=True)
    if since is not None:
        allocations = allocations.filter(
            cost_base_adjustment__financial_year_end_date__gte=since)
    totals = (
        allocations.values('cost_base_adjustment__financial_year_end_date')
        .annotate(total=Sum('cost_base_increase'))
        .order_by('cost_base_adjustment__financial_year_end_date')
    )
    share = share_of_parcel(parcel, quantity)
    # The same currency as Parcel.total_adjustments, which these are a part of.
    currency = parcel.buy.account.currency
    return [
        (row['cost_base_adjustment__financial_year_end_date'],
         Money(row['total'] * share, currency))
        for row in totals if row['total']
    ]


def _outcome(proceeds: Money, indexed_cost_base: Money, plain_cost_base: Money) -> tuple[Money, Money]:
    """Return `(signed gain, cost_base_used)` given indexed and unindexed cost bases.

    Indexation can reduce a gain but never create a loss: a loss uses the reduced cost base,
    which excludes indexation (s110-55). Proceeds between the two give neither.
    """
    zero = _zero_like(proceeds)
    if proceeds > indexed_cost_base:
        return proceeds - indexed_cost_base, indexed_cost_base
    if proceeds < plain_cost_base:
        return proceeds - plain_cost_base, plain_cost_base
    return zero, proceeds


def _discount_ends(account: 'Account | None', acquired: date,
                   declared: residency_module.Periods | None) -> bool:
    """Whether a whole gain made from 1 July 2027 gets no discount (s115-100(f), s115-115(1A)).

    A trust's or an individual's, whatever their residency, as no status gives one. A complying
    super fund keeps its third. The exception is an individual's holding from before the cutover
    with no residency declared at all: it is not split, so it stays under the earlier rules.
    """
    taxpayer_type = discount_module.taxpayer_type_of(account)
    if taxpayer_type == TaxpayerType.TRUST:
        return True
    if taxpayer_type in (TaxpayerType.COMPANY, TaxpayerType.SMSF):
        return False
    if acquired >= CGT_CUTOVER_DATE:
        return True
    if declared is None:
        declared = residency_module.periods(account)
    return bool(declared)


def _single_post_cutover_event(whole: CGTEvent, buy: 'Buy', sale_date: date, instrument: 'Instrument',
                               indexation_eligible: bool,
                               reason: str | None,
                               adjustments: list[indexation_module.Adjustment],
                               account: 'Account | None' = None,
                               declared: residency_module.Periods | None = None,
                               incurred: list[indexation_module.Adjustment] | None = None,
                               fraction: Decimal = Decimal('1')) -> CGTEvent:
    """A post-cutover disposal that s112-155 does not split.

    It has no discount (`_discount_ends`). If indexation is available it is mandatory
    (s110-36(1A)), for the part residency leaves (`fraction`). `reason` is why the row is not
    split, where that is not final.

    Each of `adjustments` is indexed from its own quarter, and each of `incurred` (the options
    exercised into the shares) from when it was paid (`indexed_cost_base`). The factor reported is
    the one for the rest of the cost base.
    """
    category = _gain_category(instrument)
    if _discount_ends(account, buy.acquired_for_cgt, declared):
        whole = replace(whole, method=METHOD_OTHER, discount_percentage=Decimal('0'))
    # A sale straddling the cutover is explained by `reason` instead.
    gap = None
    if buy.acquired_for_cgt >= CGT_CUTOVER_DATE and _indexation_turns_on_gap(account, buy, sale_date, declared):
        gap = PENDING_UNDECLARED_INDEXATION
    if not indexation_eligible:
        return _with_pending(replace(whole, gain_category=category, pending_reason=reason), gap)

    net_proceeds, plain_cost_base = whole.net_proceeds, whole.cost_base
    assert net_proceeds is not None and plain_cost_base is not None  # set on every disposal
    try:
        factor = indexation_module.indexation_factor(
            buy.acquired_for_cgt, sale_date, fraction=fraction)
        indexed_cost_base = _money(cast(Money, indexation_module.indexed_cost_base(
            plain_cost_base, buy.acquired_for_cgt, sale_date, adjustments=adjustments,
            incurred=incurred or (), fraction=fraction)))
    except indexation_module.IndexationDataUnavailable as exc:
        return replace(whole, gain_category=category, pending_reason=str(exc))

    gain, cost_base_used = _outcome(net_proceeds, indexed_cost_base, plain_cost_base)
    return _with_pending(replace(
        whole,
        cost_base=cost_base_used,
        capital_gain=gain,
        gross_gain=gain if gain.amount > 0 else _zero_like(gain),
        gross_loss=-gain if gain.amount < 0 else _zero_like(gain),
        # s115-20: a gain worked out on an indexed cost base gets no discount at all.
        method=METHOD_OTHER,
        discount_percentage=Decimal('0'),
        indexation_factor=factor,
        gain_category=category,
        pending_reason=reason,
    ), gap)


#: Why a post-cutover acquisition's figure is not final while residency has a gap.
PENDING_UNDECLARED_INDEXATION = (
    'Bought from 1 July 2027, and residency is not declared for every day held, so this figure '
    'is not final. Indexation is for the share of days resident (s960-275(1E)), and the '
    'undeclared days are not counted as resident. Declare residency for every day held to '
    'settle it.'
)

#: The same gap, for the part of a straddling disposal after the cutover.
PENDING_UNDECLARED_SPLIT_INDEXATION = (
    'Residency is not declared for every day held from 1 July 2027, so the part of this sale '
    'after then is not final. Indexation is for the share of days resident (s960-275(1E)), and '
    'the undeclared days are not counted as resident. Fill the gap in the residency history to '
    'settle it.'
)


def _indexation_turns_on_gap(account: 'Account | None', buy: 'Buy', sale_date: date,
                             declared: residency_module.Periods | None) -> bool:
    """Whether an individual's indexation would change with what undeclared days were.

    Never for a hold under 12 months, which is not indexed (s114-10(1)) whatever the residency,
    nor for a taxpayer whose indexation does not depend on it.
    """
    if not indexation_module.held_twelve_months(buy.acquired_for_cgt, sale_date):
        return False
    if discount_module.taxpayer_type_of(account) in (
            TaxpayerType.COMPANY, TaxpayerType.SMSF, TaxpayerType.TRUST):
        return False
    if declared is None:
        declared = residency_module.periods(account)
    # The s960-275(1D) period, which start-up shares may begin at their grant (s112-190).
    testing_from = max(CGT_CUTOVER_DATE, buy.discount_counted_from)
    return residency_module.undeclared_days(account, testing_from, sale_date, declared=declared) > 0


def _split_events(whole: CGTEvent, buy: 'Buy', sale_date: date, instrument: 'Instrument',
                  market_value: Money, indexation_eligible: bool,
                  later: list[indexation_module.Adjustment], fraction: Decimal = Decimal('1'),
                  account: 'Account | None' = None,
                  declared: residency_module.Periods | None = None) -> list[CGTEvent]:
    """The deferred and post-cutover gains from an s112-155 deemed sale at `market_value`.

    Before indexation they sum to the whole gain. The deferred slice keeps the discount,
    apportioned to 30 June 2027; the post-cutover slice is indexed, for the part residency
    leaves (`fraction`), and gets no discount.

    `later` are the cost base adjustments for years after the cutover. They move from the
    deferred slice's cost base to the post-cutover one. The market value is indexed from
    1 July 2027 and each adjustment from its own quarter (`indexed_cost_base`). The factor
    reported is the market value's.
    """
    net_proceeds, plain_cost_base = whole.net_proceeds, whole.cost_base
    whole_adjustments = whole.cost_base_adjustments
    assert (net_proceeds is not None and plain_cost_base is not None
            and whole_adjustments is not None)  # set on every disposal
    later_adjustments = _zero_like(market_value)
    for _year_end, amount in later:
        later_adjustments = later_adjustments + amount
    later_adjustments = _money(later_adjustments)
    deferred_cost_base = plain_cost_base - later_adjustments
    deferred_gain = _money(market_value - deferred_cost_base)

    reacquisition_cost = market_value + later_adjustments
    factor: Decimal | None = NO_INDEXATION
    pending: str | None = None
    indexed_reacquisition_cost = reacquisition_cost
    if indexation_eligible:
        try:
            factor = indexation_module.indexation_factor(
                CGT_CUTOVER_DATE, sale_date, fraction=fraction)
            indexed_reacquisition_cost = _money(cast(Money, indexation_module.indexed_cost_base(
                reacquisition_cost, CGT_CUTOVER_DATE, sale_date, adjustments=later,
                fraction=fraction)))
        except indexation_module.IndexationDataUnavailable as exc:
            factor = None
            pending = str(exc)

    post_gain, post_cost_base = _outcome(
        net_proceeds, indexed_reacquisition_cost, reacquisition_cost)
    post_gain = _money(post_gain)

    # s114-10(9): the deemed reacquisition is disregarded for the 12-month rule, so the
    # deferred slice is measured from the original purchase and both slices are held for
    # more than twelve months if the parcel was.
    deferred_eligible = discount_module.is_discount_eligible(buy.discount_counted_from, sale_date)

    deferred = replace(
        whole,
        slice=SLICE_PRE_CUTOVER,
        sale_date=cutover_module.DEEMED_SALE_DATE,
        net_proceeds=market_value,
        gross_proceeds=market_value,
        sell_brokerage=_zero_like(market_value),
        unit_sale_price=None,
        cost_base_adjustments=whole_adjustments - later_adjustments,
        cost_base=deferred_cost_base,
        capital_gain=deferred_gain,
        gross_gain=deferred_gain if deferred_gain.amount > 0 else _zero_like(deferred_gain),
        gross_loss=-deferred_gain if deferred_gain.amount < 0 else _zero_like(deferred_gain),
        method=METHOD_DISCOUNT if deferred_eligible else METHOD_OTHER,
        # Made on the day of the deemed sale, so residency after it does not reduce the discount.
        discount_percentage=discount_module.discount_percentage(
            buy.discount_counted_from, cutover_module.DEEMED_SALE_DATE, account=account,
            declared=declared, eligibility_date=sale_date),
        gain_category=_gain_category(instrument, deferred=True),
        indexation_factor=NO_INDEXATION,
    )

    post = replace(
        whole,
        slice=SLICE_POST_CUTOVER,
        purchase_date=CGT_CUTOVER_DATE,
        days_held=(sale_date - CGT_CUTOVER_DATE).days,
        unit_buy_price=None,
        buy_consideration=market_value,
        buy_brokerage=_zero_like(market_value),
        option_cost_base=_zero_like(market_value),
        cost_base_adjustments=later_adjustments,
        cost_base=post_cost_base,
        capital_gain=post_gain,
        gross_gain=post_gain if post_gain.amount > 0 else _zero_like(post_gain),
        gross_loss=-post_gain if post_gain.amount < 0 else _zero_like(post_gain),
        # The reacquisition is on the cutover, so the asset is a post-cutover asset and
        # s115-100(aa) and (f) leave it no discount whether or not indexation was available.
        method=METHOD_OTHER,
        discount_percentage=Decimal('0'),
        indexation_factor=factor,
        gain_category=_gain_category(instrument),
        pending_reason=pending,
    )

    return [deferred, post]


def _zero_like(money: Money) -> Money:
    return Money(Decimal('0'), money.currency)


def share_of_parcel(parcel: 'Parcel', quantity: Decimal) -> Decimal:
    """`quantity` as a fraction of the parcel's quantity; zero for an empty parcel."""
    parcel_quantity = parcel.parcel_quantity
    if not parcel_quantity:
        return Decimal('0')
    return quantity / parcel_quantity


def _attribution_events(statement: 'AttributionStatement', account: 'Account | None' = None,
                        declared: residency_module.Periods | None = None) -> list[CGTEvent]:
    """Events for one trust statement: up to one discounted and one other-method gain.

    Discounted gains are grossed up (doubled), because the trust reports them halved and the
    member applies their own discount after losses.
    """
    events: list[CGTEvent] = []
    if statement_currency_problem(statement, account) is not None:
        return events  # Left out, and the schedule says why: no rate is guessed.
    event_date = statement.financial_year_end_date
    instrument = statement.instrument
    fiscal_year = statement.fiscal_year
    # The statement's own currency, which is the portfolio's: checked above.
    currency = str((account or statement.account).currency)
    zero = Money(Decimal('0'), currency)

    common: dict[str, Any] = dict(
        source=SOURCE_ATTRIBUTION,
        event_date=event_date,
        fiscal_year=fiscal_year.name if fiscal_year else None,
        instrument=instrument.name,
        asset_category=classification.asset_category(instrument),
        asset_category_confirmed=bool(instrument.is_classified),
        sell_allocation_id=None,
        parcel_id=None,
        buy_id=None,
        sell_id=None,
        legacy_buy_id=None,
        legacy_sell_id=statement.legacy_id,
        # A trust's own holding period governs its gain, and the member never held the
        # underlying asset, so none of these mean anything here.
        purchase_date=None,
        sale_date=None,
        quantity=None,
        days_held=None,
        unit_buy_price=None,
        buy_consideration=None,
        buy_brokerage=None,
        option_cost_base=None,
        cost_base_adjustments=None,
        cost_base=None,
        unit_sale_price=None,
        gross_proceeds=None,
        sell_brokerage=None,
        net_proceeds=None,
        regime=_regime_for(event_date),
        source_reconciles=statement.reconciles,
        residency_status=residency_module.status_on(account, event_date, declared=declared),
        discount_basis=residency_module.basis(account, declared=declared),
    )

    def attributed(amount: Money, status: str, method: str, discount_percentage: Decimal) -> None:
        disregarded, reason = tap_module.disregard_attribution(
            account, status, event_date, declared=declared,
            mit_withheld=statement.gain_subject_to_mit_withholding)
        events.append(CGTEvent(
            **common,
            capital_gain=amount,
            gross_gain=amount,
            gross_loss=zero,
            method=method,
            discount_percentage=discount_percentage,
            tap_status=status,
            is_disregarded=disregarded,
            disregard_reason=reason,
        ))

    # The TAP and NTAP parts are separate events, because the statement states each and a
    # foreign resident member disregards only the NTAP part (s855-40(2)). As one event, the
    # NTAP part of a mixed statement was taxed with the TAP part.
    for status, component in ((TAP, 'DISCOUNTED_TAP'), (NTAP, 'DISCOUNTED_NTAP')):
        discounted = statement.component_total(component)
        if discounted:
            attributed(
                _money(Money(discounted * 2, currency)), status, METHOD_DISCOUNT,
                # The member applies their own discount percentage, not the trust's. For a
                # foreign resident member that is an apportioned one, and the trust has no
                # way of knowing it -- which is exactly why the statement's figure is grossed
                # up first rather than carried through.
                _attributed_discount_percentage(account, declared))

    for status, component in ((TAP, 'OTHER_TAP'), (NTAP, 'OTHER_NTAP')):
        other = statement.component_total(component)
        if other:
            attributed(
                _money(Money(other, currency)), status, METHOD_OTHER,
                Decimal('0'))

    return events


def statement_currency_problem(statement: 'AttributionStatement', account: 'Account | None' = None) -> str | None:
    """Why a statement's gains cannot be counted in the portfolio's currency, or None.

    Australian trusts state amounts in AUD. A statement entered in another currency, or in
    several, is left out of the gains rather than converted at a rate the law does not fix.
    """
    wanted = str((account or statement.account).currency)
    currencies = sorted({str(code) for code in statement.components.filter(is_active=True).values_list(
        'amount_currency', flat=True)})
    if len(currencies) > 1:
        return f'its lines are in {", ".join(currencies)}'
    if currencies and currencies[0] != wanted:
        return f'its lines are in {currencies[0]}, not {wanted}'
    return None


def _attributed_discount_percentage(account: 'Account | None', declared: residency_module.Periods | None) -> Decimal:
    """The taxpayer type's flat discount rate, not apportioned for residency.

    s115-110 apportions over a period the statement does not disclose. That matters for a foreign
    resident's TAP gains (NTAP ones are disregarded, s855-40(2)) and for anyone who has lived
    abroad. From 1 July 2027 only some of these keep a discount (s115-115(1A)), a gain the trust
    deferred from 30 June 2027 among them, and the statement does not say which. The schedule
    warns a foreign or temporary resident.
    """
    return discount_module.base_rate(account)


def attribution_events(account: 'Account', fiscal_year: 'FiscalYear | str | None' = None) -> list[CGTEvent]:
    """Capital gains attributed to this account by managed investment trusts."""
    from share_dinkum_app.models import AttributionStatement

    wanted = getattr(fiscal_year, 'name', fiscal_year)

    declared = residency_module.periods(account)

    events: list[CGTEvent] = []
    statements = (
        AttributionStatement.objects.filter(account=account, is_active=True)
        .select_related('instrument', 'instrument__market')
        .order_by('financial_year_end_date', 'id')
    )
    for statement in statements:
        for event in _attribution_events(statement, account=account, declared=declared):
            if wanted is not None and event.fiscal_year != wanted:
                continue
            events.append(event)
    return events


def years_with_events(account: 'Account') -> list['FiscalYear']:
    """Every fiscal year with a sale or a trust's annual statement, oldest first.

    A statement counts on its own: a year whose only gains a trust attributed is still a year
    with capital gains to report, and to snapshot.
    """
    from share_dinkum_app.models import AttributionStatement, Sell

    sells = Sell.objects.filter(account=account, is_active=True)
    records: list[Sell | AttributionStatement] = [
        *sells.filter(exercise__isnull=True),
        *AttributionStatement.objects.filter(account=account, is_active=True),
    ]
    if models_2027_regime(account):
        # Options exercised make a capital gain only from the 2027 cutover, and then not always
        # (`_exercise_events`), so such a sale counts only if it gives one.
        declared = residency_module.periods(account)
        for sell in sells.filter(exercise__isnull=False, date__gte=CGT_CUTOVER_DATE):
            if any(_events_from_allocation(allocation, account=account, declared=declared)
                   for allocation in sell.sale_allocation.filter(is_active=True)):
                records.append(sell)
    years = {record.fiscal_year for record in records if record.fiscal_year}
    return sorted(years, key=lambda year: year.start_year)


def all_events(account: 'Account', fiscal_year: 'FiscalYear | str | None' = None) -> list[CGTEvent]:
    """Every capital gains event for an account, from whatever source, oldest first."""
    events = disposal_events(account, fiscal_year=fiscal_year)
    events += attribution_events(account, fiscal_year=fiscal_year)
    return sorted(events, key=lambda event: (event.event_date, event.source, event.instrument))


def disposal_events(account: 'Account', fiscal_year: 'FiscalYear | str | None' = None) -> list[CGTEvent]:
    """Every disposal event for an account, oldest sale first.

    `fiscal_year` (a FiscalYear or its name) narrows the result to that year.
    """
    from share_dinkum_app.models import Sell

    wanted = getattr(fiscal_year, 'name', fiscal_year)

    declared = residency_module.periods(account)

    events: list[CGTEvent] = []
    sells = (
        Sell.objects.filter(account=account, is_active=True)
        .select_related('instrument')
        .order_by('date', 'id')
    )
    for sell in sells:
        allocations = (
            sell.sale_allocation.filter(is_active=True)
            .select_related('parcel', 'parcel__buy', 'sell', 'calculated_fiscal_year')
        )
        for allocation in allocations:
            for event in _events_from_allocation(
                    allocation, account=account, declared=declared):
                if wanted is not None and event.fiscal_year != wanted:
                    continue
                events.append(event)
    return events


def unrealised_events(account: 'Account', as_at: date | None = None) -> list[CGTEvent]:
    """Every parcel still held, as if sold on `as_at` (default today).

    Proceeds are the latest stored price with no brokerage, converted at the stored rate. The
    characterisation is a disposal's on `as_at`, including the 2027 split and indexation, so a
    parcel can give two rows. A row with no price or rate has no money figures and says why in
    `pending_reason`. Not part of `all_events`: nothing here is reported.
    """
    from share_dinkum_app.models import Parcel

    # Today, not `clock.reporting_date()`. The holding and the price are today's, so a sale on any
    # other day mixes two dates: one in the past would want that day's holding and prices, and one
    # in the future has no price, and no CPI to index with. Neither answers a question a return
    # asks. When the discount arrives is a column of its own (`discount_eligible_from`). Tests pass
    # `as_at` instead.
    as_at = as_at or date.today()
    declared = residency_module.periods(account)
    fiscal_year, _ = account.fiscal_year_type.classify_date(input_date=as_at)
    convert = _current_rate_converter(account)

    events: list[CGTEvent] = []
    parcels = (
        Parcel.objects.filter(account=account, is_active=True, buy__date__lte=as_at)
        .select_related('buy', 'buy__instrument')
        .order_by('buy__instrument__name', 'buy__date', 'id')
    )
    for parcel in parcels:
        quantity = parcel.remaining_quantity
        if quantity <= 0:
            continue
        events += _unrealised_events_of(
            parcel, quantity, as_at, fiscal_year.name, convert, account=account, declared=declared)
    return events


def _current_rate_converter(account: 'Account') -> Converter:
    """A function taking Money to the account currency at the stored current rate, or None if none.

    Read as stored, never fetched, like the price it converts: refreshing is the price refresh's job,
    so building a report does not go to the network.
    """
    from share_dinkum_app.models import CurrentExchangeRate

    account_currency = str(account.currency)
    rates: dict[str, 'CurrentExchangeRate | None'] = {}

    def convert(money: Money) -> Money | None:
        currency = str(money.currency)
        if currency == account_currency:
            return money
        if currency not in rates:
            rates[currency] = CurrentExchangeRate.objects.filter(
                account=account, convert_from=currency, convert_to=account_currency).first()
        rate = rates[currency]
        return rate.apply(money) if rate else None

    return convert


def _unrealised_events_of(parcel: 'Parcel', quantity: Decimal, as_at: date, fiscal_year: str | None,
                          convert: Converter, account: 'Account',
                          declared: residency_module.Periods | None = None) -> list[CGTEvent]:
    """One open parcel, as if `quantity` of it were sold on `as_at`: one row, or two if split at
    the 2027 cutover as a real sale would be. See `unrealised_events`.
    """
    buy = parcel.buy
    instrument = buy.instrument
    share = share_of_parcel(parcel, quantity)
    cost_base = _money(parcel.total_cost_base * share)

    pending: list[str] = []
    unit_sale_price: Money | None = None
    proceeds: Money | None = None
    if instrument.current_unit_price is None:
        pending.append(PENDING_NO_PRICE.format(instrument=instrument.name))
    else:
        unit_sale_price = convert(Money(instrument.current_unit_price, instrument.currency))
        if unit_sale_price is None:
            pending.append(PENDING_NO_RATE.format(
                currency=instrument.currency, account_currency=account.currency))
        else:
            proceeds = _money(unit_sale_price * quantity)
            unit_sale_price = _money(unit_sale_price, UNIT_PLACES)

    capital_gain = gross_gain = gross_loss = None
    if proceeds is not None:
        capital_gain = proceeds - cost_base
        zero = _zero_like(capital_gain)
        gross_gain = capital_gain if capital_gain.amount > 0 else zero
        gross_loss = -capital_gain if capital_gain.amount < 0 else zero

    acquired, discount_from = buy.acquired_for_cgt, buy.discount_counted_from
    tap_status = tap_module.parcel_tap_status(account, instrument, acquired, as_at, declared=declared)
    is_disregarded, disregard_reason = tap_module.disregard(account, tap_status, as_at, declared=declared)
    if _within_ess_30_days(buy, as_at):
        is_disregarded, disregard_reason = True, REASON_ESS_30_DAYS

    whole = CGTEvent(
        source=SOURCE_UNREALISED,
        event_date=as_at,
        fiscal_year=fiscal_year,
        instrument=instrument.name,
        asset_category=classification.asset_category(instrument),
        asset_category_confirmed=bool(instrument.is_classified),

        sell_allocation_id=None,
        parcel_id=parcel.id,
        buy_id=buy.id,
        sell_id=None,
        legacy_buy_id=buy.legacy_id,
        legacy_sell_id=None,

        purchase_date=discount_from,
        sale_date=as_at,
        quantity=quantity,
        days_held=(as_at - discount_from).days,

        unit_buy_price=_money(parcel.adjusted_buy_price, UNIT_PLACES),
        buy_consideration=_money(parcel.adjusted_buy_price * quantity),
        buy_brokerage=_money(parcel.adjusted_unit_brokerage * quantity),
        option_cost_base=_money(parcel.adjusted_unit_option_cost_base * quantity),
        cost_base_adjustments=_money(parcel.total_adjustments * share),
        cost_base=cost_base,

        unit_sale_price=unit_sale_price,
        gross_proceeds=proceeds,
        sell_brokerage=None if proceeds is None else _zero_like(proceeds),
        net_proceeds=proceeds,

        capital_gain=capital_gain,
        gross_gain=gross_gain,
        gross_loss=gross_loss,

        method=METHOD_DISCOUNT if discount_module.is_discount_eligible(discount_from, as_at) else METHOD_OTHER,
        discount_percentage=discount_module.discount_percentage(
            discount_from, as_at, account=account, declared=declared),
        regime=_regime_for(as_at),
        tap_status=tap_status,
        residency_status=residency_module.status_on(account, as_at, declared=declared),
        is_disregarded=is_disregarded,
        disregard_reason=disregard_reason,
        discount_basis=residency_module.basis(account, declared=declared),
        tap_override_suppressed_deeming=tap_module.override_suppresses_deeming(
            account, instrument, acquired, as_at, declared=declared),
        pending_reason=' '.join(pending) or None,
    )

    # The same gates as a real sale. With no value there is nothing to split or index, and the
    # row already says why.
    if (proceeds is None or as_at < CGT_CUTOVER_DATE or not models_2027_regime(account)
            or disregard_reason == REASON_ESS_30_DAYS):
        events = [whole]
    else:
        events = _apply_cutover(
            whole, parcel, quantity, as_at, instrument, account=account, declared=declared)
    returned = _pending_return(account, buy, instrument, as_at, declared=declared)
    return [_with_pending(event, returned) for event in events]


def discount_eligible_from(event: CGTEvent, account: 'Account | None' = None,
                           declared: residency_module.Periods | None = None) -> date | None:
    """The first sale date on which `event`'s gain gets the CGT discount, or None if it cannot.

    The day after the purchase's 12-month anniversary. None for a post-cutover slice or an
    indexed gain, which get no discount however long they are held (s115-20, s115-100).

    With `account` modelling the 2027 regime, it is None too for any other whole gain made from
    1 July 2027 that gets no discount (`_discount_ends`). A deferred slice keeps its date.
    """
    if event.purchase_date is None or event.slice == SLICE_POST_CUTOVER or event.indexation_factor is not None:
        return None
    if (account is not None and event.slice == SLICE_WHOLE and event.regime == REGIME_POST_CUTOVER
            and models_2027_regime(account) and _discount_ends(account, event.purchase_date, declared)):
        return None
    return discount_module.twelve_month_anniversary(event.purchase_date) + timedelta(days=1)
