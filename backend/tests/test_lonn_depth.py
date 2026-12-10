"""Tests for Wave 6 Norwegian Payroll Depth (#72): naturalytelser, utleggstrekk,
custom pay codes (lønnsarter), styrehonorar/frilanser/kår, and Ansattportal (/min-lonn/).
"""

from __future__ import annotations

import io
from collections.abc import Iterator
from decimal import Decimal

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from pypdf import PdfReader

from myntos.core.config import get_settings
from myntos.domain.lonn import benefits
from myntos.domain.lonn.errors import InvalidPayrollDataError
from tests.conftest import (
    PASSWORD,
    agent_header,
    join_company,
    register,
    write,
)
from tests.test_cashflow_api import THIS_YEAR, create_company
from tests.test_lonn import TENOR_FNR_1, TENOR_FNR_2


@pytest.fixture
def payroll_pii_key(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("PAYROLL_PII_ENCRYPTION_KEY", key)
    get_settings.cache_clear()
    yield key
    get_settings.cache_clear()


@pytest.fixture
def portal_client(client: TestClient) -> TestClient:
    """Return the standard test client (ansattportal router is wired in router.py)."""
    return client


def _login(client: TestClient, email: str) -> None:
    resp = write(client, "POST", "/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert resp.status_code == 200, resp.text


# --- Pure unit tests: 2026 EKOM, firmabil, utleggstrekk debt capping --------------------


def test_2026_ekom_and_firmabil_statutory_calculations() -> None:
    # EKOM: 2026 cap 4 392 kr/yr = 366.00 kr/mo.
    assert benefits.compute_ekom_monthly_value() == Decimal("366.00")
    assert benefits.compute_ekom_monthly_value(Decimal("250.00")) == Decimal("250.00")
    assert benefits.compute_ekom_monthly_value(Decimal("900.00")) == Decimal("366.00")
    with pytest.raises(InvalidPayrollDataError):
        benefits.compute_ekom_monthly_value(Decimal("-1.00"))

    # Firmabil below 362 300 kr bracket (30 %): 300 000 * 0.30 = 90 000 / 12 = 7 500.00 kr/mo.
    assert benefits.compute_firmabil_annual_value(Decimal("300000.00"), year=2026) == Decimal(
        "90000.00"
    )
    assert benefits.compute_firmabil_monthly_value(Decimal("300000.00"), year=2026) == Decimal(
        "7500.00"
    )

    # Firmabil above 362 300 kr bracket (30 % up to 362 300 + 20 % above):
    # 362 300 * 0.30 = 108 690.00; (500 000 - 362 300) * 0.20 = 27 540.00 => 136 230.00 / yr.
    assert benefits.compute_firmabil_annual_value(
        Decimal("500000.00"), car_first_reg_year=2025, year=2026
    ) == Decimal("136230.00")
    assert benefits.compute_firmabil_monthly_value(
        Decimal("500000.00"), car_first_reg_year=2025, year=2026
    ) == Decimal("11352.50")

    # Car older than 3 years per 1 Jan 2026 (first registered 2022 -> 2026 - 2022 = 4 > 3):
    # 75 % of 400 000 = 300 000 => 30 % = 90 000 / yr = 7 500.00 / mo.
    assert benefits.compute_firmabil_monthly_value(
        Decimal("400000.00"), car_first_reg_year=2022, year=2026
    ) == Decimal("7500.00")
    # Registered 2023 -> 2026 - 2023 = 3 (not older than 3 years -> 100 % basis).
    assert benefits.compute_firmabil_annual_value(
        Decimal("400000.00"), car_first_reg_year=2023, year=2026
    ) == Decimal("116230.00")


def test_firmabil_basis_drops_to_75_percent_when_the_car_passes_three_years() -> None:
    # 400 000 kr car first registered 2024, benefit from 2026. Stored value is the
    # statutory figure for 2026: (362 300 * 0.30 + 37 700 * 0.20) / 12 = 9 685.83.
    stored = benefits.compute_firmabil_monthly_value(
        Decimal("400000.00"), car_first_reg_year=2024, year=2026
    )
    assert stored == Decimal("9685.83")

    def value_in(year: int, *, stored_value: Decimal = stored) -> Decimal:
        return benefits.firmabil_monthly_value_for_year(
            stored_monthly_value=stored_value,
            car_list_price=Decimal("400000.00"),
            car_first_reg_year=2024,
            start_year=2026,
            year=year,
        )

    # 2027: 2027 - 2024 = 3, not older than three years on 1 January.
    assert value_in(2026) == Decimal("9685.83")
    assert value_in(2027) == Decimal("9685.83")
    # 2028: older than three years (FSFIN § 5-13-5). 75 % of 400 000 = 300 000,
    # 30 % of that = 90 000 a year = 7 500.00 a month.
    assert value_in(2028) == Decimal("7500.00")

    # A value somebody typed is not the statutory figure and is left alone.
    assert value_in(2028, stored_value=Decimal("6000.00")) == Decimal("6000.00")

    # Without the registration year the rule cannot be applied.
    assert benefits.firmabil_monthly_value_for_year(
        stored_monthly_value=stored,
        car_list_price=Decimal("400000.00"),
        car_first_reg_year=None,
        start_year=2026,
        year=2030,
    ) == Decimal("9685.83")


def test_deduction_amount_fixed_percent_and_debt_cap() -> None:
    # Fixed monthly amount capped at remaining debt balance.
    assert benefits.compute_deduction_amount(
        gross_salary=Decimal("50000.00"),
        monthly_amount=Decimal("5000.00"),
        percent_of_gross=None,
        total_debt_amount=Decimal("12000.00"),
        deducted_so_far=Decimal("9500.00"),
    ) == Decimal("2500.00")

    # Already fully settled -> 0.00.
    assert benefits.compute_deduction_amount(
        gross_salary=Decimal("50000.00"),
        monthly_amount=Decimal("5000.00"),
        percent_of_gross=None,
        total_debt_amount=Decimal("12000.00"),
        deducted_so_far=Decimal("12000.00"),
    ) == Decimal("0.00")

    # Percent of gross without debt cap (e.g. union fee 1.5 % of 50 000 = 750.00).
    assert benefits.compute_deduction_amount(
        gross_salary=Decimal("50000.00"),
        monthly_amount=None,
        percent_of_gross=Decimal("1.50"),
        total_debt_amount=None,
        deducted_so_far=Decimal("0.00"),
    ) == Decimal("750.00")


# --- Full HTTP API integration tests: benefits, deductions, pay codes, GL & reversal ----


def test_benefits_garnishments_custom_pay_codes_gl_and_reversal(
    client: TestClient, payroll_pii_key: str
) -> None:
    del payroll_pii_key
    session = register(client, "admin@dybdelonn.no", full_name="Lønn Admin")
    org_id = session["memberships"][0]["organization_id"]
    company = create_company(client, org_id, orgnr="910000101", name="Dybdelønn AS")
    cid = int(company["id"])

    # Configure payroll settings (zone 1 = 14.1 %, 12 % feriepenger, 2 % OTP).
    r = write(
        client,
        "PUT",
        f"/api/v1/companies/{cid}/lonn/innstillinger",
        json={
            "underenhet_orgnr": "910000128",
            "aga_zone": "1",
            "default_feriepenger_rate": "0.1200",
            "otp_rate": "0.0200",
            "default_payday_day": 25,
        },
    )
    assert r.status_code == 200, r.text

    # Create employee with prosentkort 30 % so tax math is exact and easy to assert.
    emp = write(
        client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/ansatte",
        json={
            "full_name": "Per Ansatt",
            "fnr": TENOR_FNR_1,
            "employee_number": "201",
            "email": "per@dybdelonn.no",
        },
    ).json()
    emp_id = int(emp["id"])

    assert (
        write(
            client,
            "PUT",
            f"/api/v1/companies/{cid}/lonn/ansatte/{emp_id}/skattekort",
            json={"skattekort_type": "prosentkort", "year": THIS_YEAR, "prosent": "30.00"},
        ).status_code
        == 200
    )
    assert (
        write(
            client,
            "POST",
            f"/api/v1/companies/{cid}/lonn/ansatte/{emp_id}/arbeidsforhold",
            json={"start_date": f"{THIS_YEAR}-01-01", "monthly_salary": "50000.00"},
        ).status_code
        == 201
    )

    # 1. Naturalytelser: EKOM (auto 366 kr/mo) + Firmabil (500 000 kr -> 11 352.50 kr/mo).
    ekom_resp = write(
        client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/naturalytelser",
        json={
            "employee_id": emp_id,
            "benefit_kind": "ekom",
            "description": "Fri mobil og bredbånd",
            "start_date": f"{THIS_YEAR}-01-01",
        },
    )
    assert ekom_resp.status_code == 201, ekom_resp.text
    assert Decimal(ekom_resp.json()["monthly_taxable_value"]) == Decimal("366.00")

    car_resp = write(
        client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/naturalytelser",
        json={
            "employee_id": emp_id,
            "benefit_kind": "firmabil",
            "description": "Firmabil elbil",
            "car_list_price": "500000.00",
            "car_first_reg_year": THIS_YEAR,
            "start_date": f"{THIS_YEAR}-01-01",
        },
    )
    assert car_resp.status_code == 201, car_resp.text
    car_id = int(car_resp.json()["id"])
    assert Decimal(car_resp.json()["monthly_taxable_value"]) == Decimal("11352.50")

    # Update car list price with recalculate_value=True.
    car_upd = write(
        client,
        "PATCH",
        f"/api/v1/companies/{cid}/lonn/naturalytelser/{car_id}",
        json={"car_list_price": "300000.00", "recalculate_value": True},
    )
    assert car_upd.status_code == 200, car_upd.text
    assert Decimal(car_upd.json()["monthly_taxable_value"]) == Decimal("7500.00")

    # 2. Employee deductions: utleggstrekk (3 000/mo, total debt 2 000 -> capped at 2 000!)
    #    + fagforening (500/mo, no cap).
    garn_resp = write(
        client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/trekk",
        json={
            "employee_id": emp_id,
            "deduction_kind": "utleggstrekk",
            "creditor_name": "Namsfogden i Oslo",
            "creditor_account": "15062033158",
            "kid": "123456789",
            "monthly_amount": "3000.00",
            "total_debt_amount": "2000.00",
            "start_date": f"{THIS_YEAR}-01-01",
        },
    )
    assert garn_resp.status_code == 201, garn_resp.text
    garn_id = int(garn_resp.json()["id"])
    assert Decimal(garn_resp.json()["remaining_debt"]) == Decimal("2000.00")

    union_resp = write(
        client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/trekk",
        json={
            "employee_id": emp_id,
            "deduction_kind": "fagforening",
            "creditor_name": "Tekna",
            "monthly_amount": "500.00",
            "start_date": f"{THIS_YEAR}-01-01",
        },
    )
    assert union_resp.status_code == 201, union_resp.text

    # Rule 5: agent key CANNOT set creditor_account on EmployeeDeduction (403 not_for_agent_keys).
    key_hdr = agent_header(client, cid, scopes=("read", "write"))
    key_ded = client.post(
        f"/api/v1/companies/{cid}/lonn/trekk",
        json={
            "employee_id": emp_id,
            "deduction_kind": "bidragstrekk",
            "creditor_name": "NAV Innkreving",
            "creditor_account": "15062033158",
            "monthly_amount": "1000.00",
            "start_date": f"{THIS_YEAR}-01-01",
        },
        headers=key_hdr,
    )
    assert key_ded.status_code == 403
    assert key_ded.json()["code"] == "not_for_agent_keys"

    # 3. Custom pay codes (lønnsarter): Styrehonorar (5330) + Kår (5300, non-AGA).
    styre_pc = write(
        client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/lonnsarter",
        json={
            "code": "STYRE",
            "name": "Styrehonorar",
            "category": "styrehonorar",
            "gl_account": "5330",
        },
    )
    assert styre_pc.status_code == 201, styre_pc.text
    styre_pc_id = int(styre_pc.json()["id"])
    assert styre_pc.json()["aga_liable"] is True
    assert styre_pc.json()["feriepenger_eligible"] is False

    # Duplicate pay code -> 409 duplicate_pay_code.
    dup_pc = write(
        client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/lonnsarter",
        json={
            "code": "styre",
            "name": "Duplikat",
            "category": "styrehonorar",
            "gl_account": "5330",
        },
    )
    assert dup_pc.status_code == 409
    assert dup_pc.json()["code"] == "duplicate_pay_code"

    kaar_pc = write(
        client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/lonnsarter",
        json={
            "code": "KAAR",
            "name": "Kår / føderåd",
            "category": "kaar",
            "gl_account": "5300",
        },
    )
    assert kaar_pc.status_code == 201, kaar_pc.text
    kaar_pc_id = int(kaar_pc.json()["id"])
    assert kaar_pc.json()["aga_liable"] is False
    assert kaar_pc.json()["feriepenger_eligible"] is False

    # 4. Preview & create payroll run combining base 50k + styrehonorar 10k + kår 5k +
    #    benefits (366 + 7 500 = 7 866) + deductions (utleggstrekk capped 2 000 + fagforening 500).
    run_payload = {
        "year": THIS_YEAR,
        "month": 3,
        "payday": f"{THIS_YEAR}-03-25",
        "variable_lines": [
            {"employee_id": emp_id, "pay_code_id": styre_pc_id, "amount": "10000.00"},
            {"employee_id": emp_id, "pay_code_id": kaar_pc_id, "amount": "5000.00"},
        ],
    }
    prev_resp = write(
        client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/kjoringer/forhandsvis",
        json=run_payload,
    )
    assert prev_resp.status_code == 200, prev_resp.text
    prev = prev_resp.json()
    ln = prev["lines"][0]

    # Gross cash = 50 000 + 10 000 + 5 000 = 65 000.
    assert Decimal(ln["gross_salary"]) == Decimal("65000.00")
    # Non-cash taxable benefits = 366 + 7 500 = 7 866.
    assert Decimal(ln["taxable_benefits"]) == Decimal("7866.00")
    # Tax basis = 65 000 + 7 866 = 72 866 -> 30 % = 21 860 (rounded to whole krone).
    assert Decimal(ln["forskuddstrekk"]) == Decimal("21860.00")
    # Garnishments = min(3000, 2000) + 500 = 2 500.
    assert Decimal(ln["garnishment_deduction"]) == Decimal("2500.00")
    # Net cash payout = 65 000 - 21 860 - 2 500 = 40 640 (benefits do NOT increase net cash!).
    assert Decimal(ln["net_pay"]) == Decimal("40640.00")
    # Feriepenger basis = 50 000 ONLY (styrehonorar, kår, and benefits excluded!).
    assert Decimal(ln["feriepenger_basis"]) == Decimal("50000.00")
    # OTP basis = 50 000 ONLY (styrehonorar, kår, and benefits excluded!) -> 2 % = 1 000.
    assert Decimal(ln["otp_basis"]) == Decimal("50000.00")
    assert Decimal(ln["otp_amount"]) == Decimal("1000.00")
    # AGA basis = 50 000 + 10 000 (styre) + 1 000 (OTP) + 7 866 (benefits) = 68 866 (no kår).
    assert Decimal(ln["aga_basis"]) == Decimal("68866.00")

    # Verify voucher lines are balanced and include 5200, 5210, 5290, 5300, 5330, 2620, 2690!
    vlines = prev["voucher_lines"]
    tot_dr = sum(Decimal(v["debit"]) for v in vlines)
    tot_cr = sum(Decimal(v["credit"]) for v in vlines)
    assert tot_dr == tot_cr
    accts_dr = {v["account_number"]: Decimal(v["debit"]) for v in vlines if Decimal(v["debit"]) > 0}
    accts_cr = {
        v["account_number"]: Decimal(v["credit"]) for v in vlines if Decimal(v["credit"]) > 0
    }
    assert accts_dr["5000"] == Decimal("50000.00")
    assert accts_dr["5330"] == Decimal("10000.00")
    assert accts_dr["5300"] == Decimal("5000.00")
    assert accts_dr["5200"] == Decimal("7500.00")
    assert accts_dr["5210"] == Decimal("366.00")
    assert accts_cr["5290"] == Decimal("7866.00")
    assert accts_cr["2620"] == Decimal("2000.00")
    assert accts_cr["2690"] == Decimal("500.00")
    assert "1950" not in accts_dr and "1950" not in accts_cr

    # 5. Create draft & post; verify deducted_so_far updated & debt auto-closed.
    draft = write(
        client, "POST", f"/api/v1/companies/{cid}/lonn/kjoringer", json=run_payload
    ).json()
    run_id = int(draft["id"])
    line_id = int(draft["lines"][0]["id"])

    posted = write(client, "POST", f"/api/v1/companies/{cid}/lonn/kjoringer/{run_id}/bokfor")
    assert posted.status_code == 200, posted.text

    deds_after = client.get(f"/api/v1/companies/{cid}/lonn/trekk").json()
    garn_after = next(d for d in deds_after if d["id"] == garn_id)
    assert Decimal(garn_after["deducted_so_far"]) == Decimal("2000.00")
    assert Decimal(garn_after["remaining_debt"]) == Decimal("0.00")
    assert garn_after["active"] is False

    # Verify payslip PDF mentions naturalytelse, utleggstrekk, and NEVER prints fnr!
    pdf_resp = client.get(
        f"/api/v1/companies/{cid}/lonn/kjoringer/{run_id}/lonnsslipp/{line_id}/pdf"
    )
    assert pdf_resp.status_code == 200
    reader = PdfReader(io.BytesIO(pdf_resp.content))
    pdf_text = "\n".join(p.extract_text() or "" for p in reader.pages)
    assert TENOR_FNR_1 not in pdf_text
    assert "Naturalytelse" in pdf_text
    assert "Utleggstrekk" in pdf_text
    assert "Styrehonorar" in pdf_text

    # Verify A-melding preview picks up naturalytelser & styrehonorar cleanly.
    am_prev = client.get(f"/api/v1/companies/{cid}/amelding/forhandsvis?year={THIS_YEAR}&month=3")
    assert am_prev.status_code == 200, am_prev.text
    inntekter = am_prev.json()["inntektsmottakere"][0]["inntekter"]
    besk_set = {(i["beskrivelse"], i["fordel"]) for i in inntekter}
    assert ("elektroniskKommunikasjon", "naturalytelse") in besk_set
    assert ("bil", "naturalytelse") in besk_set
    assert ("styrehonorarOgGodtgjoerelseIVerv", "kontantytelse") in besk_set

    # 6. Reverse payroll run: deducted_so_far must revert to 0 and garnishment re-activates!
    rev = write(
        client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/kjoringer/{run_id}/reverser",
        json={"reason": "Test reversering av lønnskjøring med utleggstrekk"},
    )
    assert rev.status_code == 200, rev.text
    deds_rev = client.get(f"/api/v1/companies/{cid}/lonn/trekk").json()
    garn_rev = next(d for d in deds_rev if d["id"] == garn_id)
    assert Decimal(garn_rev["deducted_so_far"]) == Decimal("0.00")
    assert Decimal(garn_rev["remaining_debt"]) == Decimal("2000.00")
    assert garn_rev["active"] is True


def test_ansattportal_self_service_and_cross_company_isolation(
    portal_client: TestClient, payroll_pii_key: str
) -> None:
    del payroll_pii_key
    owner_email = "eier@portal.no"
    viewer_email = "ansatt@portal.no"
    other_owner_email = "nabo@annen.no"

    owner_session = register(portal_client, owner_email, full_name="Sjef Eier")
    org_id = owner_session["memberships"][0]["organization_id"]
    company = create_company(portal_client, org_id, orgnr="910000209", name="Portal AS")
    cid = int(company["id"])

    # Create two employees: Employee A (will be linked to viewer) and Employee B (unlinked).
    emp_a = write(
        portal_client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/ansatte",
        json={"full_name": "Kari Ansatt", "fnr": TENOR_FNR_1, "email": viewer_email},
    ).json()
    emp_a_id = int(emp_a["id"])
    emp_b = write(
        portal_client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/ansatte",
        json={"full_name": "Hemmelig Kollega", "fnr": TENOR_FNR_2},
    ).json()
    emp_b_id = int(emp_b["id"])

    for eid, sal in ((emp_a_id, "48000.00"), (emp_b_id, "95000.00")):
        assert (
            write(
                portal_client,
                "PUT",
                f"/api/v1/companies/{cid}/lonn/ansatte/{eid}/skattekort",
                json={"skattekort_type": "prosentkort", "year": THIS_YEAR, "prosent": "30.00"},
            ).status_code
            == 200
        )
        assert (
            write(
                portal_client,
                "POST",
                f"/api/v1/companies/{cid}/lonn/ansatte/{eid}/arbeidsforhold",
                json={"start_date": f"{THIS_YEAR}-01-01", "monthly_salary": sal},
            ).status_code
            == 201
        )

    # Add EKOM benefit on Employee A.
    ben_resp = write(
        portal_client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/naturalytelser",
        json={
            "employee_id": emp_a_id,
            "benefit_kind": "ekom",
            "description": "Mobilabonnement",
            "start_date": f"{THIS_YEAR}-01-01",
        },
    )
    assert ben_resp.status_code == 201
    ben_id = int(ben_resp.json()["id"])

    # Post January run and create an unposted February draft run.
    jan_draft = write(
        portal_client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/kjoringer",
        json={"year": THIS_YEAR, "month": 1, "payday": f"{THIS_YEAR}-01-25"},
    ).json()
    jan_run_id = int(jan_draft["id"])
    assert (
        write(
            portal_client, "POST", f"/api/v1/companies/{cid}/lonn/kjoringer/{jan_run_id}/bokfor"
        ).status_code
        == 200
    )

    feb_draft = write(
        portal_client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/kjoringer",
        json={"year": THIS_YEAR, "month": 2, "payday": f"{THIS_YEAR}-02-25"},
    ).json()
    feb_run_id = int(feb_draft["id"])

    # Invite viewer user to company (lowest non-admin role) and capture their user_id.
    join_company(
        portal_client,
        cid,
        email=viewer_email,
        role="viewer",
        full_name="Kari Ansatt",
    )
    me = portal_client.get("/api/v1/auth/me").json()
    viewer_user_id = int(me["user"]["id"])

    # Before linking: viewer gets 404 on /min-lonn/profil.
    assert portal_client.get(f"/api/v1/companies/{cid}/min-lonn/profil").status_code == 404

    # Sign back in as owner and link viewer_user_id to Employee A.
    write(portal_client, "POST", "/api/v1/auth/logout")
    _login(portal_client, owner_email)

    link_ok = write(
        portal_client,
        "PUT",
        f"/api/v1/companies/{cid}/lonn/ansatte/{emp_a_id}/bruker",
        json={"user_id": viewer_user_id},
    )
    assert link_ok.status_code == 200, link_ok.text
    assert link_ok.json()["user_id"] == viewer_user_id

    # Linking same user to Employee B fails with 409.
    link_dup = write(
        portal_client,
        "PUT",
        f"/api/v1/companies/{cid}/lonn/ansatte/{emp_b_id}/bruker",
        json={"user_id": viewer_user_id},
    )
    assert link_dup.status_code == 409

    # Sign in as viewer and test every /min-lonn/ endpoint!
    write(portal_client, "POST", "/api/v1/auth/logout")
    _login(portal_client, viewer_email)

    prof_resp = portal_client.get(f"/api/v1/companies/{cid}/min-lonn/profil")
    assert prof_resp.status_code == 200, prof_resp.text
    prof = prof_resp.json()
    assert prof["employee_id"] == emp_a_id
    assert prof["full_name"] == "Kari Ansatt"
    assert TENOR_FNR_1 not in prof_resp.text
    assert len(prof["benefits"]) == 1
    assert Decimal(prof["benefits"][0]["monthly_taxable_value"]) == Decimal("366.00")

    slips_resp = portal_client.get(f"/api/v1/companies/{cid}/min-lonn/lonnsslipper")
    assert slips_resp.status_code == 200, slips_resp.text
    slips_body = slips_resp.json()
    assert slips_body["available_years"] == [THIS_YEAR]
    # Only posted January run is visible (NOT February draft, NOT Employee B's 95k salary!).
    assert len(slips_body["payslips"]) == 1
    assert slips_body["payslips"][0]["run_id"] == jan_run_id
    assert Decimal(slips_body["payslips"][0]["gross_salary"]) == Decimal("48000.00")
    assert "Hemmelig Kollega" not in slips_resp.text

    # Download own payslip PDF for posted run.
    own_pdf = portal_client.get(f"/api/v1/companies/{cid}/min-lonn/lonnsslipper/{jan_run_id}/pdf")
    assert own_pdf.status_code == 200
    assert own_pdf.headers["content-type"] == "application/pdf"
    own_text = "\n".join(
        p.extract_text() or "" for p in PdfReader(io.BytesIO(own_pdf.content)).pages
    )
    assert "Kari Ansatt" in own_text
    assert "Hemmelig Kollega" not in own_text
    assert TENOR_FNR_1 not in own_text

    # Draft run payslip PDF returns 404.
    assert (
        portal_client.get(
            f"/api/v1/companies/{cid}/min-lonn/lonnsslipper/{feb_run_id}/pdf"
        ).status_code
        == 404
    )

    # Download own annual Sammenstillingsoppgave PDF.
    sam_pdf = portal_client.get(f"/api/v1/companies/{cid}/min-lonn/sammenstilling/{THIS_YEAR}/pdf")
    assert sam_pdf.status_code == 200
    assert sam_pdf.headers["content-type"] == "application/pdf"
    sam_text = "\n".join(
        p.extract_text() or "" for p in PdfReader(io.BytesIO(sam_pdf.content)).pages
    )
    assert "SAMMENSTILLINGSOPPGAVE" in sam_text
    assert "Kari Ansatt" in sam_text
    assert TENOR_FNR_1 not in sam_text

    # Cross-company isolation: another company's owner gets 404 on Company A's resources.
    write(portal_client, "POST", "/api/v1/auth/logout")
    other_session = register(portal_client, other_owner_email, full_name="Nabo Eier")
    other_org = other_session["memberships"][0]["organization_id"]
    other_comp = create_company(portal_client, other_org, orgnr="910000306", name="Nabo AS")
    other_cid = int(other_comp["id"])

    # Cannot link Company A's user or touch Company A's benefits from Company B.
    assert (
        write(
            portal_client,
            "PATCH",
            f"/api/v1/companies/{other_cid}/lonn/naturalytelser/{ben_id}",
            json={"description": "Hacket"},
        ).status_code
        == 404
    )
    assert portal_client.get(f"/api/v1/companies/{cid}/min-lonn/profil").status_code == 404
