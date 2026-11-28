"""Subdivision 112-E: the deemed sale and reacquisition on 1 July 2027.

s112-155(2) deems an asset held across the cutover sold on 30 June 2027 and reacquired on
1 July 2027 at market value; the gain is deferred to the actual sale (s112-160).

* The deferred gain is its own s102-6 category and absorbs losses first (s102-5 Step 1(a)).
* The reacquisition resets the date for indexation (s960-275(1B)) but not for the 12-month
  rule (s114-10(9)).
* Market value or the statutory apportionment is chosen at lodgment for the year of sale
  (s103-25, s112-155(4)).

s112-155(1)(d), as replaced by Schedule 4 of Treasury Laws Amendment (Tax Reform No. 3) 2026:
an individual gets the deemed sale if they were an Australian resident, not temporary, at any
time while holding the asset. A trust needs no residency (s112-165). Where s115-105 applies to
the holder, the discount is apportioned on the deferred gain and nil from the cutover
(s115-115(1A)).
"""

from datetime import date, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from djmoney.money import Money

from share_dinkum_app.choices import TaxpayerType, ValuationPurpose, ValuationSource
from share_dinkum_app.cgt import discount as discount_module, residency
from share_dinkum_app.constants import CGT_CUTOVER_DATE

if TYPE_CHECKING:
    from share_dinkum_app.models import Account, Instrument, Parcel

#: s112-155(2): deemed sale on 30 June 2027, reacquisition on 1 July 2027, at one valuation.
DEEMED_SALE_DATE = CGT_CUTOVER_DATE - timedelta(days=1)
DEEMED_REACQUISITION_DATE = CGT_CUTOVER_DATE

PURPOSE_CUTOVER = ValuationPurpose.CUTOVER_2027
PURPOSE_DEPARTURE = ValuationPurpose.DEPARTURE
PURPOSE_ARRIVAL = ValuationPurpose.ARRIVAL

#: Reasons a straddling disposal was not split.
PENDING_NO_VALUATION = (
    'No market value recorded for {instrument} on {day}, so the gain cannot be split across '
    'the cutover. Record one, or run "manage.py capture_cutover_valuations".'
)
PENDING_UNDECLARED_RESIDENCY = (
    'Residency has not been declared, and s112-155(1)(d) turns on it. Until it is, this is '
    'reported under the pre-cutover rules.'
)
PENDING_UNDECLARED_OWNERSHIP = (
    'No day this was held is declared as Australian residency, but some days are not declared '
    'at all, and s112-155(1)(d) turns on them. Until the gap in the residency history is '
    'filled, this is not split at 1 July 2027.'
)


def deemed_sale_applies(account: 'Account | None', acquisition_date: date | None, event_date: date | None,
                        declared: residency.Periods | None = None,
                        testing_from: date | None = None) -> tuple[bool, str | None]:
    """Return `(applies, reason)`: whether s112-155, or s112-165 for a trust, splits this disposal.

    An individual must have been an Australian resident, not temporary, at some time while
    holding the asset (s112-155(1)(d)), counted from `testing_from` if given: start-up shares
    are taken to be acquired with their options (s112-190). A trust needs no residency
    (s112-165). Never for a company or super fund, or a holding wholly on one side of the
    cutover. `reason` is given where residency still to be declared could change the answer.
    """
    if acquisition_date is None or event_date is None:
        return False, None
    if acquisition_date >= CGT_CUTOVER_DATE or event_date < CGT_CUTOVER_DATE:
        # Wholly on one side of the cutover, so there is nothing to split.
        return False, None

    taxpayer_type = discount_module.taxpayer_type_of(account)
    if taxpayer_type == TaxpayerType.TRUST:
        return True, None

    if declared is None:
        declared = residency.periods(account)
    if not declared:
        return False, PENDING_UNDECLARED_RESIDENCY

    if taxpayer_type in (TaxpayerType.COMPANY, TaxpayerType.SMSF):
        # s112-155 is for individuals and works by preserving a discount entitlement. An
        # entity that never had the 50% discount has nothing to preserve.
        return False, None

    counts = residency.days_by_status(
        account, testing_from or acquisition_date, event_date, declared=declared)
    if counts.get(residency.RESIDENT, 0):
        return True, None
    if counts.get(None, 0):
        return False, PENDING_UNDECLARED_OWNERSHIP
    return False, None


def deemed_reset_dates(account: 'Account | None', declared: residency.Periods | None = None) -> list[tuple[date, str]]:
    """Dates this account's holdings are deemed sold and reacquired, as `(date, purpose)`,
    oldest first.

    * 1 July 2027 (s112-155).
    * Each departure without an s104-165(2) election (s104-165).
    * Each return to Australian residency (s855-45).
    """
    if declared is None:
        declared = residency.periods(account)

    dates: list[tuple[date, str]] = [(CGT_CUTOVER_DATE, PURPOSE_CUTOVER)]

    previous = None
    for period in declared:
        if previous is not None:
            leaving = previous.status == residency.RESIDENT and period.status != residency.RESIDENT
            arriving = previous.status != residency.RESIDENT and period.status == residency.RESIDENT
            if leaving and not period.i1_election_made:
                # The choice was not made, so CGT event I1 happened and was taxable then.
                dates.append((period.start_date, PURPOSE_DEPARTURE))
            elif arriving:
                dates.append((period.start_date, PURPOSE_ARRIVAL))
        previous = period

    return sorted(set(dates))


def unit_value_at(instrument: 'Instrument', day: date, purpose: str = PURPOSE_CUTOVER,
                  prefer_recorded: bool = True) -> tuple[Any, str | None]:
    """Return `(unit value, source)` on `day`, or `(None, None)`.

    A recorded valuation (for `purpose` first, then any) beats that day's closing price.
    `prefer_recorded=False` uses the closing price only, for callers replacing a valuation.
    """
    from share_dinkum_app.models import InstrumentPriceHistory, InstrumentValuation

    if prefer_recorded:
        recorded = InstrumentValuation.objects.filter(
            instrument=instrument, valuation_date=day, is_active=True)
        # A valuation taken for this purpose first, then one taken for any other: a value
        # sourced for a departure is still the best answer for what a unit was worth that
        # day, even if it was not recorded with the cutover in mind.
        valuation = (recorded.filter(purpose=purpose).first() or recorded.first())
        if valuation is not None:
            return valuation.unit_value, valuation.source

    close = (
        InstrumentPriceHistory.objects
        .filter(instrument=instrument, date=day)
        .first()
    )
    if close is not None and close.close is not None:
        # Price history is a bare decimal quoted in the instrument's own currency, unlike a
        # recorded valuation which carries its currency with it.
        return Money(close.close, instrument.currency), ValuationSource.PRICE_HISTORY

    return None, None


def scale_for_splits(parcel: 'Parcel', day: date) -> Decimal:
    """The combined ratio of the instrument's share splits after `day`.

    Divide a per-unit value from `day` by this to get a value per current unit.
    """
    from share_dinkum_app.models import ShareSplit

    multiplier = Decimal('1')
    splits = ShareSplit.objects.filter(
        account=parcel.account, instrument=parcel.buy.instrument,
        date__gt=day, is_active=True)
    if parcel.sale_date is not None:
        # A split after the sale never reached the parcel, so its units are still as sold.
        splits = splits.filter(date__lte=parcel.sale_date)
    for split in splits:
        if split.quantity_before:
            multiplier *= Decimal(split.quantity_after) / Decimal(split.quantity_before)
    return multiplier
