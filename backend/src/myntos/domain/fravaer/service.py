"""Service layer for vacation, sick leave, absence management, and NAV Inntektsmelding.

Norwegian legal rules encoded here:
- **Ferieloven § 5:** 25 statutory vacation days per year; employees turning 60
  during the holiday year (or older) receive 31 days (6 ekstra virkedager).
- **Ferieloven § 7 (3):** Up to 12 working days may be carried over by written
  agreement (``transferred_days`` 0..12).
- **Lov om helligdager og helligdagsfred:** Automatic workday counting excludes
  weekends and all 12 fixed and movable Norwegian public holidays via
  :mod:`myntos.core.holidays`.
- **Folketrygdloven § 8-19:** 16-calendar-day employer period
  (arbeidsgiverperiode) for sick leave (``egenmelding`` + ``sykemelding``),
  summing across contiguous spells separated by fewer than 16 calendar days;
  calendar days beyond day 16 accrue ``nav_period_days`` eligible for NAV
  sykepenger reimbursement.
- **Arbeidsmiljøloven § 4-6 & folketrygdloven §§ 8-7 a / 8-12:** Statutory
  employer follow-up calendar for active sick leaves (day 16 employer period
  end, week 4 oppfølgingsplan, week 7 dialogmøte 1, week 26 dialogmøte 2,
  week 52 maksdato sykepenger).
- **Folketrygdloven § 8-28:** NAV Inntektsmelding monthly income is calculated
  from the average of the last 3 calendar months' posted payroll runs
  (adding back June ``vacation_deduction`` so holiday settlement never skews
  sick-pay basis), falling back cleanly to ``Employment.monthly_salary`` with
  an explicit explanation note when fewer than 3 posted runs exist.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from myntos.core.clock import utc_now
from myntos.core.holidays import is_norwegian_business_day
from myntos.domain.fravaer.errors import (
    AbsenceNotFoundError,
    AbsenceOverlapError,
    AbsenceStateError,
    InntektsmeldingNotFoundError,
    InvalidAbsenceDataError,
)
from myntos.domain.fravaer.inntektsmelding import (
    InntektsmeldingRenderData,
    build_inntektsmelding_xml,
    render_inntektsmelding_pdf,
)
from myntos.domain.fravaer.models import (
    AbsenceKind,
    AbsenceRecord,
    AbsenceStatus,
    InntektsmeldingDraft,
    InntektsmeldingStatus,
    InntektsmeldingYtelse,
    VacationEntitlement,
)
from myntos.domain.ledger.models import Company
from myntos.domain.ledger.posting import ZERO, quantize_money
from myntos.domain.lonn import nav_refund, pii
from myntos.domain.lonn.errors import EmployeeNotFoundError
from myntos.domain.lonn.feriepenger import six_g_cap_on, turns_60_in_or_before
from myntos.domain.lonn.models import (
    Employee,
    Employment,
    NavRefundClaim,
    NavRefundKind,
    PayrollRun,
    PayrollRunLine,
    PayrollRunStatus,
    PayrollSettings,
)

logger = logging.getLogger(__name__)

STATUTORY_VACATION_DAYS = 25
STATUTORY_VACATION_DAYS_60_PLUS = 31
MAX_TRANSFERRED_VACATION_DAYS = 12
EMPLOYER_SICK_PERIOD_DAYS = 16
STANDARD_WORKDAYS_PER_MONTH = Decimal("21.67")

_VALID_ABSENCE_KINDS = frozenset(k.value for k in AbsenceKind)
_VALID_ABSENCE_STATUSES = frozenset(s.value for s in AbsenceStatus)
_VALID_CREATE_STATUSES = frozenset({AbsenceStatus.UTKAST.value, AbsenceStatus.SOKT.value})
_INACTIVE_ABSENCE_STATUSES = frozenset(
    {AbsenceStatus.AVSLATT.value, AbsenceStatus.KANSELLERT.value}
)
_SICK_KINDS = frozenset({AbsenceKind.EGENMELDING.value, AbsenceKind.SYKEMELDING.value})
_VALID_YTELSER = frozenset(y.value for y in InntektsmeldingYtelse)
_VALID_IM_STATUSES = frozenset(s.value for s in InntektsmeldingStatus)

_KIND_LABELS_NB: dict[str, str] = {
    AbsenceKind.FERIE.value: "ferie",
    AbsenceKind.EGENMELDING.value: "egenmelding",
    AbsenceKind.SYKEMELDING.value: "sykemelding",
    AbsenceKind.OMSORGSDAGER.value: "omsorgsdager",
    AbsenceKind.FORELDREPERMISJON.value: "foreldrepermisjon",
    AbsenceKind.ULONNET_PERMISJON.value: "ulønnet permisjon",
    AbsenceKind.AVSPASERING.value: "avspasering",
}


@dataclass(frozen=True)
class VacationBalanceView:
    """Computed annual vacation balance for one employee."""

    employee_id: int
    employee_name: str
    employee_number: str | None
    fnr_masked: str
    birth_date: date | None
    is_age_60_plus: bool
    year: int
    statutory_days: int
    extra_days: int
    entitled_days: int
    transferred_days: int
    total_available_days: Decimal
    used_days: Decimal
    planned_days: Decimal
    remaining_days: Decimal
    has_custom_entitlement: bool


@dataclass(frozen=True)
class FollowupMilestone:
    """One statutory Norwegian employer follow-up deadline for a sick leave."""

    code: str
    title: str
    legal_ref: str
    due_date: date
    days_until_due: int
    status: str  # 'forfalt' | 'snart' | 'kommende'
    action_hint: str


@dataclass(frozen=True)
class SickLeaveFollowupCase:
    """Active sick-leave spell with its 5 statutory follow-up milestones."""

    employee_id: int
    employee_name: str
    fnr_masked: str
    latest_absence_id: int
    kind: str
    status: str
    degree_percent: Decimal
    first_absence_day: date
    current_end_date: date
    days_sick: int
    employer_period_end: date
    requires_inntektsmelding: bool
    has_nav_refund_claim: bool
    next_milestone_code: str | None
    next_milestone_due_date: date | None
    milestones: tuple[FollowupMilestone, ...]


@dataclass(frozen=True)
class ThreeMonthIncomeResult:
    """Result of the folketrygdloven § 8-28 3-month income calculation."""

    monthly_income: Decimal
    source: str  # 'payroll_3m' | 'employment_salary' | 'none'
    months_used: int
    reference_periods: tuple[str, ...]
    note: str


# --- Pure Norwegian calendar & rule helpers -------------------------------------------


def default_statutory_vacation_days(birth_date: date | None, year: int) -> int:
    """Return 31 days for employees turning 60 in or before ``year``, else 25 (ferieloven § 5)."""
    if turns_60_in_or_before(birth_date, year):
        return STATUTORY_VACATION_DAYS_60_PLUS
    return STATUTORY_VACATION_DAYS


def count_norwegian_workdays(
    start_date: date,
    end_date: date,
    *,
    degree_percent: Decimal = Decimal("100.00"),
) -> Decimal:
    """Count Norwegian business days (excluding weekends & public holidays), scaled by degree %."""
    if end_date < start_date:
        raise InvalidAbsenceDataError("sluttdato kan ikke være før startdato")
    if degree_percent <= ZERO or degree_percent > Decimal("100"):
        raise InvalidAbsenceDataError("gradering må være mellom 0,01 % og 100 %")

    business_days = 0
    cursor = start_date
    while cursor <= end_date:
        if is_norwegian_business_day(cursor):
            business_days += 1
        cursor += timedelta(days=1)

    scaled = Decimal(business_days) * degree_percent / Decimal("100")
    return scaled.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def build_sick_leave_milestones(first_day: date, as_of: date) -> tuple[FollowupMilestone, ...]:
    """Build the 5 statutory Norwegian sick-leave follow-up milestones from ``first_day``."""
    specs: tuple[tuple[str, str, str, int, str], ...] = (
        (
            "arbeidsgiverperiode_slutt",
            "Arbeidsgiverperiode slutt (dag 16)",
            "Folketrygdloven § 8-19",
            15,
            "Send inntektsmelding til NAV hvis sykefraværet varer utover 16 kalenderdager, "
            "og registrer eventuelt krav om NAV-refusjon.",
        ),
        (
            "oppfolgingsplan_uke_4",
            "Oppfølgingsplan (uke 4)",
            "Arbeidsmiljøloven § 4-6 (3)",
            28,
            "Utarbeid oppfølgingsplan sammen med den ansatte om tilrettelegging og "
            "arbeidsoppgaver.",
        ),
        (
            "dialogmote_1_uke_7",
            "Dialogmøte 1 (uke 7)",
            "Arbeidsmiljøloven § 4-6 (4)",
            49,
            "Innkall til og gjennomfør dialogmøte 1 med den ansatte (og eventuelt sykmelder).",
        ),
        (
            "dialogmote_2_uke_26",
            "Dialogmøte 2 med NAV (uke 26)",
            "Folketrygdloven § 8-7 a",
            182,
            "Send oppdatert oppfølgingsplan til NAV senest en uke før dialogmøte 2.",
        ),
        (
            "maksdato_sykepenger_uke_52",
            "Maksdato sykepenger (uke 52)",
            "Folketrygdloven § 8-12",
            364,
            "Sykepengeretten nærmer seg maksdato (52 uker). Avklar overgang til arbeid eller AAP.",
        ),
    )
    milestones: list[FollowupMilestone] = []
    for code, title, legal_ref, offset_days, hint in specs:
        due = first_day + timedelta(days=offset_days)
        delta = (due - as_of).days
        if delta < 0:
            m_status = "forfalt"
        elif delta <= 7:
            m_status = "snart"
        else:
            m_status = "kommende"
        milestones.append(
            FollowupMilestone(
                code=code,
                title=title,
                legal_ref=legal_ref,
                due_date=due,
                days_until_due=delta,
                status=m_status,
                action_hint=hint,
            )
        )
    return tuple(milestones)


def _three_preceding_months(first_absence_day: date) -> tuple[tuple[int, int], ...]:
    """Return the 3 calendar ``(year, month)`` tuples preceding ``first_absence_day``'s month."""
    y = first_absence_day.year
    m = first_absence_day.month
    months: list[tuple[int, int]] = []
    for _ in range(3):
        m -= 1
        if m == 0:
            m = 12
            y -= 1
        months.append((y, m))
    months.reverse()
    return tuple(months)


# --- Internal loaders & validators ----------------------------------------------------


async def _load_employee(db: AsyncSession, company: Company, employee_id: int) -> Employee:
    emp = await db.scalar(
        select(Employee)
        .options(selectinload(Employee.employments))
        .where(Employee.id == employee_id, Employee.company_id == company.id)
    )
    if emp is None:
        raise EmployeeNotFoundError("finner ikke den ansatte")
    return emp


def _primary_employment(employee: Employee) -> Employment | None:
    if not employee.employments:
        return None
    for af in employee.employments:
        if af.is_primary and af.end_date is None:
            return af
    for af in employee.employments:
        if af.is_primary:
            return af
    return employee.employments[0]


def _company_address_line(company: Company) -> str | None:
    parts = [p.strip() for p in (company.address_line, company.postal_code, company.city) if p]
    return ", ".join(parts) if parts else None


def _validate_absence_fields(
    *,
    kind: str,
    start_date: date,
    end_date: date,
    degree_percent: Decimal,
    workdays: Decimal | None,
) -> tuple[Decimal, Decimal]:
    if kind not in _VALID_ABSENCE_KINDS:
        raise InvalidAbsenceDataError(f"ugyldig fraværstype «{kind}»")
    if end_date < start_date:
        raise InvalidAbsenceDataError("sluttdato kan ikke være før startdato")
    clean_degree = degree_percent.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if clean_degree <= ZERO or clean_degree > Decimal("100.00"):
        raise InvalidAbsenceDataError("fraværsgrad må være større enn 0 % og høyst 100 %")

    if workdays is not None:
        clean_workdays = workdays.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if clean_workdays < ZERO or clean_workdays > Decimal("999.99"):
            raise InvalidAbsenceDataError("antall arbeidsdager må være mellom 0 og 999,99")
    else:
        clean_workdays = count_norwegian_workdays(start_date, end_date, degree_percent=clean_degree)
    return clean_degree, clean_workdays


async def _assert_no_overlap(
    db: AsyncSession,
    *,
    company: Company,
    employee_id: int,
    start_date: date,
    end_date: date,
    exclude_absence_id: int | None = None,
) -> None:
    query = select(AbsenceRecord).where(
        AbsenceRecord.company_id == company.id,
        AbsenceRecord.employee_id == employee_id,
        AbsenceRecord.status.notin_(tuple(_INACTIVE_ABSENCE_STATUSES)),
        AbsenceRecord.start_date <= end_date,
        AbsenceRecord.end_date >= start_date,
    )
    if exclude_absence_id is not None:
        query = query.where(AbsenceRecord.id != exclude_absence_id)
    conflict = await db.scalar(query)
    if conflict is not None:
        label = _KIND_LABELS_NB.get(conflict.kind, conflict.kind)
        raise AbsenceOverlapError(
            f"fraværet overlapper med eksisterende {label} "
            f"({conflict.start_date.isoformat()} til {conflict.end_date.isoformat()})"
        )


async def _recompute_employee_sick_periods(
    db: AsyncSession,
    *,
    company: Company,
    employee_id: int,
) -> None:
    """Recalculate 16-day arbeidsgiverperiode & NAV days across an employee's active sick leaves.

    Under folketrygdloven § 8-19 (3), a new 16-day employer period only begins
    once the employee has returned to work for at least 16 consecutive calendar
    days. Walking all non-cancelled/non-rejected sick leaves in chronological
    order guarantees that editing, rejecting, cancelling, or deleting an earlier
    record keeps every subsequent record accurate.
    """
    rows = list(
        await db.scalars(
            select(AbsenceRecord)
            .where(
                AbsenceRecord.company_id == company.id,
                AbsenceRecord.employee_id == employee_id,
                AbsenceRecord.kind.in_(tuple(_SICK_KINDS)),
            )
            .order_by(AbsenceRecord.start_date.asc(), AbsenceRecord.id.asc())
        )
    )
    used_employer_days = 0
    prev_end: date | None = None

    for row in rows:
        if row.status in _INACTIVE_ABSENCE_STATUSES:
            row.employer_period_days = 0
            row.nav_period_days = 0
            continue

        if prev_end is not None:
            gap_days = (row.start_date - prev_end).days - 1
            if gap_days >= EMPLOYER_SICK_PERIOD_DAYS:
                used_employer_days = 0

        cal_days = (row.end_date - row.start_date).days + 1
        remaining_cap = max(0, EMPLOYER_SICK_PERIOD_DAYS - used_employer_days)
        emp_days = min(cal_days, remaining_cap)
        nav_days = max(0, cal_days - emp_days)

        row.employer_period_days = emp_days
        row.nav_period_days = nav_days
        used_employer_days += emp_days
        prev_end = row.end_date

    await db.flush()


def _vacation_workdays_in_year(record: AbsenceRecord, year: int) -> Decimal:
    """Return the portion of a vacation absence's workdays falling within ``year``."""
    if record.start_date.year == year and record.end_date.year == year:
        return record.workdays
    clamped_start = max(record.start_date, date(year, 1, 1))
    clamped_end = min(record.end_date, date(year, 12, 31))
    if clamped_end < clamped_start:
        return ZERO
    return count_norwegian_workdays(
        clamped_start, clamped_end, degree_percent=record.degree_percent
    )


# --- Vacation balances & entitlements -------------------------------------------------


async def get_vacation_balances(
    db: AsyncSession,
    company: Company,
    year: int,
) -> list[VacationBalanceView]:
    """Compute annual vacation balances per employee for ``company`` and ``year``."""
    if year < 2000 or year > 2150:
        raise InvalidAbsenceDataError("årstall må være mellom 2000 og 2150")

    entitlements = list(
        await db.scalars(
            select(VacationEntitlement).where(
                VacationEntitlement.company_id == company.id,
                VacationEntitlement.year == year,
            )
        )
    )
    ent_by_emp = {e.employee_id: e for e in entitlements}

    year_start = date(year, 1, 1)
    year_end = date(year, 12, 31)
    ferie_rows = list(
        await db.scalars(
            select(AbsenceRecord).where(
                AbsenceRecord.company_id == company.id,
                AbsenceRecord.kind == AbsenceKind.FERIE.value,
                AbsenceRecord.status.notin_(tuple(_INACTIVE_ABSENCE_STATUSES)),
                AbsenceRecord.start_date <= year_end,
                AbsenceRecord.end_date >= year_start,
            )
        )
    )

    used_by_emp: dict[int, Decimal] = {}
    planned_by_emp: dict[int, Decimal] = {}
    referenced_emp_ids = set(ent_by_emp.keys())
    for rec in ferie_rows:
        referenced_emp_ids.add(rec.employee_id)
        days = _vacation_workdays_in_year(rec, year)
        if rec.status == AbsenceStatus.GODKJENT.value:
            used_by_emp[rec.employee_id] = used_by_emp.get(rec.employee_id, ZERO) + days
        else:
            planned_by_emp[rec.employee_id] = planned_by_emp.get(rec.employee_id, ZERO) + days

    employees = list(
        await db.scalars(
            select(Employee)
            .where(Employee.company_id == company.id)
            .order_by(Employee.full_name.asc(), Employee.id.asc())
        )
    )

    results: list[VacationBalanceView] = []
    for emp in employees:
        if not emp.is_active and emp.id not in referenced_emp_ids:
            continue
        is_60_plus = turns_60_in_or_before(emp.birth_date, year)
        ent = ent_by_emp.get(emp.id)
        statutory = (
            ent.statutory_days
            if ent is not None
            else default_statutory_vacation_days(emp.birth_date, year)
        )
        transferred = ent.transferred_days if ent is not None else 0
        extra = ent.extra_days if ent is not None else 0
        entitled = statutory + extra
        total_avail = Decimal(entitled + transferred).quantize(Decimal("0.01"))
        used = used_by_emp.get(emp.id, ZERO).quantize(Decimal("0.01"))
        planned = planned_by_emp.get(emp.id, ZERO).quantize(Decimal("0.01"))
        remaining = (total_avail - used - planned).quantize(Decimal("0.01"))

        results.append(
            VacationBalanceView(
                employee_id=emp.id,
                employee_name=emp.full_name,
                employee_number=emp.employee_number,
                fnr_masked=emp.fnr_masked,
                birth_date=emp.birth_date,
                is_age_60_plus=is_60_plus,
                year=year,
                statutory_days=statutory,
                extra_days=extra,
                entitled_days=entitled,
                transferred_days=transferred,
                total_available_days=total_avail,
                used_days=used,
                planned_days=planned,
                remaining_days=remaining,
                has_custom_entitlement=ent is not None,
            )
        )
    return results


async def upsert_vacation_entitlement(
    db: AsyncSession,
    *,
    company: Company,
    employee_id: int,
    year: int,
    statutory_days: int | None = None,
    transferred_days: int = 0,
    extra_days: int = 0,
    user_id: int | None = None,
) -> VacationBalanceView:
    """Create or update an employee's annual vacation entitlement and carryover."""
    if year < 2000 or year > 2150:
        raise InvalidAbsenceDataError("årstall må være mellom 2000 og 2150")
    emp = await _load_employee(db, company, employee_id)

    resolved_statutory = (
        statutory_days
        if statutory_days is not None
        else default_statutory_vacation_days(emp.birth_date, year)
    )
    if resolved_statutory < 0 or resolved_statutory > 60:
        raise InvalidAbsenceDataError("lovfestede feriedager må være mellom 0 og 60")
    if transferred_days < 0 or transferred_days > MAX_TRANSFERRED_VACATION_DAYS:
        raise InvalidAbsenceDataError(
            f"overførte feriedager må være mellom 0 og {MAX_TRANSFERRED_VACATION_DAYS} "
            "(ferieloven § 7)"
        )
    if extra_days < 0 or extra_days > 60:
        raise InvalidAbsenceDataError("ekstra avtalte feriedager må være mellom 0 og 60")

    row = await db.scalar(
        select(VacationEntitlement).where(
            VacationEntitlement.company_id == company.id,
            VacationEntitlement.employee_id == emp.id,
            VacationEntitlement.year == year,
        )
    )
    now = utc_now()
    if row is None:
        row = VacationEntitlement(
            company_id=company.id,
            employee_id=emp.id,
            year=year,
            statutory_days=resolved_statutory,
            transferred_days=transferred_days,
            extra_days=extra_days,
            updated_at=now,
            updated_by_user_id=user_id,
        )
        db.add(row)
    else:
        row.statutory_days = resolved_statutory
        row.transferred_days = transferred_days
        row.extra_days = extra_days
        row.updated_at = now
        row.updated_by_user_id = user_id
    await db.flush()

    balances = await get_vacation_balances(db, company, year)
    for item in balances:
        if item.employee_id == emp.id:
            return item
    raise EmployeeNotFoundError("finner ikke feriesaldo for den ansatte")


# --- Absence CRUD & approval workflow -------------------------------------------------


async def get_absence(db: AsyncSession, company: Company, absence_id: int) -> AbsenceRecord:
    """Load one absence record strictly scoped to ``company.id``, or raise 404."""
    row = await db.scalar(
        select(AbsenceRecord)
        .options(selectinload(AbsenceRecord.employee), selectinload(AbsenceRecord.nav_refund_claim))
        .where(AbsenceRecord.id == absence_id, AbsenceRecord.company_id == company.id)
    )
    if row is None:
        raise AbsenceNotFoundError("finner ikke fraværsregistreringen")
    return row


async def list_absences(
    db: AsyncSession,
    company: Company,
    *,
    employee_id: int | None = None,
    kind: str | None = None,
    status: str | None = None,
    year: int | None = None,
    from_date: date | None = None,
    to_date: date | None = None,
) -> list[AbsenceRecord]:
    """List absence records for ``company`` with optional filters."""
    if kind is not None and kind not in _VALID_ABSENCE_KINDS:
        raise InvalidAbsenceDataError(f"ugyldig fraværstype «{kind}»")
    if status is not None and status not in _VALID_ABSENCE_STATUSES:
        raise InvalidAbsenceDataError(f"ugyldig status «{status}»")

    query = (
        select(AbsenceRecord)
        .options(selectinload(AbsenceRecord.employee), selectinload(AbsenceRecord.nav_refund_claim))
        .where(AbsenceRecord.company_id == company.id)
        .order_by(AbsenceRecord.start_date.desc(), AbsenceRecord.id.desc())
    )
    if employee_id is not None:
        query = query.where(AbsenceRecord.employee_id == employee_id)
    if kind is not None:
        query = query.where(AbsenceRecord.kind == kind)
    if status is not None:
        query = query.where(AbsenceRecord.status == status)
    if year is not None:
        query = query.where(
            AbsenceRecord.start_date <= date(year, 12, 31),
            AbsenceRecord.end_date >= date(year, 1, 1),
        )
    if from_date is not None:
        query = query.where(AbsenceRecord.end_date >= from_date)
    if to_date is not None:
        query = query.where(AbsenceRecord.start_date <= to_date)

    return list(await db.scalars(query))


async def create_absence(
    db: AsyncSession,
    *,
    company: Company,
    employee_id: int,
    kind: str,
    start_date: date,
    end_date: date,
    status: str = AbsenceStatus.SOKT.value,
    workdays: Decimal | None = None,
    degree_percent: Decimal = Decimal("100.00"),
    notes: str | None = None,
    user_id: int | None = None,
) -> AbsenceRecord:
    """Create a new absence record or vacation request with overlap & holiday checks."""
    if status not in _VALID_CREATE_STATUSES:
        raise InvalidAbsenceDataError(
            "ny registrering må opprettes med status «utkast» eller «sokt»"
        )
    emp = await _load_employee(db, company, employee_id)
    clean_degree, clean_workdays = _validate_absence_fields(
        kind=kind,
        start_date=start_date,
        end_date=end_date,
        degree_percent=degree_percent,
        workdays=workdays,
    )
    await _assert_no_overlap(
        db,
        company=company,
        employee_id=emp.id,
        start_date=start_date,
        end_date=end_date,
    )

    cal_days = (end_date - start_date).days + 1
    nav_days_initial = cal_days if kind == AbsenceKind.FORELDREPERMISJON.value else 0

    record = AbsenceRecord(
        company_id=company.id,
        employee_id=emp.id,
        kind=kind,
        status=status,
        start_date=start_date,
        end_date=end_date,
        workdays=clean_workdays,
        degree_percent=clean_degree,
        employer_period_days=0,
        nav_period_days=nav_days_initial,
        notes=(notes or "").strip()[:1000] or None,
        requested_by_user_id=user_id,
        created_at=utc_now(),
    )
    db.add(record)
    await db.flush()

    if kind in _SICK_KINDS:
        await _recompute_employee_sick_periods(db, company=company, employee_id=emp.id)

    return await get_absence(db, company, record.id)


async def update_absence(
    db: AsyncSession,
    *,
    company: Company,
    absence_id: int,
    kind: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    workdays: Decimal | None = None,
    recalculate_workdays: bool = False,
    degree_percent: Decimal | None = None,
    notes: str | None = None,
    clear_notes: bool = False,
    status: str | None = None,
) -> AbsenceRecord:
    """Update an editable absence record, or cancel an existing one."""
    record = await get_absence(db, company, absence_id)
    was_sick = record.kind in _SICK_KINDS

    if status == AbsenceStatus.KANSELLERT.value:
        if record.nav_refund_claim_id is not None:
            raise AbsenceStateError(
                "fraværet er koblet til et bokført NAV-refusjonskrav og kan ikke kanselleres"
            )
        record.status = AbsenceStatus.KANSELLERT.value
        if clear_notes:
            record.notes = None
        elif notes is not None:
            record.notes = notes.strip()[:1000] or None
        await db.flush()
        if was_sick:
            await _recompute_employee_sick_periods(
                db, company=company, employee_id=record.employee_id
            )
        return await get_absence(db, company, record.id)

    if record.status not in (AbsenceStatus.UTKAST.value, AbsenceStatus.SOKT.value):
        raise AbsenceStateError(
            "bare registreringer i status «utkast» eller «sokt» kan redigeres "
            "(godkjente fravær kan kanselleres dersom de ikke har NAV-refusjon)"
        )
    if status is not None and status not in _VALID_CREATE_STATUSES:
        raise InvalidAbsenceDataError(
            "bruk endepunktene /godkjenn eller /avvis for å godkjenne eller avslå fravær"
        )

    new_kind = kind if kind is not None else record.kind
    new_start = start_date if start_date is not None else record.start_date
    new_end = end_date if end_date is not None else record.end_date
    new_degree = degree_percent if degree_percent is not None else record.degree_percent

    dates_or_degree_changed = (
        new_start != record.start_date
        or new_end != record.end_date
        or new_degree != record.degree_percent
    )
    explicit_workdays: Decimal | None
    if workdays is not None:
        explicit_workdays = workdays
    elif recalculate_workdays or dates_or_degree_changed:
        explicit_workdays = None
    else:
        explicit_workdays = record.workdays

    clean_degree, clean_workdays = _validate_absence_fields(
        kind=new_kind,
        start_date=new_start,
        end_date=new_end,
        degree_percent=new_degree,
        workdays=explicit_workdays,
    )
    await _assert_no_overlap(
        db,
        company=company,
        employee_id=record.employee_id,
        start_date=new_start,
        end_date=new_end,
        exclude_absence_id=record.id,
    )

    record.kind = new_kind
    record.start_date = new_start
    record.end_date = new_end
    record.degree_percent = clean_degree
    record.workdays = clean_workdays
    if status is not None:
        record.status = status
    if clear_notes:
        record.notes = None
    elif notes is not None:
        record.notes = notes.strip()[:1000] or None

    if new_kind == AbsenceKind.FORELDREPERMISJON.value:
        record.employer_period_days = 0
        record.nav_period_days = (new_end - new_start).days + 1
    elif new_kind not in _SICK_KINDS:
        record.employer_period_days = 0
        record.nav_period_days = 0

    await db.flush()
    if was_sick or new_kind in _SICK_KINDS:
        await _recompute_employee_sick_periods(db, company=company, employee_id=record.employee_id)

    return await get_absence(db, company, record.id)


async def delete_absence(db: AsyncSession, *, company: Company, absence_id: int) -> None:
    """Delete an unapproved, rejected, or cancelled absence record."""
    record = await get_absence(db, company, absence_id)
    if record.status == AbsenceStatus.GODKJENT.value:
        raise AbsenceStateError(
            "godkjente fravær kan ikke slettes direkte — sett status til «kansellert» i stedet"
        )
    if record.nav_refund_claim_id is not None:
        raise AbsenceStateError("fraværet er koblet til et NAV-refusjonskrav og kan ikke slettes")
    emp_id = record.employee_id
    was_sick = record.kind in _SICK_KINDS
    await db.delete(record)
    await db.flush()
    if was_sick:
        await _recompute_employee_sick_periods(db, company=company, employee_id=emp_id)


async def approve_absence(
    db: AsyncSession,
    *,
    company: Company,
    absence_id: int,
    user_id: int | None = None,
) -> AbsenceRecord:
    """Approve a pending (``utkast`` or ``sokt``) absence request."""
    record = await get_absence(db, company, absence_id)
    if record.status not in (AbsenceStatus.UTKAST.value, AbsenceStatus.SOKT.value):
        raise AbsenceStateError(
            "bare registreringer med status «utkast» eller «sokt» kan godkjennes"
        )
    if user_id is not None and record.employee is not None and record.employee.user_id == user_id:
        from myntos.domain.identity.access import Permission, has_permission
        from myntos.domain.identity.errors import PermissionDeniedError
        from myntos.domain.identity.models import CompanyMembership, User

        other_managers = list(
            await db.scalars(
                select(CompanyMembership)
                .join(User, User.id == CompanyMembership.user_id)
                .where(
                    CompanyMembership.company_id == company.id,
                    CompanyMembership.user_id != user_id,
                    User.is_active.is_(True),
                    User.deleted_at.is_(None),
                )
            )
        )
        if any(has_permission(m.role, Permission.LEDGER_CLOSE) for m in other_managers):
            raise PermissionDeniedError(
                "du kan ikke godkjenne din egen fraværssøknad når selskapet har en annen leder"
            )

    record.status = AbsenceStatus.GODKJENT.value
    record.approved_by_user_id = user_id
    record.approved_at = utc_now()
    record.rejection_reason = None
    await db.flush()
    if record.kind in _SICK_KINDS:
        await _recompute_employee_sick_periods(db, company=company, employee_id=record.employee_id)
    return await get_absence(db, company, record.id)


async def reject_absence(
    db: AsyncSession,
    *,
    company: Company,
    absence_id: int,
    reason: str,
    user_id: int | None = None,
) -> AbsenceRecord:
    """Reject a pending absence request with a written reason."""
    cleaned = reason.strip()
    if not cleaned:
        raise InvalidAbsenceDataError("avslag krever en skriftlig begrunnelse")
    record = await get_absence(db, company, absence_id)
    if record.status not in (AbsenceStatus.UTKAST.value, AbsenceStatus.SOKT.value):
        raise AbsenceStateError("bare registreringer med status «utkast» eller «sokt» kan avslås")

    record.status = AbsenceStatus.AVSLATT.value
    record.approved_by_user_id = user_id
    record.approved_at = utc_now()
    record.rejection_reason = cleaned[:500]
    await db.flush()
    if record.kind in _SICK_KINDS:
        await _recompute_employee_sick_periods(db, company=company, employee_id=record.employee_id)
    return await get_absence(db, company, record.id)


# --- Statutory sick-leave follow-up calendar ------------------------------------------


async def get_sick_leave_followups(
    db: AsyncSession,
    company: Company,
    *,
    as_of: date | None = None,
) -> list[SickLeaveFollowupCase]:
    """Compute statutory Norwegian employer follow-up milestones for active sick leaves.

    Groups contiguous ``egenmelding`` and ``sykemelding`` records (gap < 16 days)
    into sick-leave spells per employee, returning every spell active on ``as_of``
    along with day 16, week 4, week 7, week 26, and week 52 deadlines.
    """
    from myntos.domain.faktura.payments import today_in_norway

    ref_date = as_of or today_in_norway()
    rows = list(
        await db.scalars(
            select(AbsenceRecord)
            .options(selectinload(AbsenceRecord.employee))
            .where(
                AbsenceRecord.company_id == company.id,
                AbsenceRecord.kind.in_(tuple(_SICK_KINDS)),
                AbsenceRecord.status.in_((AbsenceStatus.SOKT.value, AbsenceStatus.GODKJENT.value)),
            )
            .order_by(
                AbsenceRecord.employee_id.asc(),
                AbsenceRecord.start_date.asc(),
                AbsenceRecord.id.asc(),
            )
        )
    )

    # Group contiguous spells per employee.
    by_emp: dict[int, list[AbsenceRecord]] = {}
    for row in rows:
        by_emp.setdefault(row.employee_id, []).append(row)

    cases: list[SickLeaveFollowupCase] = []
    for emp_rows in by_emp.values():
        spells: list[list[AbsenceRecord]] = []
        for rec in emp_rows:
            if not spells:
                spells.append([rec])
                continue
            prev_spell = spells[-1]
            prev_end = max(r.end_date for r in prev_spell)
            gap_days = (rec.start_date - prev_end).days - 1
            if gap_days < EMPLOYER_SICK_PERIOD_DAYS:
                prev_spell.append(rec)
            else:
                spells.append([rec])

        for spell in spells:
            first_day = min(r.start_date for r in spell)
            last_day = max(r.end_date for r in spell)
            if not (first_day <= ref_date <= last_day):
                continue

            latest = spell[-1]
            emp = latest.employee
            days_sick = (ref_date - first_day).days + 1
            total_spell_days = (last_day - first_day).days + 1
            milestones = build_sick_leave_milestones(first_day, ref_date)

            next_ms = next((m for m in milestones if m.days_until_due >= 0), None)
            if next_ms is None and milestones:
                next_ms = milestones[-1]

            cases.append(
                SickLeaveFollowupCase(
                    employee_id=emp.id,
                    employee_name=emp.full_name,
                    fnr_masked=emp.fnr_masked,
                    latest_absence_id=latest.id,
                    kind=latest.kind,
                    status=latest.status,
                    degree_percent=latest.degree_percent,
                    first_absence_day=first_day,
                    current_end_date=last_day,
                    days_sick=days_sick,
                    employer_period_end=first_day + timedelta(days=EMPLOYER_SICK_PERIOD_DAYS - 1),
                    requires_inntektsmelding=total_spell_days > EMPLOYER_SICK_PERIOD_DAYS,
                    has_nav_refund_claim=any(r.nav_refund_claim_id is not None for r in spell),
                    next_milestone_code=next_ms.code if next_ms else None,
                    next_milestone_due_date=next_ms.due_date if next_ms else None,
                    milestones=milestones,
                )
            )

    cases.sort(key=lambda c: (c.first_absence_day, c.employee_name))
    return cases


# --- NAV Inntektsmelding (folketrygdloven § 8-28) -------------------------------------


async def compute_three_month_income(
    db: AsyncSession,
    company: Company,
    employee: Employee,
    first_absence_day: date,
) -> ThreeMonthIncomeResult:
    """Derive monthly sick/parental pay income from last 3 posted payroll months (§ 8-28).

    Adds back June ``vacation_deduction`` (ferietrekk) so holiday pay settlement
    months keep the employee's normal monthly salary basis. Falls back cleanly to
    ``Employment.monthly_salary`` with an explicit note when fewer than 3 posted
    runs exist in the 3-month reference window.
    """
    ref_months = _three_preceding_months(first_absence_day)
    ref_labels = tuple(f"{y:04d}-{m:02d}" for y, m in ref_months)
    ref_set = set(ref_months)

    stmt = (
        select(
            PayrollRun.year,
            PayrollRun.month,
            PayrollRunLine.gross_salary,
            PayrollRunLine.vacation_deduction,
        )
        .join(PayrollRun, PayrollRunLine.payroll_run_id == PayrollRun.id)
        .where(
            PayrollRun.company_id == company.id,
            PayrollRunLine.company_id == company.id,
            PayrollRunLine.employee_id == employee.id,
            PayrollRun.status == PayrollRunStatus.BOKFORT.value,
        )
    )
    rows = (await db.execute(stmt)).all()

    totals_by_month: dict[tuple[int, int], Decimal] = {}
    for run_year, run_month, gross, vac_ded in rows:
        key = (int(run_year), int(run_month))
        if key not in ref_set:
            continue
        normal_salary = max(ZERO, Decimal(gross) + Decimal(vac_ded))
        totals_by_month[key] = totals_by_month.get(key, ZERO) + normal_salary

    if len(totals_by_month) == 3:
        total_3m = sum(totals_by_month.values(), ZERO)
        avg_monthly = quantize_money(total_3m / Decimal("3"))
        parts = [f"{y:04d}-{m:02d}: {totals_by_month[(y, m)]:.2f} kr" for y, m in ref_months]
        note = (
            "Gjennomsnitt av siste 3 kalendermåneder med bokført lønn "
            f"({', '.join(parts)}) etter folketrygdloven § 8-28."
        )
        return ThreeMonthIncomeResult(
            monthly_income=avg_monthly,
            source="payroll_3m",
            months_used=3,
            reference_periods=ref_labels,
            note=note,
        )

    primary_af = _primary_employment(employee)
    found_count = len(totals_by_month)
    if primary_af is not None and primary_af.monthly_salary > ZERO:
        fallback_salary = quantize_money(primary_af.monthly_salary)
        note = (
            f"Fant {found_count} av 3 bokførte lønnskjøringer i beregningsperioden "
            f"({ref_labels[0]} til {ref_labels[-1]}). Månedsinntekt er derfor hentet fra "
            f"fast månedslønn i arbeidsforholdet ({fallback_salary:.2f} kr/mnd) etter "
            "folketrygdloven § 8-28."
        )
        return ThreeMonthIncomeResult(
            monthly_income=fallback_salary,
            source="employment_salary",
            months_used=found_count,
            reference_periods=ref_labels,
            note=note,
        )

    note = (
        f"Fant {found_count} av 3 bokførte lønnskjøringer i beregningsperioden "
        f"({ref_labels[0]} til {ref_labels[-1]}) og ingen fast månedslønn i arbeidsforhold. "
        "Fyll inn månedsinntekt manuelt."
    )
    return ThreeMonthIncomeResult(
        monthly_income=ZERO,
        source="none",
        months_used=found_count,
        reference_periods=ref_labels,
        note=note,
    )


async def get_inntektsmelding_draft(
    db: AsyncSession,
    company: Company,
    draft_id: int,
) -> InntektsmeldingDraft:
    """Load one NAV Inntektsmelding draft scoped strictly to ``company.id``, or raise 404."""
    row = await db.scalar(
        select(InntektsmeldingDraft)
        .options(
            selectinload(InntektsmeldingDraft.employee).selectinload(Employee.employments),
            selectinload(InntektsmeldingDraft.absence_record),
        )
        .where(InntektsmeldingDraft.id == draft_id, InntektsmeldingDraft.company_id == company.id)
    )
    if row is None:
        raise InntektsmeldingNotFoundError("finner ikke utkastet til inntektsmelding")
    return row


async def list_inntektsmelding_drafts(
    db: AsyncSession,
    company: Company,
    *,
    employee_id: int | None = None,
    status: str | None = None,
) -> list[InntektsmeldingDraft]:
    """List NAV Inntektsmelding drafts for ``company``."""
    if status is not None and status not in _VALID_IM_STATUSES:
        raise InvalidAbsenceDataError(f"ugyldig status «{status}» for inntektsmelding")

    query = (
        select(InntektsmeldingDraft)
        .options(
            selectinload(InntektsmeldingDraft.employee).selectinload(Employee.employments),
            selectinload(InntektsmeldingDraft.absence_record),
        )
        .where(InntektsmeldingDraft.company_id == company.id)
        .order_by(InntektsmeldingDraft.created_at.desc(), InntektsmeldingDraft.id.desc())
    )
    if employee_id is not None:
        query = query.where(InntektsmeldingDraft.employee_id == employee_id)
    if status is not None:
        query = query.where(InntektsmeldingDraft.status == status)
    return list(await db.scalars(query))


async def create_inntektsmelding_draft(
    db: AsyncSession,
    *,
    company: Company,
    employee_id: int,
    ytelse: str = InntektsmeldingYtelse.SYKEPENGER.value,
    first_absence_day: date | None = None,
    absence_record_id: int | None = None,
    employer_period_start: date | None = None,
    employer_period_end: date | None = None,
    overridden_monthly_income: Decimal | None = None,
    employer_requests_refund: bool = True,
    refund_amount_monthly: Decimal | None = None,
    naturalytelser_dropped_monthly: Decimal = ZERO,
    user_id: int | None = None,
) -> InntektsmeldingDraft:
    """Create a NAV Inntektsmelding draft with automatic 3-month § 8-28 salary calculation."""
    if ytelse not in _VALID_YTELSER:
        raise InvalidAbsenceDataError(f"ugyldig ytelsestype «{ytelse}»")

    emp = await _load_employee(db, company, employee_id)

    linked_absence: AbsenceRecord | None = None
    if absence_record_id is not None:
        linked_absence = await get_absence(db, company, absence_record_id)
        if linked_absence.employee_id != emp.id:
            raise InvalidAbsenceDataError("valgt fravær tilhører ikke den valgte ansatte")

    resolved_first_day = (
        first_absence_day
        if first_absence_day is not None
        else (linked_absence.start_date if linked_absence is not None else None)
    )
    if resolved_first_day is None:
        raise InvalidAbsenceDataError(
            "oppgi første fraværsdag eller knytt utkastet til en fraværsregistrering"
        )

    agp_start = employer_period_start
    agp_end = employer_period_end
    if ytelse == InntektsmeldingYtelse.SYKEPENGER.value and agp_start is None and agp_end is None:
        agp_start = resolved_first_day
        agp_end = resolved_first_day + timedelta(days=EMPLOYER_SICK_PERIOD_DAYS - 1)
    if agp_start is not None and agp_end is not None and agp_end < agp_start:
        raise InvalidAbsenceDataError(
            "sluttdato for arbeidsgiverperioden kan ikke være før startdato"
        )

    income_calc = await compute_three_month_income(db, company, emp, resolved_first_day)
    clean_calc = quantize_money(income_calc.monthly_income)

    clean_override: Decimal | None = None
    if overridden_monthly_income is not None:
        if overridden_monthly_income < ZERO:
            raise InvalidAbsenceDataError("overstyrt månedsinntekt kan ikke være negativ")
        clean_override = quantize_money(overridden_monthly_income)

    effective_income = clean_override if clean_override is not None else clean_calc

    if refund_amount_monthly is not None:
        if refund_amount_monthly < ZERO:
            raise InvalidAbsenceDataError("refusjonsbeløp per måned kan ikke være negativt")
        clean_refund = quantize_money(refund_amount_monthly) if employer_requests_refund else ZERO
    else:
        clean_refund = effective_income if employer_requests_refund else ZERO

    if naturalytelser_dropped_monthly < ZERO:
        raise InvalidAbsenceDataError("bortfalte naturalytelser kan ikke være negative")
    clean_nat = quantize_money(naturalytelser_dropped_monthly)

    draft = InntektsmeldingDraft(
        company_id=company.id,
        employee_id=emp.id,
        absence_record_id=linked_absence.id if linked_absence is not None else None,
        ytelse=ytelse,
        first_absence_day=resolved_first_day,
        employer_period_start=agp_start,
        employer_period_end=agp_end,
        calculated_monthly_income=clean_calc,
        overridden_monthly_income=clean_override,
        income_basis_note=income_calc.note[:500],
        employer_requests_refund=employer_requests_refund,
        refund_amount_monthly=clean_refund,
        naturalytelser_dropped_monthly=clean_nat,
        status=InntektsmeldingStatus.UTKAST.value,
        created_by_user_id=user_id,
        created_at=utc_now(),
    )
    db.add(draft)
    await db.flush()
    return await get_inntektsmelding_draft(db, company, draft.id)


async def update_inntektsmelding_draft(
    db: AsyncSession,
    *,
    company: Company,
    draft_id: int,
    employer_period_start: date | None = None,
    clear_employer_period: bool = False,
    employer_period_end: date | None = None,
    overridden_monthly_income: Decimal | None = None,
    clear_overridden_monthly_income: bool = False,
    employer_requests_refund: bool | None = None,
    refund_amount_monthly: Decimal | None = None,
    naturalytelser_dropped_monthly: Decimal | None = None,
    status: str | None = None,
) -> InntektsmeldingDraft:
    """Update fields or status on a NAV Inntektsmelding draft."""
    draft = await get_inntektsmelding_draft(db, company, draft_id)

    if status is not None:
        if status not in _VALID_IM_STATUSES:
            raise InvalidAbsenceDataError(f"ugyldig status «{status}» for inntektsmelding")
        draft.status = status

    if clear_employer_period:
        draft.employer_period_start = None
        draft.employer_period_end = None
    else:
        new_start = (
            employer_period_start
            if employer_period_start is not None
            else draft.employer_period_start
        )
        new_end = (
            employer_period_end if employer_period_end is not None else draft.employer_period_end
        )
        if new_start is not None and new_end is not None and new_end < new_start:
            raise InvalidAbsenceDataError(
                "sluttdato for arbeidsgiverperioden kan ikke være før startdato"
            )
        draft.employer_period_start = new_start
        draft.employer_period_end = new_end

    if clear_overridden_monthly_income:
        draft.overridden_monthly_income = None
    elif overridden_monthly_income is not None:
        if overridden_monthly_income < ZERO:
            raise InvalidAbsenceDataError("overstyrt månedsinntekt kan ikke være negativ")
        draft.overridden_monthly_income = quantize_money(overridden_monthly_income)

    if employer_requests_refund is not None:
        draft.employer_requests_refund = employer_requests_refund
        if not employer_requests_refund:
            draft.refund_amount_monthly = ZERO
        elif refund_amount_monthly is None and draft.refund_amount_monthly == ZERO:
            effective = (
                draft.overridden_monthly_income
                if draft.overridden_monthly_income is not None
                else draft.calculated_monthly_income
            )
            draft.refund_amount_monthly = effective

    if refund_amount_monthly is not None:
        if refund_amount_monthly < ZERO:
            raise InvalidAbsenceDataError("refusjonsbeløp per måned kan ikke være negativt")
        draft.refund_amount_monthly = (
            quantize_money(refund_amount_monthly) if draft.employer_requests_refund else ZERO
        )

    if naturalytelser_dropped_monthly is not None:
        if naturalytelser_dropped_monthly < ZERO:
            raise InvalidAbsenceDataError("bortfalte naturalytelser kan ikke være negative")
        draft.naturalytelser_dropped_monthly = quantize_money(naturalytelser_dropped_monthly)

    await db.flush()
    return await get_inntektsmelding_draft(db, company, draft.id)


async def _build_render_data(
    db: AsyncSession,
    company: Company,
    draft: InntektsmeldingDraft,
) -> InntektsmeldingRenderData:
    settings_row = await db.scalar(
        select(PayrollSettings).where(PayrollSettings.company_id == company.id)
    )
    emp = draft.employee
    af = _primary_employment(emp)
    return InntektsmeldingRenderData(
        draft_id=draft.id,
        company_name=company.name,
        company_orgnr=company.orgnr,
        underenhet_orgnr=settings_row.underenhet_orgnr if settings_row is not None else None,
        company_address=_company_address_line(company),
        employee_name=emp.full_name,
        employee_number=emp.employee_number,
        arbeidsforhold_id=af.arbeidsforhold_id if af is not None else None,
        fte_percent=af.fte_percent if af is not None else None,
        ytelse=draft.ytelse,
        status=draft.status,
        first_absence_day=draft.first_absence_day,
        employer_period_start=draft.employer_period_start,
        employer_period_end=draft.employer_period_end,
        calculated_monthly_income=draft.calculated_monthly_income,
        overridden_monthly_income=draft.overridden_monthly_income,
        income_basis_note=draft.income_basis_note,
        employer_requests_refund=draft.employer_requests_refund,
        refund_amount_monthly=draft.refund_amount_monthly,
        naturalytelser_dropped_monthly=draft.naturalytelser_dropped_monthly,
    )


async def export_inntektsmelding_xml(
    db: AsyncSession,
    *,
    company: Company,
    draft_id: int,
    include_fnr: bool = False,
) -> tuple[str, str]:
    """Build NAV Inntektsmelding v1 XML and filename.

    Unmasked 11-digit ``fnr`` is included ONLY when ``include_fnr=True`` (human
    user with ``ledger:write``) and PII decryption is available; otherwise the
    employee's masked ``fnr_masked`` is emitted so agent keys never receive raw
    national IDs.
    """
    draft = await get_inntektsmelding_draft(db, company, draft_id)
    render_data = await _build_render_data(db, company, draft)

    fnr_is_masked = True
    fnr_val = draft.employee.fnr_masked
    if include_fnr and pii.is_pii_encryption_configured():
        fnr_val = pii.open_fnr(draft.employee.fnr_encrypted)
        fnr_is_masked = False

    xml_str = build_inntektsmelding_xml(
        render_data,
        employee_fnr_for_xml=fnr_val,
        fnr_is_masked=fnr_is_masked,
    )
    filename = f"inntektsmelding-{draft.id}-{draft.first_absence_day.isoformat()}.xml"
    return xml_str, filename


async def export_inntektsmelding_pdf(
    db: AsyncSession,
    *,
    company: Company,
    draft_id: int,
) -> tuple[bytes, str]:
    """Build pure-Python printable summary PDF (strictly zero ``fnr``) and filename."""
    draft = await get_inntektsmelding_draft(db, company, draft_id)
    render_data = await _build_render_data(db, company, draft)
    pdf_bytes = render_inntektsmelding_pdf(render_data)
    filename = f"inntektsmelding-{draft.id}-{draft.first_absence_day.isoformat()}.pdf"
    return pdf_bytes, filename


# --- 1-click NAV refund claim helper from approved absence ----------------------------


async def create_nav_refund_from_absence(
    db: AsyncSession,
    *,
    company: Company,
    absence_id: int,
    refund_amount: Decimal | None = None,
    feriepenger_refund_amount: Decimal = ZERO,
    booked_date: date | None = None,
    reference: str | None = None,
    note: str | None = None,
    user_id: int | None = None,
) -> tuple[AbsenceRecord, NavRefundClaim]:
    """Create and book a ``NavRefundClaim`` (1579/5800|5820 + AGA) from an approved absence."""
    record = await get_absence(db, company, absence_id)
    if record.status != AbsenceStatus.GODKJENT.value:
        raise AbsenceStateError(
            "fraværet må være godkjent før det kan opprettes et NAV-refusjonskrav"
        )
    if record.kind not in (AbsenceKind.SYKEMELDING.value, AbsenceKind.FORELDREPERMISJON.value):
        raise AbsenceStateError(
            "bare sykemelding og foreldrepermisjon kan kobles til et NAV-refusjonskrav"
        )
    if record.nav_period_days <= 0:
        raise AbsenceStateError(
            "fraværet har ingen dager utover 16-dagers arbeidsgiverperiode å kreve refusjon for"
        )
    if record.nav_refund_claim_id is not None:
        raise AbsenceStateError("det er allerede opprettet et NAV-refusjonskrav for dette fraværet")

    if record.kind == AbsenceKind.SYKEMELDING.value:
        nav_kind = NavRefundKind.SYKEPENGER.value
        period_from = record.start_date + timedelta(days=record.employer_period_days)
    else:
        nav_kind = NavRefundKind.FORELDREPENGER.value
        period_from = record.start_date
    period_to = record.end_date

    emp = await _load_employee(db, company, record.employee_id)
    resolved_refund: Decimal
    if refund_amount is not None:
        resolved_refund = quantize_money(refund_amount)
    else:
        income_res = await compute_three_month_income(db, company, emp, record.start_date)
        # G as it stood on the first day of the absence (sykmeldingstidspunktet,
        # folketrygdloven § 8-10), not the G of the year NAV's period starts in:
        # G changes on 1 May, and the employer period can carry a sykemelding
        # from December into a new year.
        monthly_cap = quantize_money(six_g_cap_on(record.start_date) / Decimal("12"))
        capped_monthly = min(income_res.monthly_income, monthly_cap)
        nav_workdays = count_norwegian_workdays(
            period_from, period_to, degree_percent=record.degree_percent
        )
        if capped_monthly <= ZERO or nav_workdays <= ZERO:
            raise InvalidAbsenceDataError(
                "kunne ikke beregne refusjonsbeløp automatisk — oppgi refusjonsbeløp manuelt"
            )
        resolved_refund = quantize_money(
            capped_monthly * nav_workdays / STANDARD_WORKDAYS_PER_MONTH
        )

    if resolved_refund <= ZERO:
        raise InvalidAbsenceDataError("refusjonsbeløpet må være større enn 0 kr")

    resolved_ref = (reference or "").strip()[:128] or f"FRAVAER-{record.id}"
    resolved_note = (note or "").strip()[:500] or (
        f"Automatisk opprettet fra fravær #{record.id} "
        f"({record.nav_period_days} NAV-dager, grad {record.degree_percent:.0f} %)"
    )

    claim = await nav_refund.create_nav_refund(
        db,
        company=company,
        employee_id=record.employee_id,
        kind=nav_kind,
        period_from=period_from,
        period_to=period_to,
        refund_amount=resolved_refund,
        feriepenger_refund_amount=feriepenger_refund_amount,
        booked_date=booked_date,
        reference=resolved_ref,
        note=resolved_note,
        user_id=user_id,
    )

    record.nav_refund_claim_id = claim.id
    await db.flush()
    logger.info(
        "Linked NAV refund claim %s to absence %s for company %s",
        claim.id,
        record.id,
        company.id,
    )
    updated = await get_absence(db, company, record.id)
    return updated, claim
