"""Division 114 and Subdivision 960-M: indexing a cost base to CPI from 1 July 2027.

Where available, indexation is mandatory (s110-36(1A)) and removes the discount (s115-20).

* s114-10(1): only an asset acquired at least 12 months before the event is indexed. A shorter
  hold gets neither indexation nor a discount, so the full gain is taxed.
* s960-275(1D), (1E): an individual who was a foreign or temporary resident on some days from
  the later of 1 July 2027 and acquisition to the sale keeps the share of the indexation that
  the resident days are of all of them. Earlier residency is irrelevant. A trust is not
  apportioned.
* s960-275(1B): indexed only from the quarter starting 1 July 2027.
* s114-15: a cost base adjustment is indexed from the quarter it is made, not with the rest
  of the cost base (`CGT_INDEX_COST_BASE_INCREASES` says whether an increase is indexed).
* The s114-30 asset test is not checked.

A missing CPI quarter raises `IndexationDataUnavailable` rather than guessing.
"""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import TYPE_CHECKING, Any, overload

from share_dinkum_app.choices import TaxpayerType
from share_dinkum_app.cgt import discount, residency
from share_dinkum_app.constants import (
    CGT_CUTOVER_DATE,
    CGT_INDEXATION_FIRST_QUARTER,
    CGT_INDEXATION_FLAT_RATE,
    CGT_INDEXATION_METHOD,
)
from share_dinkum_app import constants

if TYPE_CHECKING:
    from share_dinkum_app.models import Account

#: s960-275: the factor is worked out to three decimal places, rounding up at five.
_FACTOR_PRECISION = Decimal('0.001')

#: The minimum factor, so deflation never shrinks a cost base (s960-275(4)).
_NO_INDEXATION = Decimal('1.000')

#: All of the indexation: nothing apportioned away for residency.
_WHOLE = Decimal('1')


class IndexationDataUnavailable(Exception):
    """A CPI quarter needed for indexation is missing. Reports mark the row pending."""


@overload
def quarter_start(day: date) -> date: ...
@overload
def quarter_start(day: None) -> None: ...
def quarter_start(day: date | None) -> date | None:
    """The first day of the CPI quarter containing `day`."""
    if day is None:
        return None
    return day.replace(month=((day.month - 1) // 3) * 3 + 1, day=1)


def index_number(day: date) -> Decimal:
    """The CPI index number for the quarter containing `day`.

    Raises `IndexationDataUnavailable` where that quarter has not been loaded.
    """
    from share_dinkum_app.models import CPIIndex

    start = quarter_start(day)
    entry = CPIIndex.objects.filter(quarter_start_date=start).first()
    if entry is None:
        raise IndexationDataUnavailable(
            f'No CPI index number for the quarter starting {start.isoformat()}. Load it with '
            f'"manage.py load_cpi" before indexing a cost base. Guessing at it would change '
            f'a figure on a tax return.'
        )
    return entry.index_number


def held_twelve_months(acquisition_date: date | None, event_date: date | None) -> bool:
    """The s114-10(1) test: acquired at least 12 months before the event.

    The same wording as s115-25(1), so it is read the same way: a calendar comparison, with a
    sale on the 12-month anniversary itself not qualifying. That is the conservative reading,
    since it leaves the gain unindexed, and it is not confirmed against the text of s114-10(1).
    Callers pass the original acquisition date: the deemed reacquisition at the cutover is
    disregarded (s114-10(9)).
    """
    return discount.is_discount_eligible(acquisition_date, event_date)


def is_indexation_eligible(account: 'Account | None', acquisition_date: date | None, event_date: date | None,
                           declared: residency.Periods | None = None,
                           testing_from: date | None = None) -> bool:
    """Whether a cost base is indexed at all: held 12 months (s114-10(1)), with some of the
    indexation kept for residency (`resident_fraction`).

    Residency is counted from `testing_from` if given: start-up shares are taken to be acquired
    with their options (s112-190), but not for the 12 months.
    """
    return (held_twelve_months(acquisition_date, event_date)
            and resident_fraction(account, testing_from or acquisition_date, event_date,
                                  declared=declared) > 0)


def resident_fraction(account: 'Account | None', acquisition_date: date | None, event_date: date | None,
                      declared: residency.Periods | None = None) -> Decimal:
    """s960-275(1D), (1E): the part of the indexation that applies, from 0 to 1.

    An individual keeps the share of the days from the later of 1 July 2027 and acquisition to
    the event on which they were an Australian resident, not temporary. Undeclared days are not
    counted as resident, as for the discount. A trust is not apportioned; a company or super
    fund is not indexed (s110-36(1A)). Nil before the cutover or with no residency declared. It
    does not test the holding period, which `held_twelve_months` does.
    """
    nothing = Decimal('0')
    if event_date is None or event_date < CGT_CUTOVER_DATE:
        return nothing

    taxpayer_type = discount.taxpayer_type_of(account)
    if taxpayer_type in (TaxpayerType.COMPANY, TaxpayerType.SMSF):
        # A company never had the discount indexation replaces, and a complying super fund
        # keeps its third (s115-100(b), unamended).
        return nothing
    if taxpayer_type == TaxpayerType.TRUST:
        # s960-275(1D) is about the capital gain of an individual.
        return _WHOLE

    if declared is None:
        declared = residency.periods(account)
    if not declared:
        # Indexation is not granted on an assumption: it would inflate a cost base.
        return nothing

    start = max(CGT_CUTOVER_DATE, acquisition_date or CGT_CUTOVER_DATE)
    if start > event_date:
        return nothing

    resident = residency.resident_days(account, start, event_date, declared=declared)
    return Decimal(resident) / Decimal((event_date - start).days + 1)


def indexation_factor(acquisition_date: date | None, event_date: date | None, method: str | None = None,
                      fraction: Decimal = _WHOLE) -> Decimal:
    """The cost base growth factor from acquisition (no earlier than 1 July 2027) to the event.

    CPI ratio, or a flat annual rate if `method` is FLAT_RATE. Rounded to three places and
    never below 1. A `fraction` below 1 keeps that part of the increase (`resident_fraction`,
    s960-275(1E)), rounded again (s960-275(5)).
    """
    method = method or CGT_INDEXATION_METHOD

    from_date = max(acquisition_date or CGT_INDEXATION_FIRST_QUARTER,
                    CGT_INDEXATION_FIRST_QUARTER)
    if event_date is None or event_date < from_date:
        return _NO_INDEXATION

    if method == 'FLAT_RATE':
        years = Decimal((event_date - from_date).days) / Decimal('365.25')
        factor = (Decimal('1') + Decimal(str(CGT_INDEXATION_FLAT_RATE))) ** years
    else:
        start = index_number(from_date)
        end = index_number(event_date)
        if not start:
            raise IndexationDataUnavailable(
                f'The CPI index number for the quarter starting '
                f'{quarter_start(from_date).isoformat()} is zero, so no factor can be '
                f'derived from it.')
        factor = Decimal(end) / Decimal(start)

    factor = max(Decimal(factor).quantize(_FACTOR_PRECISION, rounding=ROUND_HALF_UP), _NO_INDEXATION)
    if fraction >= _WHOLE:
        return factor
    apportioned = _WHOLE + (factor - _WHOLE) * fraction
    return apportioned.quantize(_FACTOR_PRECISION, rounding=ROUND_HALF_UP)


#: A cost base adjustment: the end of the income year it is for, and the signed amount.
Adjustment = tuple[date, Any]


def adjustment_made_on(year_end: date, event_date: date) -> date:
    """When s104-107B(4) makes an adjustment: just before the income year ends, or just
    before the sale if the sale is in that year."""
    return min(year_end, event_date)


def indexed_adjustment(amount: Any, year_end: date, event_date: date, method: str | None = None,
                       fraction: Decimal = _WHOLE) -> Any:
    """`amount` indexed from the quarter the adjustment is made to the event.

    A decrease is indexed as a negative amount, so it takes off only the indexation from its
    own quarter on (s114-15(3)). An increase is indexed the same way (s114-15(2)) unless
    `CGT_INDEX_COST_BASE_INCREASES` is off, when it stays at face value.
    """
    if getattr(amount, 'amount', amount) > 0 and not constants.CGT_INDEX_COST_BASE_INCREASES:
        return amount
    factor = indexation_factor(
        adjustment_made_on(year_end, event_date), event_date, method=method, fraction=fraction)
    return amount * factor


def indexed_cost_base(cost_base: Any, acquisition_date: date | None, event_date: date,
                      adjustments: Sequence[Adjustment] = (), method: str | None = None,
                      incurred: Sequence[Adjustment] = (), fraction: Decimal = _WHOLE) -> Any:
    """`cost_base` indexed to the event, each adjustment in it from its own quarter.

    The rest of the cost base is indexed from acquisition. `adjustments` are the ones
    included in `cost_base`. s960-275 indexes each element from when it was incurred, but
    a parcel's other elements are incurred at acquisition, except what the options exercised
    into shares cost: each of `incurred`, (day paid, amount), is indexed from its day
    (s114-15(5)). `fraction` is the asset's, and applies to every factor.
    """
    if cost_base is None:
        return cost_base
    rest = cost_base
    for _day, amount in [*adjustments, *incurred]:
        rest = rest - amount
    indexed = rest * indexation_factor(acquisition_date, event_date, method=method, fraction=fraction)
    for year_end, amount in adjustments:
        indexed = indexed + indexed_adjustment(
            amount, year_end, event_date, method=method, fraction=fraction)
    for day, amount in incurred:
        indexed = indexed + amount * indexation_factor(
            day, event_date, method=method, fraction=fraction)
    return indexed
