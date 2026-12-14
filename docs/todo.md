### TODO

Known gaps and work not yet done. What has been fixed is in `CHANGELOG.md`.

#### Waiting on advice

- **Are shares from start-up options split at 1 July 2027 from the grant?** s112-190 applies to
  all of s112-155(1), so the ownership period in (1)(c) may start with the options. The app uses
  the grant only for the residency tests (`cgt/cutover.py`, `deemed_sale_applies`), and how a
  split would fit with the options' own deemed sale is unclear. Check the Explanatory
  Memorandum of the Bill as introduced and passed.
- **Does the sale day count in the s112-155(1)(d) and s960-275(1D) periods?** They end "just
  before" the CGT event. The app counts the day, so someone resident only from the sale date is
  treated as resident while holding.
- **Is an AMIT cost base increase indexed?** It depends on whether s114-15(2) reaches an
  increase to the total cost base. The app indexes it from the quarter it is made; set
  `CGT_INDEX_COST_BASE_INCREASES = False` in `constants.py` to add it at face value instead.
  Decreases are indexed either way (s114-15(3)).

#### Tax figures

- **The market value cost base on becoming a resident is not worked out** (s855-45, and s768-955
  after temporary residency). Sales of what was held then, and not taxable Australian property,
  are marked not final (`PENDING_RETURNED`). Modelling it moves the acquisition date for the cost
  base, the discount, the 12-month rule, indexation and the 2027 split. Valuations for the day can
  be recorded, but nothing reads them.
- **Not implemented, and not flagged on the schedule:** CGT event I1 on departure without an
  s104-165(2) election, and the pre-CGT exemption. A departure's valuations can be recorded, but
  nothing reads them.
- **A trust's discounted gain is not apportioned for time abroad** (s115-110), since a statement
  does not give the period. It keeps the whole discount. The schedule warns only a foreign or
  temporary resident, and only from 1 July 2027, so someone since returned is not told.
- **Trust gains have no loss-order category from 1 July 2027**, so they absorb losses after
  every categorised gain (`cgt/events.py`, `_attribution_events`). The Bill as passed gives one (a
  gain the trust deferred from 30 June 2027 is a deferred gain, s102-6(5)), but a statement's
  components do not say which part that is.
- **MIN_CGT and MAX_CGT ignore indexation from 1 July 2027.** They rank parcels by the gain after
  the discount rule alone (`cgt/discount.py`, `apply_discount`), but the discount is gone for
  growth after 30 June 2027. A parcel held over 12 months still ranks as half its gain, so the
  strategy can take the wrong one.
- **Two super fund rules for the Tax Reform No. 3 changes are not implemented:** choosing the
  order capital losses are applied in (s102-35), and a complying fund's capital loss against gains
  attributed to it by a trust (s295-500, whose method is set by legislative instrument).

#### Reports

- **The income report (`income.py`) does not cover:**
  - interest (item 10), since no model records it;
  - a statement's own TFN withholding line, since it has no component. 13R is taken from
    distribution withholding instead, in the year paid, so a July payment's credit lands a year
    after the income it belongs to;
  - apportioning a statement for a mid-year residency change (it is flagged);
  - the LIC capital gain deduction (shown for reference, not computed);
  - layouts other than an individual's return.
- The all-years schedule (`build(account, None)`) counts a recorded carry-forward twice: as a
  prior-year loss, and again through its own year's events. Nothing calls it with `None` yet.

#### Source documents

- **Loading extracted events is not built** (`documents/`). When it is, round each per-unit figure
  to its field's decimal places before writing the import template, or the loader refuses the row.
  A rate printed in cents to 5 or 6 places, as NDQ's distribution advices do (`90.122396 cents`),
  comes out to 7 or 8 places in dollars, and the per-share fields hold 6. Rounding to 6 costs under
  half a cent per 10,000 units.

#### Robustness

- Loading an old export into a live portfolio merges rather than replaces, reactivating
  parcels deactivated since. Rows with an `id` do not fall back to their natural key, so an
  export only loads into an empty database or its own portfolio.
- Deleting a FiscalYear leaves `calculated_fiscal_year` null on the rows that pointed at it.
- `refetch_price_history` names only the holdings the provider returned nothing for. One it has
  only part of the history for keeps its older prices adjusted, and is not named.

#### Tests

- Parallel runs (`--parallel auto`) crash with `cannot pickle 'traceback' object`: some test
  errors in a way the parallel runner cannot report. Serial runs pass.
- Not covered: franking credit totals, `FLAT_RATE` indexation and partnership taxpayers.

#### Cleanup

- Phase 3 step 6 of the holdings refactor: delete the creation signals, `_creation_handled` logic,
  `STRUCTURAL_FIELDS` for buys, most of `chronology_problem`, the repair helpers and `_save_lock`,
  once the replay writer has been in use for a while. `HOLDINGS_WRITER=signals` goes with them.

#### Refactoring

- `dashboard.py: prepare_dashboard_context` is 424 lines. Split it into one builder per dashboard
  section, each returning its own context dict.
- `models.py` is 3,100 lines and holds price and exchange-rate fetching (`update_price_history`,
  `update_exchange_rate_history`). Move the fetching into a service module.
- `excelinterface.py: add_table` (171 lines) and `loading.py` (`prepare_table`, `load_rows`, about
  90 lines each) do several jobs. Separate reading, validating and writing into smaller steps.
- `signals.py` has 24 receivers, and much of the business logic runs inside them. Finish moving the
  holdings work to explicit calls (`HOLDINGS_WRITER`) rather than adding more receivers.
- Long CGT and income functions: `cgt/schedule.py: _warnings` (161 lines), `income.py: build`
  (129), and `cgt/events.py` helpers of about 90 lines each. Refactor only with `FiguresDumpTests`
  in place, and leave the tax rules unchanged.
- `tests.py` is 11,700 lines in one file. Split it by module (cgt, holdings, loading, documents,
  dashboard).
- 28 broad `except Exception` blocks outside the tests. Narrow each to the exceptions it can raise.

#### Performance

- Creating a buy saves its instrument about six times.
- Loading an import template rebuilds each trade's instrument as it loads (about 28 s for the
  10-year sample). Rebuilding once per instrument at the end needs allocations that do not name a
  parcel as they load.
- `repair_portfolio_data` and a restore recalculate every record in the portfolio; fine at a
  few thousand records.
