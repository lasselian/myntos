"""Comprehensive unit and HTTP API tests for Ferie og fravær + NAV Inntektsmelding.

Covers:
- Ferieloven § 5 (25 vs 31 statutory vacation days for age 60+) & § 7 (max 12 carryover days).
- Norwegian public holiday & weekend exclusion (Easter 2026, 17 May, graded % workdays).
- Overlap rejection for active absences, release after rejection/cancellation, and delete guards.
- Folketrygdloven § 8-19 16-calendar-day arbeidsgiverperiode (single spell, contiguous
  egenmelding + sykemelding chain, and reset after >= 16 days back at work).
- Statutory employer follow-up milestones (day 16, week 4, week 7, week 26, week 52).
- 1-click NavRefundClaim booking from an approved sick leave (1579 / 5800 + AGA).
- Folketrygdloven § 8-28 3-month average income calculation (both 3 posted payroll runs
  and clean fallback to Employment.monthly_salary when < 3 runs exist).
- NAV Inntektsmelding v1 XML (human unmasked vs agent key strictly masked fnr) and
  pure-Python summary PDF (strictly zero fnr).
- Strict cross-company 404 isolation across every sub-resource endpoint.
"""

from __future__ import annotations

import io
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from xml.etree import ElementTree as ET

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from pypdf import PdfReader

from myntos.core.config import get_settings
from myntos.domain.fravaer import models as fravaer_models  # noqa: F401  (registers tables)
from myntos.domain.fravaer import service as fravaer_service
from myntos.domain.fravaer.inntektsmelding import (
    INNTEKTSMELDING_NAMESPACE,
    InntektsmeldingRenderData,
    build_inntektsmelding_xml,
    render_inntektsmelding_pdf,
)
from tests.conftest import agent_header, register, write
from tests.test_cashflow_api import THIS_YEAR, create_company


def _make_valid_fnr(dd: int, mm: int, yy: int, ind: int) -> str:
    """Construct a mod-11 valid 11-digit Norwegian fnr for tests."""
    w1 = (3, 7, 6, 1, 8, 9, 4, 5, 2)
    w2 = (5, 4, 3, 2, 7, 6, 5, 4, 3, 2)
    for seq in range(ind, 1000):
        base = f"{dd:02d}{mm:02d}{yy:02d}{seq:03d}"
        d = [int(c) for c in base]
        k1 = 11 - (sum(a * b for a, b in zip(d, w1, strict=True)) % 11)
        if k1 == 11:
            k1 = 0
        if k1 == 10:
            continue
        k2 = 11 - (sum(a * b for a, b in zip([*d, k1], w2, strict=True)) % 11)
        if k2 == 11:
            k2 = 0
        if k2 == 10:
            continue
        return f"{base}{k1}{k2}"
    raise AssertionError("could not construct valid fnr")


# Born 1990-04-12 (under 60 in 2026) and born 1966-03-10 (turns 60 in 2026).
FNR_YOUNG = _make_valid_fnr(12, 4, 90, 200)
FNR_SENIOR = _make_valid_fnr(10, 3, 66, 200)
FNR_OTHER = _make_valid_fnr(21, 8, 85, 300)


@pytest.fixture
def payroll_pii_key(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("PAYROLL_PII_ENCRYPTION_KEY", key)
    get_settings.cache_clear()
    yield key
    get_settings.cache_clear()


@pytest.fixture
def fravaer_client(client: TestClient) -> TestClient:
    """Return the standard test client (fravaer router & errors are wired in router/errors.py)."""
    return client


def _setup_employee(
    client: TestClient,
    company_id: int,
    *,
    full_name: str,
    fnr: str,
    birth_date: str | None = None,
    monthly_salary: str = "54000.00",
) -> int:
    payload: dict[str, object] = {"full_name": full_name, "fnr": fnr}
    if birth_date is not None:
        payload["birth_date"] = birth_date
    emp_res = write(client, "POST", f"/api/v1/companies/{company_id}/lonn/ansatte", json=payload)
    assert emp_res.status_code == 201, emp_res.text
    emp_id = int(emp_res.json()["id"])

    af_res = write(
        client,
        "POST",
        f"/api/v1/companies/{company_id}/lonn/ansatte/{emp_id}/arbeidsforhold",
        json={"start_date": f"{THIS_YEAR}-01-01", "monthly_salary": monthly_salary},
    )
    assert af_res.status_code == 201, af_res.text

    tc_res = write(
        client,
        "PUT",
        f"/api/v1/companies/{company_id}/lonn/ansatte/{emp_id}/skattekort",
        json={"skattekort_type": "prosentkort", "year": THIS_YEAR, "prosent": "30.00"},
    )
    assert tc_res.status_code == 200, tc_res.text
    return emp_id


# --- Pure unit tests ------------------------------------------------------------------


def test_statutory_vacation_days_age_60_plus_rule() -> None:
    assert fravaer_service.default_statutory_vacation_days(None, 2026) == 25
    assert fravaer_service.default_statutory_vacation_days(date(1967, 1, 1), 2026) == 25
    # Turns 60 in 2026 (even on Dec 31!) -> 31 statutory days per ferieloven § 5 (2).
    assert fravaer_service.default_statutory_vacation_days(date(1966, 12, 31), 2026) == 31
    assert fravaer_service.default_statutory_vacation_days(date(1960, 5, 1), 2026) == 31


def test_norwegian_holiday_workday_counter_and_grading() -> None:
    # Easter 2026: Easter Sunday = 2026-04-05.
    # Mon 2026-03-30 .. Mon 2026-04-06 contains:
    #   Mar 30 (Mon), Mar 31 (Tue), Apr 1 (Wed) = 3 business days
    #   Apr 2 (Skjærtorsdag), Apr 3 (Langfredag), Apr 4 (Sat), Apr 5 (Sun), Apr 6 (2. påskedag)
    assert fravaer_service.count_norwegian_workdays(date(2026, 3, 30), date(2026, 4, 6)) == Decimal(
        "3.00"
    )

    # 50 % graded sick leave over the same period -> 1.50 workdays.
    assert fravaer_service.count_norwegian_workdays(
        date(2026, 3, 30), date(2026, 4, 6), degree_percent=Decimal("50.00")
    ) == Decimal("1.50")

    # Week containing 1 May 2026 (Friday): Mon Apr 27 .. Fri May 1 -> 4 workdays.
    assert fravaer_service.count_norwegian_workdays(date(2026, 4, 27), date(2026, 5, 1)) == Decimal(
        "4.00"
    )

    # Pure weekend -> 0.00 workdays.
    assert fravaer_service.count_norwegian_workdays(
        date(2026, 5, 16), date(2026, 5, 17)
    ) == Decimal("0.00")


def test_sick_leave_followup_milestones_and_statuses() -> None:
    first_day = date(2026, 1, 1)
    # As of 2026-01-25 (day 25):
    # - day 16 (Jan 16): forfalt (-9d)
    # - week 4 (Jan 29): snart (+4d)
    # - week 7 (Feb 19): kommende (+25d)
    # - week 26 (Jul 2): kommende
    # - week 52 (Dec 31): kommende
    milestones = fravaer_service.build_sick_leave_milestones(first_day, date(2026, 1, 25))
    by_code = {m.code: m for m in milestones}
    assert by_code["arbeidsgiverperiode_slutt"].due_date == date(2026, 1, 16)
    assert by_code["arbeidsgiverperiode_slutt"].status == "forfalt"
    assert by_code["oppfolgingsplan_uke_4"].due_date == date(2026, 1, 29)
    assert by_code["oppfolgingsplan_uke_4"].status == "snart"
    assert by_code["dialogmote_1_uke_7"].due_date == date(2026, 2, 19)
    assert by_code["dialogmote_1_uke_7"].status == "kommende"
    assert by_code["dialogmote_2_uke_26"].due_date == date(2026, 7, 2)
    assert by_code["maksdato_sykepenger_uke_52"].due_date == date(2026, 12, 31)


def test_inntektsmelding_6g_cap_uses_grunnbelop_on_first_absence_day() -> None:
    def cap(first_absence_day: date) -> Decimal:
        return InntektsmeldingRenderData(
            draft_id=1,
            company_name="Nordlys Verksted AS",
            company_orgnr="910000012",
            underenhet_orgnr="910000020",
            company_address="Storgata 1, 0155 Oslo",
            employee_name="Kari Nordmann",
            employee_number="104",
            arbeidsforhold_id="AF-104",
            fte_percent=Decimal("100.00"),
            ytelse="sykepenger",
            status="klar",
            first_absence_day=first_absence_day,
            employer_period_start=first_absence_day,
            employer_period_end=first_absence_day,
            calculated_monthly_income=Decimal("90000.00"),
            overridden_monthly_income=None,
            income_basis_note="",
            employer_requests_refund=True,
            refund_amount_monthly=Decimal("90000.00"),
            naturalytelser_dropped_monthly=Decimal("0.00"),
        ).monthly_6g_cap

    # Folketrygdloven § 8-10: 6G at sykmeldingstidspunktet. G changes on 1 May,
    # so April 2026 is still 6 x 130 160 / 12 and May is 6 x 136 549 / 12.
    assert cap(date(2026, 4, 1)) == Decimal("65080.00")
    assert cap(date(2026, 5, 1)) == Decimal("68274.50")


def test_inntektsmelding_xml_and_pdf_render_zero_fnr_in_pdf() -> None:
    data = InntektsmeldingRenderData(
        draft_id=7,
        company_name="Nordlys Verksted AS",
        company_orgnr="910000012",
        underenhet_orgnr="910000020",
        company_address="Storgata 1, 0155 Oslo",
        employee_name="Kari Nordmann",
        employee_number="104",
        arbeidsforhold_id="AF-104",
        fte_percent=Decimal("100.00"),
        ytelse="sykepenger",
        status="klar",
        first_absence_day=date(2026, 4, 1),
        employer_period_start=date(2026, 4, 1),
        employer_period_end=date(2026, 4, 16),
        calculated_monthly_income=Decimal("52500.00"),
        overridden_monthly_income=None,
        income_basis_note="Gjennomsnitt siste 3 kalendermåneder.",
        employer_requests_refund=True,
        refund_amount_monthly=Decimal("52500.00"),
        naturalytelser_dropped_monthly=Decimal("500.00"),
    )

    xml_str = build_inntektsmelding_xml(data, employee_fnr_for_xml=FNR_YOUNG, fnr_is_masked=False)
    root = ET.fromstring(xml_str)  # noqa: S314 - parsing XML generated in this test
    ns = {"im": INNTEKTSMELDING_NAMESPACE}
    assert root.findtext("im:Skjemainnhold/im:ytelse", namespaces=ns) == "Sykepenger"
    assert root.findtext("im:Skjemainnhold/im:arbeidstakerFnr", namespaces=ns) == FNR_YOUNG
    assert (
        root.findtext("im:Skjemainnhold/im:arbeidsgiver/im:virksomhetsnummer", namespaces=ns)
        == "910000020"
    )
    assert (
        root.findtext(
            "im:Skjemainnhold/im:arbeidsforhold/im:beregnetInntekt/im:beloep", namespaces=ns
        )
        == "52500.00"
    )
    assert (
        root.findtext("im:Skjemainnhold/im:refusjon/im:refusjonsbeloepPrMnd", namespaces=ns)
        == "52500.00"
    )
    assert (
        root.findtext(
            "im:Skjemainnhold/im:opphoerAvNaturalytelseListe/im:opphoerAvNaturalytelse/im:beloepPrMnd",
            namespaces=ns,
        )
        == "500.00"
    )

    pdf_bytes = render_inntektsmelding_pdf(data)
    assert pdf_bytes.startswith(b"%PDF-")
    reader = PdfReader(io.BytesIO(pdf_bytes))
    assert not reader.is_encrypted
    text = "\n".join(page.extract_text() or "" for page in reader.pages)
    assert "INNTEKTSMELDING TIL NAV" in text
    assert "Kari Nordmann" in text
    assert "52 500,00" in text
    # Strict GDPR guarantee: zero fnr (full or prefix) in PDF.
    assert FNR_YOUNG not in text
    assert FNR_YOUNG[:6] not in text


# --- End-to-end API tests -------------------------------------------------------------


def test_vacation_balances_carryover_approvals_and_overlap_rules(
    fravaer_client: TestClient, payroll_pii_key: str
) -> None:
    del payroll_pii_key
    session = register(fravaer_client, "ferie-api@example.no")
    org_id = session["memberships"][0]["organization_id"]
    company = create_company(fravaer_client, org_id, orgnr="910000012", name="Ferie Test AS")
    cid = int(company["id"])

    young_id = _setup_employee(
        fravaer_client,
        cid,
        full_name="Ola Ung",
        fnr=FNR_YOUNG,
        birth_date="1990-04-12",
    )
    senior_id = _setup_employee(
        fravaer_client,
        cid,
        full_name="Berit Senior",
        fnr=FNR_SENIOR,
        birth_date="1966-03-10",
    )

    # Check initial balances for 2026: 25 days for young, 31 days for age 60+.
    bal_res = fravaer_client.get(f"/api/v1/companies/{cid}/fravaer/feriesaldo?year=2026")
    assert bal_res.status_code == 200, bal_res.text
    by_emp = {b["employee_id"]: b for b in bal_res.json()["balances"]}
    assert by_emp[young_id]["statutory_days"] == 25
    assert by_emp[young_id]["is_age_60_plus"] is False
    assert by_emp[senior_id]["statutory_days"] == 31
    assert by_emp[senior_id]["is_age_60_plus"] is True

    # Carryover > 12 working days rejected (ferieloven § 7).
    bad_carry = write(
        fravaer_client,
        "PUT",
        f"/api/v1/companies/{cid}/fravaer/feriesaldo",
        json={"employee_id": young_id, "year": 2026, "transferred_days": 13},
    )
    assert bad_carry.status_code == 422

    # Save valid carryover (10 days) + 2 extra days -> 37 total available.
    upd = write(
        fravaer_client,
        "PUT",
        f"/api/v1/companies/{cid}/fravaer/feriesaldo",
        json={"employee_id": young_id, "year": 2026, "transferred_days": 10, "extra_days": 2},
    )
    assert upd.status_code == 200, upd.text
    assert upd.json()["entitled_days"] == 27
    assert upd.json()["transferred_days"] == 10
    assert upd.json()["total_available_days"] == "37.00"
    assert upd.json()["remaining_days"] == "37.00"

    # Request Easter 2026 vacation (Mar 30 - Apr 6 -> 3 Norwegian business days!).
    req = write(
        fravaer_client,
        "POST",
        f"/api/v1/companies/{cid}/fravaer/registreringer",
        json={
            "employee_id": young_id,
            "kind": "ferie",
            "start_date": "2026-03-30",
            "end_date": "2026-04-06",
            "notes": "Påskeferie",
        },
    )
    assert req.status_code == 201, req.text
    abs_id = int(req.json()["id"])
    assert req.json()["workdays"] == "3.00"
    assert req.json()["status"] == "sokt"

    # Overlapping absence for same employee is refused with 409 absence_overlap.
    overlap = write(
        fravaer_client,
        "POST",
        f"/api/v1/companies/{cid}/fravaer/registreringer",
        json={
            "employee_id": young_id,
            "kind": "ferie",
            "start_date": "2026-04-01",
            "end_date": "2026-04-08",
        },
    )
    assert overlap.status_code == 409, overlap.text
    assert overlap.json()["code"] == "absence_overlap"

    # Pending vacation appears in planned_days (3.00) and reduces remaining_days (34.00).
    bal_pending = fravaer_client.get(f"/api/v1/companies/{cid}/fravaer/feriesaldo?year=2026").json()
    y_bal = next(b for b in bal_pending["balances"] if b["employee_id"] == young_id)
    assert y_bal["planned_days"] == "3.00"
    assert y_bal["used_days"] == "0.00"
    assert y_bal["remaining_days"] == "34.00"

    # Approve vacation -> moves from planned_days to used_days!
    appr = write(
        fravaer_client,
        "POST",
        f"/api/v1/companies/{cid}/fravaer/registreringer/{abs_id}/godkjenn",
    )
    assert appr.status_code == 200, appr.text
    assert appr.json()["status"] == "godkjent"
    assert appr.json()["approved_at"] is not None

    bal_appr = fravaer_client.get(f"/api/v1/companies/{cid}/fravaer/feriesaldo?year=2026").json()
    y_bal2 = next(b for b in bal_appr["balances"] if b["employee_id"] == young_id)
    assert y_bal2["used_days"] == "3.00"
    assert y_bal2["planned_days"] == "0.00"
    assert y_bal2["remaining_days"] == "34.00"

    # Approved absence cannot be deleted directly (409 absence_state).
    del_appr = write(
        fravaer_client, "DELETE", f"/api/v1/companies/{cid}/fravaer/registreringer/{abs_id}"
    )
    assert del_appr.status_code == 409
    assert del_appr.json()["code"] == "absence_state"

    # Create another request and reject it -> frees the dates for a new request.
    req2 = write(
        fravaer_client,
        "POST",
        f"/api/v1/companies/{cid}/fravaer/registreringer",
        json={
            "employee_id": young_id,
            "kind": "ferie",
            "start_date": "2026-07-06",
            "end_date": "2026-07-10",
        },
    )
    assert req2.status_code == 201
    abs2_id = int(req2.json()["id"])

    rej = write(
        fravaer_client,
        "POST",
        f"/api/v1/companies/{cid}/fravaer/registreringer/{abs2_id}/avvis",
        json={"reason": "Må koordineres med drift"},
    )
    assert rej.status_code == 200
    assert rej.json()["status"] == "avslatt"
    assert rej.json()["rejection_reason"] == "Må koordineres med drift"

    # Same dates now allowed again after rejection.
    req3 = write(
        fravaer_client,
        "POST",
        f"/api/v1/companies/{cid}/fravaer/registreringer",
        json={
            "employee_id": young_id,
            "kind": "ferie",
            "start_date": "2026-07-06",
            "end_date": "2026-07-10",
        },
    )
    assert req3.status_code == 201
    # Pending request can be deleted cleanly (204).
    del_ok = write(
        fravaer_client,
        "DELETE",
        f"/api/v1/companies/{cid}/fravaer/registreringer/{req3.json()['id']}",
    )
    assert del_ok.status_code == 204


def test_sick_leave_16_day_period_followups_and_nav_refund_link(
    fravaer_client: TestClient, payroll_pii_key: str
) -> None:
    del payroll_pii_key
    session = register(fravaer_client, "syk-api@example.no")
    org_id = session["memberships"][0]["organization_id"]
    company = create_company(fravaer_client, org_id, orgnr="910000012", name="Sykefravær AS")
    cid = int(company["id"])

    emp_id = _setup_employee(
        fravaer_client,
        cid,
        full_name="Marte Sykmeldt",
        fnr=FNR_YOUNG,
        monthly_salary="55000.00",
    )

    # 1) 3-day egenmelding: Jan 5..7 -> employer_period_days = 3, nav_period_days = 0.
    eg = write(
        fravaer_client,
        "POST",
        f"/api/v1/companies/{cid}/fravaer/registreringer",
        json={
            "employee_id": emp_id,
            "kind": "egenmelding",
            "start_date": f"{THIS_YEAR}-01-05",
            "end_date": f"{THIS_YEAR}-01-07",
        },
    )
    assert eg.status_code == 201, eg.text
    assert eg.json()["employer_period_days"] == 3
    assert eg.json()["nav_period_days"] == 0

    # 2) Contiguous sykemelding starting next day Jan 8..Jan 27 (20 calendar days):
    #    13 remaining employer days (3 + 13 = 16) and 7 NAV days!
    syk = write(
        fravaer_client,
        "POST",
        f"/api/v1/companies/{cid}/fravaer/registreringer",
        json={
            "employee_id": emp_id,
            "kind": "sykemelding",
            "start_date": f"{THIS_YEAR}-01-08",
            "end_date": f"{THIS_YEAR}-01-27",
        },
    )
    assert syk.status_code == 201, syk.text
    syk_id = int(syk.json()["id"])
    assert syk.json()["employer_period_days"] == 13
    assert syk.json()["nav_period_days"] == 7

    # 3) New sick leave after >= 16 calendar days back at work (Feb 15 -> 18 full days gap):
    #    starts a fresh 16-day employer period!
    syk_later = write(
        fravaer_client,
        "POST",
        f"/api/v1/companies/{cid}/fravaer/registreringer",
        json={
            "employee_id": emp_id,
            "kind": "sykemelding",
            "start_date": f"{THIS_YEAR}-02-15",
            "end_date": f"{THIS_YEAR}-03-11",  # 25 calendar days
        },
    )
    assert syk_later.status_code == 201, syk_later.text
    assert syk_later.json()["employer_period_days"] == 16
    assert syk_later.json()["nav_period_days"] == 9

    # 4) Follow-up milestones as of Jan 25 (day 21 of the Jan 5 spell):
    #    day 16 (Jan 20) is forfalt; week 4 (Feb 2) is kommende (+8d).
    fu = fravaer_client.get(f"/api/v1/companies/{cid}/fravaer/oppfolging?as_of={THIS_YEAR}-01-25")
    assert fu.status_code == 200, fu.text
    fu_body = fu.json()
    assert len(fu_body["cases"]) == 1
    case = fu_body["cases"][0]
    assert case["first_absence_day"] == f"{THIS_YEAR}-01-05"
    assert case["days_sick"] == 21
    assert case["requires_inntektsmelding"] is True
    assert fu_body["overdue_milestone_count"] == 1
    codes = [m["code"] for m in case["milestones"]]
    assert codes == [
        "arbeidsgiverperiode_slutt",
        "oppfolgingsplan_uke_4",
        "dialogmote_1_uke_7",
        "dialogmote_2_uke_26",
        "maksdato_sykepenger_uke_52",
    ]

    # 5) 1-click NAV refund claim requires approval first (409 before approval).
    nav_before = write(
        fravaer_client,
        "POST",
        f"/api/v1/companies/{cid}/fravaer/registreringer/{syk_id}/nav-refusjon",
        json={},
    )
    assert nav_before.status_code == 409
    assert nav_before.json()["code"] == "absence_state"

    # Approve and create NAV refund claim -> books LONN voucher (1579/5800 + AGA).
    assert (
        write(
            fravaer_client,
            "POST",
            f"/api/v1/companies/{cid}/fravaer/registreringer/{syk_id}/godkjenn",
        ).status_code
        == 200
    )
    nav_ok = write(
        fravaer_client,
        "POST",
        f"/api/v1/companies/{cid}/fravaer/registreringer/{syk_id}/nav-refusjon",
        json={"booked_date": f"{THIS_YEAR}-01-27"},
    )
    assert nav_ok.status_code == 201, nav_ok.text
    nav_body = nav_ok.json()
    assert nav_body["kind"] == "sykepenger"
    assert nav_body["period_from"] == f"{THIS_YEAR}-01-21"  # Jan 8 + 13 employer days
    assert nav_body["period_to"] == f"{THIS_YEAR}-01-27"
    assert Decimal(nav_body["refund_amount"]) > Decimal("0")
    assert Decimal(nav_body["aga_refund_amount"]) > Decimal("0")
    assert nav_body["accrual_voucher_id"] is not None
    assert nav_body["absence"]["nav_refund_claim_id"] == nav_body["nav_refund_claim_id"]

    # Duplicate NAV refund claim on same absence is refused (409 absence_state).
    nav_dup = write(
        fravaer_client,
        "POST",
        f"/api/v1/companies/{cid}/fravaer/registreringer/{syk_id}/nav-refusjon",
        json={},
    )
    assert nav_dup.status_code == 409
    assert nav_dup.json()["code"] == "absence_state"


def test_inntektsmelding_3_month_calculation_fallback_and_gdpr_exports(
    fravaer_client: TestClient, payroll_pii_key: str
) -> None:
    del payroll_pii_key
    session = register(fravaer_client, "im-api@example.no")
    org_id = session["memberships"][0]["organization_id"]
    company = create_company(fravaer_client, org_id, orgnr="910000012", name="Inntekt AS")
    cid = int(company["id"])

    emp_id = _setup_employee(
        fravaer_client,
        cid,
        full_name="Per Lønnsmottaker",
        fnr=FNR_YOUNG,
        monthly_salary="50000.00",
    )

    # Case 1: Fewer than 3 posted payroll runs -> clean fallback to Employment.monthly_salary!
    fb_res = write(
        fravaer_client,
        "POST",
        f"/api/v1/companies/{cid}/fravaer/inntektsmelding",
        json={
            "employee_id": emp_id,
            "ytelse": "sykepenger",
            "first_absence_day": f"{THIS_YEAR}-04-10",
        },
    )
    assert fb_res.status_code == 201, fb_res.text
    fb = fb_res.json()
    assert fb["calculated_monthly_income"] == "50000.00"
    assert fb["effective_monthly_income"] == "50000.00"
    assert fb["employer_period_start"] == f"{THIS_YEAR}-04-10"
    assert fb["employer_period_end"] == f"{THIS_YEAR}-04-25"
    assert fb["refund_amount_monthly"] == "50000.00"
    assert "0 av 3" in fb["income_basis_note"]

    # Case 2: Post 3 monthly payroll runs (Jan: 50k, Feb: 53k with bonus, Mar: 56k with bonus)
    # -> 3-month average = (50 000 + 53 000 + 56 000) / 3 = 53 000.00 kr!
    for month, bonus in ((1, "0.00"), (2, "3000.00"), (3, "6000.00")):
        run_res = write(
            fravaer_client,
            "POST",
            f"/api/v1/companies/{cid}/lonn/kjoringer",
            json={
                "year": THIS_YEAR,
                "month": month,
                "payday": f"{THIS_YEAR}-{month:02d}-25",
                "overrides": [{"employee_id": emp_id, "base_salary": "50000.00", "bonus": bonus}],
            },
        )
        assert run_res.status_code == 201, run_res.text
        run_id = int(run_res.json()["id"])
        post_res = write(
            fravaer_client,
            "POST",
            f"/api/v1/companies/{cid}/lonn/kjoringer/{run_id}/bokfor",
        )
        assert post_res.status_code == 200, post_res.text

    avg_res = write(
        fravaer_client,
        "POST",
        f"/api/v1/companies/{cid}/fravaer/inntektsmelding",
        json={
            "employee_id": emp_id,
            "ytelse": "sykepenger",
            "first_absence_day": f"{THIS_YEAR}-04-10",
            "naturalytelser_dropped_monthly": "450.00",
        },
    )
    assert avg_res.status_code == 201, avg_res.text
    draft = avg_res.json()
    draft_id = int(draft["id"])
    assert draft["calculated_monthly_income"] == "53000.00"
    assert draft["effective_monthly_income"] == "53000.00"
    assert draft["refund_amount_monthly"] == "53000.00"
    assert draft["naturalytelser_dropped_monthly"] == "450.00"
    assert "siste 3 kalendermåneder" in draft["income_basis_note"]

    # Update draft status to 'klar' and override monthly income.
    patch_res = write(
        fravaer_client,
        "PATCH",
        f"/api/v1/companies/{cid}/fravaer/inntektsmelding/{draft_id}",
        json={"overridden_monthly_income": "54000.00", "status": "klar"},
    )
    assert patch_res.status_code == 200, patch_res.text
    assert patch_res.json()["effective_monthly_income"] == "54000.00"
    assert patch_res.json()["status"] == "klar"

    # Human download of XML includes 11-digit fnr ready for Altinn manual upload.
    xml_human = fravaer_client.get(
        f"/api/v1/companies/{cid}/fravaer/inntektsmelding/{draft_id}/xml"
    )
    assert xml_human.status_code == 200
    assert "application/xml" in xml_human.headers["content-type"]
    assert FNR_YOUNG in xml_human.text
    assert "<beloep>54000.00</beloep>" in xml_human.text

    # Agent key (read scope) download of XML MUST mask fnr (never leaks plaintext fnr!).
    key_hdr = agent_header(fravaer_client, cid, scopes=("read",))
    xml_agent = fravaer_client.get(
        f"/api/v1/companies/{cid}/fravaer/inntektsmelding/{draft_id}/xml",
        headers=key_hdr,
    )
    assert xml_agent.status_code == 200
    assert FNR_YOUNG not in xml_agent.text
    assert f"{FNR_YOUNG[:6]} *****" in xml_agent.text

    # PDF download is valid PDF and contains ZERO fnr (neither full nor masked).
    pdf_res = fravaer_client.get(
        f"/api/v1/companies/{cid}/fravaer/inntektsmelding/{draft_id}/pdf",
        headers=key_hdr,
    )
    assert pdf_res.status_code == 200
    assert pdf_res.headers["content-type"] == "application/pdf"
    reader = PdfReader(io.BytesIO(pdf_res.content))
    pdf_text = "\n".join(page.extract_text() or "" for page in reader.pages)
    assert "INNTEKTSMELDING TIL NAV" in pdf_text
    assert "54 000,00" in pdf_text
    assert FNR_YOUNG not in pdf_text
    assert FNR_YOUNG[:6] not in pdf_text


def test_cross_company_404_isolation(fravaer_client: TestClient, payroll_pii_key: str) -> None:
    """Every fravær and Inntektsmelding route returns 404 when probing another company's IDs."""
    del payroll_pii_key
    session = register(fravaer_client, "iso-fravaer@example.no")
    org_id = session["memberships"][0]["organization_id"]
    comp_a = create_company(fravaer_client, org_id, orgnr="910000012", name="Selskap A AS")
    comp_b = create_company(fravaer_client, org_id, orgnr="910000020", name="Selskap B AS")
    cid_a = int(comp_a["id"])
    cid_b = int(comp_b["id"])

    emp_a = _setup_employee(fravaer_client, cid_a, full_name="Ansatt A", fnr=FNR_OTHER)
    abs_a = write(
        fravaer_client,
        "POST",
        f"/api/v1/companies/{cid_a}/fravaer/registreringer",
        json={
            "employee_id": emp_a,
            "kind": "sykemelding",
            "start_date": f"{THIS_YEAR}-05-01",
            "end_date": f"{THIS_YEAR}-05-25",
        },
    ).json()
    abs_a_id = int(abs_a["id"])

    im_a = write(
        fravaer_client,
        "POST",
        f"/api/v1/companies/{cid_a}/fravaer/inntektsmelding",
        json={
            "employee_id": emp_a,
            "absence_record_id": abs_a_id,
            "ytelse": "sykepenger",
        },
    ).json()
    im_a_id = int(im_a["id"])

    # Company B cannot read, edit, delete, approve, reject, refund, or export Company A's records.
    assert (
        fravaer_client.get(
            f"/api/v1/companies/{cid_b}/fravaer/registreringer/{abs_a_id}"
        ).status_code
        == 404
    )
    assert (
        write(
            fravaer_client,
            "PATCH",
            f"/api/v1/companies/{cid_b}/fravaer/registreringer/{abs_a_id}",
            json={"notes": "probe"},
        ).status_code
        == 404
    )
    assert (
        write(
            fravaer_client,
            "DELETE",
            f"/api/v1/companies/{cid_b}/fravaer/registreringer/{abs_a_id}",
        ).status_code
        == 404
    )
    assert (
        write(
            fravaer_client,
            "POST",
            f"/api/v1/companies/{cid_b}/fravaer/registreringer/{abs_a_id}/godkjenn",
        ).status_code
        == 404
    )
    assert (
        write(
            fravaer_client,
            "POST",
            f"/api/v1/companies/{cid_b}/fravaer/registreringer/{abs_a_id}/avvis",
            json={"reason": "probe"},
        ).status_code
        == 404
    )
    assert (
        write(
            fravaer_client,
            "POST",
            f"/api/v1/companies/{cid_b}/fravaer/registreringer/{abs_a_id}/nav-refusjon",
            json={},
        ).status_code
        == 404
    )
    assert (
        write(
            fravaer_client,
            "PUT",
            f"/api/v1/companies/{cid_b}/fravaer/feriesaldo",
            json={"employee_id": emp_a, "year": THIS_YEAR, "transferred_days": 5},
        ).status_code
        == 404
    )
    assert (
        fravaer_client.get(
            f"/api/v1/companies/{cid_b}/fravaer/inntektsmelding/{im_a_id}"
        ).status_code
        == 404
    )
    assert (
        write(
            fravaer_client,
            "PATCH",
            f"/api/v1/companies/{cid_b}/fravaer/inntektsmelding/{im_a_id}",
            json={"status": "klar"},
        ).status_code
        == 404
    )
    assert (
        fravaer_client.get(
            f"/api/v1/companies/{cid_b}/fravaer/inntektsmelding/{im_a_id}/xml"
        ).status_code
        == 404
    )
    assert (
        fravaer_client.get(
            f"/api/v1/companies/{cid_b}/fravaer/inntektsmelding/{im_a_id}/pdf"
        ).status_code
        == 404
    )


def test_patch_edit_cancel_and_agent_key_scopes(
    fravaer_client: TestClient, payroll_pii_key: str
) -> None:
    """Verify PATCH editing, cancellation, and agent key scope gates on fravær routes."""
    del payroll_pii_key
    session = register(fravaer_client, "patch-scope@example.no")
    org_id = session["memberships"][0]["organization_id"]
    company = create_company(fravaer_client, org_id, orgnr="910000012", name="Scope AS")
    cid = int(company["id"])

    emp_id = _setup_employee(
        fravaer_client, cid, full_name="Siri Ansatt", fnr=FNR_YOUNG, monthly_salary="48000.00"
    )

    # Create a 5-day vacation request, then PATCH end_date -> recalculates workdays cleanly.
    created = write(
        fravaer_client,
        "POST",
        f"/api/v1/companies/{cid}/fravaer/registreringer",
        json={
            "employee_id": emp_id,
            "kind": "ferie",
            "start_date": "2026-08-03",
            "end_date": "2026-08-07",
        },
    )
    assert created.status_code == 201
    abs_id = int(created.json()["id"])
    assert created.json()["workdays"] == "5.00"

    edited = write(
        fravaer_client,
        "PATCH",
        f"/api/v1/companies/{cid}/fravaer/registreringer/{abs_id}",
        json={"end_date": "2026-08-05", "notes": "Kortet ned til 3 dager"},
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["workdays"] == "3.00"
    assert edited.json()["notes"] == "Kortet ned til 3 dager"

    # Approve and then cancel via PATCH -> releases vacation balance!
    assert (
        write(
            fravaer_client,
            "POST",
            f"/api/v1/companies/{cid}/fravaer/registreringer/{abs_id}/godkjenn",
        ).status_code
        == 200
    )
    cancelled = write(
        fravaer_client,
        "PATCH",
        f"/api/v1/companies/{cid}/fravaer/registreringer/{abs_id}",
        json={"status": "kansellert"},
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "kansellert"

    bal = fravaer_client.get(f"/api/v1/companies/{cid}/fravaer/feriesaldo?year=2026").json()
    assert bal["balances"][0]["used_days"] == "0.00"
    assert bal["balances"][0]["remaining_days"] == "25.00"

    # Agent key with only `read` scope can read all GET endpoints but is refused on writes.
    read_hdr = agent_header(fravaer_client, cid, scopes=("read",))
    assert (
        fravaer_client.get(
            f"/api/v1/companies/{cid}/fravaer/feriesaldo?year=2026", headers=read_hdr
        ).status_code
        == 200
    )
    assert (
        fravaer_client.get(
            f"/api/v1/companies/{cid}/fravaer/registreringer", headers=read_hdr
        ).status_code
        == 200
    )
    assert (
        fravaer_client.get(
            f"/api/v1/companies/{cid}/fravaer/oppfolging", headers=read_hdr
        ).status_code
        == 200
    )
    assert (
        fravaer_client.get(
            f"/api/v1/companies/{cid}/fravaer/inntektsmelding", headers=read_hdr
        ).status_code
        == 200
    )
    refused_write = fravaer_client.post(
        f"/api/v1/companies/{cid}/fravaer/registreringer",
        json={
            "employee_id": emp_id,
            "kind": "ferie",
            "start_date": "2026-09-07",
            "end_date": "2026-09-11",
        },
        headers=read_hdr,
    )
    assert refused_write.status_code == 403
    assert refused_write.json()["code"] == "missing_scope"
