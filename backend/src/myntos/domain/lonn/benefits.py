"""2026 Norwegian statutory rules for naturalytelser (benefits in kind) and trekk.

Pure calculation functions with zero database dependencies:

- **EKOM (elektronisk kommunikasjon, FSFIN § 5-12-20):** flat taxable benefit
  capped at **4 392 kr/year** (``366.00 kr/month``).
- **Firmabil (standardregelen, skatteloven § 5-13 / FSFIN § 5-13-1, 2026):**
  **30 %** of list price as new up to **362 300 kr**, plus **20 %** of the
  list price exceeding **362 300 kr**, divided by 12 for the monthly taxable
  value. For cars older than 3 years as of 1 January of the income year
  (``year - car_first_reg_year > 3``), the calculation basis is reduced to
  **75 %** of the list price as new (FSFIN § 5-13-5).
- **NS 4102 accounting:**
  - Naturalytelser are non-cash taxable benefits: they increase withholding-tax
    basis and employer AGA basis, do NOT increase net cash payout, do NOT earn
    feriepenger, and are booked as a self-balancing pair ``Dr 52xx / Cr 5290``.
  - Employee deductions (``utleggstrekk``, ``bidragstrekk``, ``fagforening``,
    ``annet_trekk``) reduce net cash payout after tax and credit liability
    account ``2620`` (utleggstrekk/bidragstrekk) or ``2690`` (fagforening /
    annet trekk).
"""

from __future__ import annotations

from decimal import Decimal

from myntos.domain.ledger.posting import ZERO, quantize_money
from myntos.domain.lonn.errors import InvalidPayrollDataError

# 2026 statutory EKOM cap: 4 392 kr / year = 366,00 kr / month.
EKOM_ANNUAL_CAP = Decimal("4392.00")
EKOM_MONTHLY_CAP = Decimal("366.00")

# 2026 statutory firmabil list-price bracket (innslagspunkt).
FIRMABIL_BRACKET_2026 = Decimal("362300.00")
FIRMABIL_RATE_LOW = Decimal("0.30")
FIRMABIL_RATE_HIGH = Decimal("0.20")
FIRMABIL_OLDER_CAR_FACTOR = Decimal("0.75")
MONTHS_PER_YEAR = Decimal("12")

# NS 4102 accounts for naturalytelser (52xx) and motkonto (5290).
BENEFIT_OFFSET_ACCOUNT = "5290"
BENEFIT_GL_ACCOUNTS: dict[str, str] = {
    "firmabil": "5200",
    "ekom": "5210",
    "forsikring": "5220",
    "fri_bolig": "5230",
    "annet": "5280",
}

# A-melding beskrivelse for naturalytelser (fordel="naturalytelse").
BENEFIT_AMELDING_CODES: dict[str, str] = {
    "ekom": "elektroniskKommunikasjon",
    "firmabil": "bil",
    "forsikring": "skattepliktigDelForsikringer",
    "fri_bolig": "bolig",
    "annet": "annet",
}

# NS 4102 liability accounts for employee garnishments & deductions.
DEDUCTION_GL_ACCOUNTS: dict[str, str] = {
    "utleggstrekk": "2620",
    "bidragstrekk": "2620",
    "fagforening": "2690",
    "annet_trekk": "2690",
}


def compute_ekom_monthly_value(requested_monthly: Decimal | None = None) -> Decimal:
    """Return 2026 monthly taxable EKOM benefit, capped at 366.00 kr/month (4 392 kr/yr)."""
    if requested_monthly is None:
        return EKOM_MONTHLY_CAP
    if requested_monthly < ZERO:
        raise InvalidPayrollDataError("månedlig skattepliktig EKOM-verdi kan ikke være negativ")
    return min(quantize_money(requested_monthly), EKOM_MONTHLY_CAP)


def compute_firmabil_annual_value(
    car_list_price: Decimal,
    *,
    car_first_reg_year: int | None = None,
    year: int = 2026,
) -> Decimal:
    """Compute 2026 annual taxable company-car benefit (30 % up to 362 300 kr + 20 % above).

    Cars older than 3 years as of 1 January of ``year`` (``year - car_first_reg_year > 3``)
    use 75 % of ``car_list_price`` as the calculation basis per FSFIN § 5-13-5.
    """
    if car_list_price <= ZERO:
        raise InvalidPayrollDataError("listepris for firmabil må være større enn 0 kr")
    if car_first_reg_year is not None and not 1950 <= car_first_reg_year <= 2100:
        raise InvalidPayrollDataError("ugyldig førstegangsregistreringsår for firmabil")

    basis = quantize_money(car_list_price)
    if car_first_reg_year is not None and (year - car_first_reg_year) > 3:
        basis = quantize_money(basis * FIRMABIL_OLDER_CAR_FACTOR)

    low_part = min(basis, FIRMABIL_BRACKET_2026)
    high_part = max(ZERO, basis - FIRMABIL_BRACKET_2026)
    return quantize_money(low_part * FIRMABIL_RATE_LOW + high_part * FIRMABIL_RATE_HIGH)


def compute_firmabil_monthly_value(
    car_list_price: Decimal,
    *,
    car_first_reg_year: int | None = None,
    year: int = 2026,
) -> Decimal:
    """Compute 2026 monthly taxable company-car benefit (annual value / 12)."""
    annual = compute_firmabil_annual_value(
        car_list_price,
        car_first_reg_year=car_first_reg_year,
        year=year,
    )
    return quantize_money(annual / MONTHS_PER_YEAR)


def firmabil_monthly_value_for_year(
    *,
    stored_monthly_value: Decimal,
    car_list_price: Decimal | None,
    car_first_reg_year: int | None,
    start_year: int,
    year: int,
) -> Decimal:
    """The monthly company-car benefit a payroll run in ``year`` should use.

    The benefit row stores one monthly value, worked out for the year the
    benefit started. That value is right only until the car passes three years
    on 1 January (FSFIN § 5-13-5), when the basis drops to 75 % of list price:
    a car first registered in 2024 and given to an employee in 2026 is taxed on
    the full price in 2026 and 2027 and on 75 % from 2028. Reading the stored
    value in 2028 taxes the employee, and charges arbeidsgiveravgift, on a
    quarter too much.

    So the value is worked out again for the run's own year, but only when the
    stored one is the statutory figure for the start year. A value somebody
    typed (a car under another rule, or a figure agreed with Skatteetaten) is
    not the program's to change and is returned as it is, as is a row without
    the list price and registration year the rule needs.
    """
    if car_list_price is None or car_first_reg_year is None:
        return stored_monthly_value
    statutory_at_start = compute_firmabil_monthly_value(
        car_list_price, car_first_reg_year=car_first_reg_year, year=start_year
    )
    if stored_monthly_value != statutory_at_start:
        return stored_monthly_value
    return compute_firmabil_monthly_value(
        car_list_price, car_first_reg_year=car_first_reg_year, year=year
    )


def resolve_benefit_monthly_value(
    *,
    benefit_kind: str,
    monthly_taxable_value: Decimal | None,
    car_list_price: Decimal | None = None,
    car_first_reg_year: int | None = None,
    year: int = 2026,
) -> Decimal:
    """Resolve and validate ``monthly_taxable_value`` for any naturalytelse kind."""
    if benefit_kind == "ekom":
        return compute_ekom_monthly_value(monthly_taxable_value)
    if benefit_kind == "firmabil":
        if monthly_taxable_value is not None:
            if monthly_taxable_value < ZERO:
                raise InvalidPayrollDataError("månedlig skattepliktig verdi kan ikke være negativ")
            return quantize_money(monthly_taxable_value)
        if car_list_price is None:
            raise InvalidPayrollDataError(
                "firmabil krever enten listepris (car_list_price) eller månedlig skattepliktig "
                "verdi (monthly_taxable_value)"
            )
        return compute_firmabil_monthly_value(
            car_list_price,
            car_first_reg_year=car_first_reg_year,
            year=year,
        )
    if monthly_taxable_value is None or monthly_taxable_value < ZERO:
        raise InvalidPayrollDataError(
            "naturalytelse krever en ikke-negativ månedlig skattepliktig verdi"
        )
    return quantize_money(monthly_taxable_value)


def benefit_gl_account(benefit_kind: str) -> str:
    """Return NS 4102 debit account (52xx) for ``benefit_kind``."""
    return BENEFIT_GL_ACCOUNTS.get(benefit_kind, "5280")


def deduction_gl_account(deduction_kind: str) -> str:
    """Return NS 4102 liability credit account (2620/2690) for ``deduction_kind``."""
    return DEDUCTION_GL_ACCOUNTS.get(deduction_kind, "2690")


def compute_deduction_amount(
    *,
    gross_salary: Decimal,
    monthly_amount: Decimal | None,
    percent_of_gross: Decimal | None,
    total_debt_amount: Decimal | None,
    deducted_so_far: Decimal,
) -> Decimal:
    """Compute one period's garnishment/deduction, capped at remaining debt balance."""
    if monthly_amount is not None:
        raw = quantize_money(monthly_amount)
    elif percent_of_gross is not None:
        raw = quantize_money(max(ZERO, gross_salary) * percent_of_gross / Decimal("100"))
    else:
        return ZERO

    if raw <= ZERO:
        return ZERO
    if total_debt_amount is not None:
        remaining = max(ZERO, quantize_money(total_debt_amount - deducted_so_far))
        return min(raw, remaining)
    return raw
