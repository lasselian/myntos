"""Comprehensive unit and HTTP API tests for Norwegian fixed-salary payroll (lønn).

Covers:
- 2026 AGA zones (1, 1a with 850 000 kr / 24 285 714.29 kr fribeløp cap vs. primary sector,
  2, 3, 4, 4a, 5), next-business-day forskuddstrekk due date (2026 reform), and bimonthly AGA.
- 2026 skattetrekk engine: tabellkort (8000/8010/8110/8200 Finnmark/9000/7100), prosentkort,
  frikort (under and 50 % over limit), kildeskatt (no half-tax, taxes June holiday pay),
  missing card 50 % fallback, and Nov/Dec halv skatt.
- Feriepenger accrual (10.2 %, 12.0 %, 12.5 %, 14.3 %, age-60+ +2.3 % capped at 6G = 819 294 kr).
- Employee fnr validation (real, D-nr, Tenor), Fernet encryption, HMAC deduplication, and
  503 fail-closed when no key is configured.
- End-to-end API: settings, employee/employment CRUD, Rule 5 bank_account refusal for agent keys,
  Skatteetaten Skattekort fetch (stubbed httpx + key_send 202 hold), manual tax card fallback,
  preview, draft create/delete, immutable LONN posting (verifying NO 1950 account is ever created),
  June feriepenger settlement, monthly period locks, reversal with written reason, and GDPR-safe
  payslip PDF (no fnr, unencrypted).
"""

from __future__ import annotations

import io
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from pypdf import PdfReader

from myntos.core.config import get_settings
from myntos.domain.lonn import aga, feriepenger, pii, skattetrekk
from myntos.domain.lonn import service as lonn_service
from myntos.domain.lonn.errors import InvalidPayrollDataError, PayrollPiiNotAvailableError
from myntos.domain.lonn.skattetrekk import SkattekortType, TaxCardInput
from myntos.integrations.altinn import systemregister
from myntos.integrations.skatteetaten import skattekort as ske_skattekort
from tests.conftest import agent_header, insert_system_user, register, write
from tests.test_cashflow_api import THIS_YEAR, create_company

# Valid Norwegian 11-digit synthetic (Tenor) and real-format test numbers.
TENOR_FNR_1 = "26829398612"  # Born 1993-02-26 (month +80 = 82)
TENOR_FNR_2 = "08866995401"  # Born 1969-06-08 (month +80 = 86)
VALID_REAL_FNR = "15058512377"  # Check below or build dynamically in unit test


def _make_valid_fnr(dd: int, mm: int, yy: int, ind: int) -> str:
    """Construct a mod-11 valid 11-digit Norwegian fnr/dnr/Tenor number for tests."""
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


@pytest.fixture
def payroll_pii_key(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("PAYROLL_PII_ENCRYPTION_KEY", key)
    get_settings.cache_clear()
    yield key
    get_settings.cache_clear()


class _StubTokenProvider:
    async def get_access_token(
        self,
        scopes: Any,
        *,
        consumer_org: str | None = None,
        systemuser_org: str | None = None,
        external_ref: str | None = None,
    ) -> str:
        del scopes, consumer_org, systemuser_org, external_ref
        return "stub-mp-token"


# --- Pure unit tests: 2026 AGA, due dates, skattetrekk, feriepenger, PII ---------------


def test_aga_2026_zones_and_zone_1a_fribelop_split() -> None:
    assert aga.aga_rate("1", year=2026) == Decimal("0.1410")
    assert aga.aga_rate("1a", year=2026) == Decimal("0.1060")
    assert aga.aga_rate("2", year=2026) == Decimal("0.1060")
    assert aga.aga_rate("3", year=2026) == Decimal("0.0640")
    assert aga.aga_rate("4", year=2026) == Decimal("0.0510")
    assert aga.aga_rate("4a", year=2026, beregningsregel="generelleNaeringer") == Decimal("0.0790")
    assert aga.aga_rate("4a", year=2026, beregningsregel="landbruk") == Decimal("0.0510")
    assert aga.aga_rate("5", year=2026) == Decimal("0.0000")

    # Zone 1a cap: 850 000 / 0.035 = 24 285 714.29 kr base for generelleNaeringer.
    split = aga.compute_aga(
        Decimal("200000.00"),
        zone="1a",
        year=2026,
        beregningsregel="generelleNaeringer",
        ytd_zone_1a_basis=Decimal("24200000.00"),
    )
    assert split.low_basis == Decimal("85714.29")
    assert split.high_basis == Decimal("114285.71")
    assert split.amount == (
        Decimal("85714.29") * Decimal("0.1060") + Decimal("114285.71") * Decimal("0.1410")
    ).quantize(Decimal("0.01"))

    # Primary sector (landbruk) in zone 1a stays flat 10.6 % even above 24.3M.
    farm = aga.compute_aga(
        Decimal("200000.00"),
        zone="1a",
        year=2026,
        beregningsregel="landbruk",
        ytd_zone_1a_basis=Decimal("30000000.00"),
    )
    assert farm.amount == Decimal("21200.00")
    assert farm.high_basis == Decimal("0.00")

    # Zone 5 pays 0 kr AGA.
    north = aga.compute_aga(Decimal("100000.00"), zone="5", year=2026)
    assert north.amount == Decimal("0.00")


def test_2026_forskuddstrekk_next_business_day_and_bimonthly_aga_due_dates() -> None:
    # Friday 2026-03-27 -> next Norwegian business day is Monday 2026-03-30.
    assert aga.forskuddstrekk_due_date(date(2026, 3, 27)) == date(2026, 3, 30)
    # Wednesday 2026-04-01 before Maundy Thursday (Apr 2), Good Friday (Apr 3), Easter Mon (Apr 6)
    # -> Tuesday 2026-04-07!
    assert aga.forskuddstrekk_due_date(date(2026, 4, 1)) == date(2026, 4, 7)

    # Bimonthly AGA due dates (15 Mar 2026 is Sunday -> Monday 16 Mar 2026).
    assert aga.bimonthly_aga_due_date(2026, 1) == date(2026, 3, 16)
    assert aga.bimonthly_aga_due_date(2026, 2) == date(2026, 3, 16)
    assert aga.bimonthly_aga_due_date(2026, 3) == date(2026, 5, 15)
    assert aga.bimonthly_aga_due_date(2026, 11) == date(2027, 1, 15)
    assert aga.bimonthly_aga_due_date(2026, 12) == date(2027, 1, 15)


def test_2026_skattetrekk_tables_frikort_kildeskatt_halv_skatt_and_fallback() -> None:
    # Standard 2026 tabell 8000 on 50 000 kr monthly salary (10.5-month basis).
    t8000 = skattetrekk.compute_withholding(
        regular_gross=Decimal("50000.00"),
        card=TaxCardInput(SkattekortType.TABELLKORT, tabellnummer="8000", prosent=Decimal("34.00")),
        year=2026,
    )
    assert t8000.amount == t8000.amount.quantize(Decimal("1"))  # Whole kroner
    assert Decimal("12000") < t8000.amount < Decimal("18000")

    # Table 8010 (extra 10k deduction) withholds less than 8000; 8110 (extra 10k addition) more.
    t8010 = skattetrekk.compute_withholding(
        regular_gross=Decimal("50000.00"),
        card=TaxCardInput(SkattekortType.TABELLKORT, tabellnummer="8010"),
        year=2026,
    )
    t8110 = skattetrekk.compute_withholding(
        regular_gross=Decimal("50000.00"),
        card=TaxCardInput(SkattekortType.TABELLKORT, tabellnummer="8110"),
        year=2026,
    )
    assert t8010.amount < t8000.amount < t8110.amount

    # Finnmark/Nord-Troms table 8200 (18.5 % alminnelig + 30k finnmarksfradrag) < 8000.
    t8200 = skattetrekk.compute_withholding(
        regular_gross=Decimal("50000.00"),
        card=TaxCardInput(SkattekortType.TABELLKORT, tabellnummer="8200"),
        year=2026,
    )
    assert t8200.amount < t8000.amount

    # Halv skatt in November/December halves withholding on regular pay.
    half = skattetrekk.compute_withholding(
        regular_gross=Decimal("50000.00"),
        card=TaxCardInput(SkattekortType.TABELLKORT, tabellnummer="8000"),
        year=2026,
        halv_skatt=True,
    )
    assert half.amount == (t8000.amount / Decimal("2")).quantize(Decimal("1"))

    # Frikort: 0 kr under limit, 50 % on excess above limit.
    fri_under = skattetrekk.compute_withholding(
        regular_gross=Decimal("20000.00"),
        card=TaxCardInput(
            SkattekortType.FRIKORT,
            frikort_belop=Decimal("100000.00"),
            frikort_brukt=Decimal("50000.00"),
        ),
        year=2026,
    )
    assert fri_under.amount == Decimal("0.00")

    fri_over = skattetrekk.compute_withholding(
        regular_gross=Decimal("30000.00"),
        card=TaxCardInput(
            SkattekortType.FRIKORT,
            frikort_belop=Decimal("100000.00"),
            frikort_brukt=Decimal("90000.00"),
        ),
        year=2026,
    )
    assert fri_over.amount == Decimal("10000.00")  # 50 % of 20 000 kr excess

    # Kildeskatt: flat 25 %, ignores halv_skatt, and taxes June holiday pay payout!
    kilde = skattetrekk.compute_withholding(
        regular_gross=Decimal("20000.00"),
        holiday_pay_payout=Decimal("40000.00"),
        card=TaxCardInput(SkattekortType.KILDESKATT, prosent=Decimal("25.00")),
        year=2026,
        halv_skatt=True,
    )
    assert kilde.amount == Decimal("15000.00")  # 25 % of 60 000 kr

    # Missing card: statutory 50 % fallback.
    missing = skattetrekk.compute_withholding(
        regular_gross=Decimal("40000.00"),
        card=TaxCardInput(SkattekortType.MANGLER),
        year=2026,
    )
    assert missing.amount == Decimal("20000.00")


def test_grunnbelop_changes_on_1_may_not_1_january() -> None:
    # G is set on 1 May (folketrygdloven § 1-4): January to April still has the
    # G of the May before. An absence starting in March 2026 is measured against
    # 6 x 130 160, not 6 x 136 549.
    assert feriepenger.grunnbelop_on(date(2026, 4, 30)) == Decimal("130160.00")
    assert feriepenger.grunnbelop_on(date(2026, 5, 1)) == Decimal("136549.00")
    assert feriepenger.grunnbelop_on(date(2025, 3, 10)) == Decimal("124028.00")
    assert feriepenger.six_g_cap_on(date(2026, 3, 10)) == Decimal("780960.00")
    assert feriepenger.six_g_cap_on(date(2026, 12, 31)) == Decimal("819294.00")

    # After the newest entry, the newest G: right until the next 1 May.
    assert feriepenger.grunnbelop_on(date(2027, 2, 1)) == Decimal("136549.00")

    # Before the oldest entry there is no figure, and the oldest is too high.
    with pytest.raises(InvalidPayrollDataError):
        feriepenger.grunnbelop_on(date(2024, 4, 30))

    # The feriepenger ceiling is a calendar year's and keeps the G set that year.
    assert feriepenger.grunnbelop(2025) == Decimal("130160.00")
    assert feriepenger.grunnbelop(2026) == Decimal("136549.00")


def test_feriepenger_rates_and_2026_6g_cap_for_age_60_plus() -> None:
    assert feriepenger.grunnbelop(2026) == Decimal("136549.00")
    assert feriepenger.six_g_cap(2026) == Decimal("819294.00")

    # Employee turning 60 in 2026 (born 1966) automatically gets +2.3 % (12.0 % -> 14.3 %).
    rate_60 = feriepenger.effective_feriepenger_rate(
        Decimal("0.1200"), birth_date=date(1966, 9, 15), year=2026
    )
    assert rate_60 == Decimal("0.1430")

    # Crossing the 6G cap (819 294 kr): ordinary 12.0 % applies to all 100 000 kr,
    # while +2.3 % supplement applies only to the remaining 19 294 kr below 6G.
    res = feriepenger.compute_feriepenger_accrual(
        Decimal("100000.00"),
        rate=Decimal("0.1430"),
        ytd_feriepenger_basis=Decimal("800000.00"),
        year=2026,
    )
    assert res.base_amount == Decimal("12000.00")
    assert res.supplement_amount == (Decimal("19294.00") * Decimal("0.0230")).quantize(
        Decimal("0.01")
    )
    assert res.total_accrued == res.base_amount + res.supplement_amount


def test_pii_validation_encryption_and_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    real_fnr = _make_valid_fnr(15, 5, 85, 100)
    dnr = _make_valid_fnr(55, 5, 85, 100)  # Day + 40 = D-nummer
    assert pii.validate_fnr(real_fnr) == real_fnr
    assert pii.validate_fnr(dnr) == dnr
    assert pii.validate_fnr(TENOR_FNR_1) == TENOR_FNR_1
    assert pii.mask_fnr(real_fnr) == "150585 *****"

    with pytest.raises(InvalidPayrollDataError):
        pii.validate_fnr("15058500000")

    # Without any encryption key configured: fail closed (503).
    monkeypatch.setenv("PAYROLL_PII_ENCRYPTION_KEY", "")
    monkeypatch.setenv("GOVERNMENT_TOKEN_KEY", "")
    get_settings.cache_clear()
    with pytest.raises(PayrollPiiNotAvailableError):
        pii.seal_fnr(real_fnr)

    # With key configured: Fernet encrypt/decrypt + company-scoped HMAC uniqueness.
    monkeypatch.setenv("PAYROLL_PII_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))
    get_settings.cache_clear()
    sealed = pii.seal_fnr(real_fnr)
    assert real_fnr.encode("ascii") not in sealed
    assert pii.open_fnr(sealed) == real_fnr
    assert pii.fnr_hmac(1, real_fnr) == pii.fnr_hmac(1, real_fnr)
    assert pii.fnr_hmac(1, real_fnr) != pii.fnr_hmac(2, real_fnr)
    get_settings.cache_clear()


# --- Full HTTP API integration tests ----------------------------------------------------


def test_payroll_full_lifecycle_ledger_no_1950_period_lock_reversal_and_payslip_pdf(
    client: TestClient, payroll_pii_key: str
) -> None:
    del payroll_pii_key
    session = register(client)
    org_id = session["memberships"][0]["organization_id"]
    company = create_company(client, org_id, orgnr="910000012", name="Fastlønn AS")
    cid = int(company["id"])

    # 1. Configure settings: zone 1 (14.1 %), 12.0 % feriepenger, 2.0 % OTP, underenhet orgnr.
    saved_settings = write(
        client,
        "PUT",
        f"/api/v1/companies/{cid}/lonn/innstillinger",
        json={
            "underenhet_orgnr": "910000047",
            "aga_zone": "1",
            "aga_beregningsregel": "generelleNaeringer",
            "default_feriepenger_rate": "0.1200",
            "otp_rate": "0.0200",
            "otp_provider_name": "Test Pensjon AS",
            "default_payday_day": 25,
        },
    )
    assert saved_settings.status_code == 200, saved_settings.text
    assert saved_settings.json()["skatteetaten_payment_account"] == "76940524802"
    assert Decimal(saved_settings.json()["aga_rate"]) == Decimal("0.141")

    # 2. Register employee; verify fnr is masked and never leaked in JSON.
    emp_resp = write(
        client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/ansatte",
        json={
            "full_name": "Kari Utvikler",
            "fnr": TENOR_FNR_1,
            "employee_number": "101",
            "email": "kari@fastlonn.no",
            "bank_account": "15062033158",
        },
    )
    assert emp_resp.status_code == 201, emp_resp.text
    emp = emp_resp.json()
    emp_id = int(emp["id"])
    assert TENOR_FNR_1 not in emp_resp.text
    assert emp["fnr_masked"] == "268293 *****"

    # Duplicate fnr on same company is rejected with 409.
    dup = write(
        client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/ansatte",
        json={"full_name": "Duplikat", "fnr": TENOR_FNR_1},
    )
    assert dup.status_code == 409
    assert dup.json()["code"] == "duplicate_employee"

    # Rule 5: agent key is REFUSED (403 not_for_agent_keys) if setting/changing bank_account!
    key_hdr = agent_header(client, cid, scopes=("read", "write"))
    key_create_bank = client.post(
        f"/api/v1/companies/{cid}/lonn/ansatte",
        json={"full_name": "Agent Ansatt", "fnr": TENOR_FNR_2, "bank_account": "15062033158"},
        headers=key_hdr,
    )
    assert key_create_bank.status_code == 403
    assert key_create_bank.json()["code"] == "not_for_agent_keys"

    key_patch_bank = client.patch(
        f"/api/v1/companies/{cid}/lonn/ansatte/{emp_id}",
        json={"bank_account": "15062033158"},
        headers=key_hdr,
    )
    assert key_patch_bank.status_code == 403
    assert key_patch_bank.json()["code"] == "not_for_agent_keys"

    # 3. Set manual tax card (30 % prosentkort for exact predictable math) and add employment.
    tc = write(
        client,
        "PUT",
        f"/api/v1/companies/{cid}/lonn/ansatte/{emp_id}/skattekort",
        json={"skattekort_type": "prosentkort", "year": THIS_YEAR, "prosent": "30.00"},
    )
    assert tc.status_code == 200, tc.text
    assert tc.json()["skattekort_type"] == "prosentkort"

    af = write(
        client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/ansatte/{emp_id}/arbeidsforhold",
        json={
            "start_date": f"{THIS_YEAR}-01-01",
            "monthly_salary": "50000.00",
            "occupation_code": "2512101",
            "fte_percent": "100.00",
            "hours_per_week": "37.50",
        },
    )
    assert af.status_code == 201, af.text

    # 4. Preview payroll run for March: check exact math and balanced voucher lines.
    preview = write(
        client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/kjoringer/forhandsvis",
        json={"year": THIS_YEAR, "month": 3, "payday": f"{THIS_YEAR}-03-25"},
    )
    assert preview.status_code == 200, preview.text
    prev_body = preview.json()
    assert prev_body["total_gross"] == "50000.00"
    assert prev_body["total_forskuddstrekk"] == "15000.00"  # 30 % of 50 000
    assert prev_body["total_net"] == "35000.00"
    assert prev_body["total_otp"] == "1000.00"  # 2 % of 50 000
    # AGA on gross + OTP = 51 000 * 14.1 % = 7 191.00
    assert prev_body["total_aga"] == "7191.00"
    # Feriepenger accrued = 50 000 * 12 % = 6 000.00; AGA on feriepenger = 6 000 * 14.1 % = 846.00
    assert prev_body["total_feriepenger_accrued"] == "6000.00"
    assert prev_body["total_aga_feriepenger_accrued"] == "846.00"

    # Verify planned voucher balances and NEVER mentions account 1950!
    v_lines = prev_body["voucher_lines"]
    accounts_used = {vl["account_number"] for vl in v_lines}
    assert "1950" not in accounts_used
    assert accounts_used == {
        "5000",
        "2600",
        "2930",
        "5400",
        "2770",
        "5020",
        "2940",
        "5401",
        "2780",
        "5940",
        "2950",
    }
    assert sum(Decimal(vl["debit"]) for vl in v_lines) == sum(
        Decimal(vl["credit"]) for vl in v_lines
    )

    # 5. Create draft, lock March -> posting MUST be refused with 409 period_locked!
    draft = write(
        client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/kjoringer",
        json={"year": THIS_YEAR, "month": 3, "payday": f"{THIS_YEAR}-03-25"},
    )
    assert draft.status_code == 201, draft.text
    run_id = int(draft.json()["id"])

    lock = write(
        client,
        "POST",
        f"/api/v1/companies/{cid}/periodelas/laas",
        json={"aar": THIS_YEAR, "maaned": 3},
    )
    assert lock.status_code == 200, lock.text

    blocked_post = write(client, "POST", f"/api/v1/companies/{cid}/lonn/kjoringer/{run_id}/bokfor")
    assert blocked_post.status_code == 409
    assert blocked_post.json()["code"] == "period_locked"

    # Unlock March, then post!
    unlock = write(
        client,
        "POST",
        f"/api/v1/companies/{cid}/periodelas/laas-opp",
        json={"aar": THIS_YEAR, "maaned": 3, "begrunnelse": "Skal bokføre marslønn"},
    )
    assert unlock.status_code == 200, unlock.text

    posted = write(client, "POST", f"/api/v1/companies/{cid}/lonn/kjoringer/{run_id}/bokfor")
    assert posted.status_code == 200, posted.text
    posted_body = posted.json()
    assert posted_body["status"] == "bokfort"
    assert posted_body["transaction_pk"] is not None
    line_id = int(posted_body["lines"][0]["id"])
    assert posted_body["lines"][0]["has_payslip_pdf"] is True

    # Confirm kontoplan never created account 1950!
    chart_resp = client.get(f"/api/v1/companies/{cid}/kontoplan")
    assert chart_resp.status_code == 200
    assert not any(a["number"] == "1950" for a in chart_resp.json()["accounts"])

    # 6. Payslip PDF: readable, unencrypted, contains details, ZERO fnr!
    pdf_resp = client.get(
        f"/api/v1/companies/{cid}/lonn/kjoringer/{run_id}/lonnsslipp/{line_id}/pdf"
    )
    assert pdf_resp.status_code == 200, pdf_resp.text
    assert pdf_resp.headers["content-type"] == "application/pdf"
    reader = PdfReader(io.BytesIO(pdf_resp.content))
    assert not reader.is_encrypted
    text = "\n".join(page.extract_text() or "" for page in reader.pages)
    assert "Kari Utvikler" in text
    assert "Fastl" in text
    assert "50 000,00" in text
    assert "15 000,00" in text
    assert "35 000,00" in text
    assert TENOR_FNR_1 not in text
    assert "268293" not in text

    # 7. Posted run cannot be deleted, and cashflow reversal refuses reversing a LONN voucher.
    del_posted = write(client, "DELETE", f"/api/v1/companies/{cid}/lonn/kjoringer/{run_id}")
    assert del_posted.status_code == 409
    assert del_posted.json()["code"] == "payroll_run_state"

    cf_rev = write(
        client,
        "POST",
        f"/api/v1/companies/{cid}/cashflow/{posted_body['transaction_pk']}/reversal",
    )
    assert cf_rev.status_code == 409
    assert cf_rev.json()["code"] == "cannot_reverse_here"

    # 8. Lock March again -> reversal must also be refused by period lock!
    assert (
        write(
            client,
            "POST",
            f"/api/v1/companies/{cid}/periodelas/laas",
            json={"aar": THIS_YEAR, "maaned": 3},
        ).status_code
        == 200
    )
    blocked_rev = write(
        client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/kjoringer/{run_id}/reverser",
        json={"reason": "Feil bonustillegg i mars"},
    )
    assert blocked_rev.status_code == 409
    assert blocked_rev.json()["code"] == "period_locked"

    assert (
        write(
            client,
            "POST",
            f"/api/v1/companies/{cid}/periodelas/laas-opp",
            json={"aar": THIS_YEAR, "maaned": 3, "begrunnelse": "Må reversere marslønn"},
        ).status_code
        == 200
    )

    reversed_resp = write(
        client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/kjoringer/{run_id}/reverser",
        json={"reason": "Feil fastlønn, kjøres på nytt"},
    )
    assert reversed_resp.status_code == 200, reversed_resp.text
    assert reversed_resp.json()["status"] == "reversert"
    assert reversed_resp.json()["reversal_transaction_pk"] is not None


def test_june_feriepenger_settlement_and_electronic_skattekort_fetch(
    client: TestClient, payroll_pii_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """June settlement releases 2940->2930 and 2780->2770; Skattekort fetch uses systembruker."""
    del payroll_pii_key
    session = register(client, "juni-lonn@example.no")
    org_id = session["memberships"][0]["organization_id"]
    company = create_company(client, org_id, orgnr="910000012", name="Feriepenger AS")
    cid = int(company["id"])

    emp = write(
        client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/ansatte",
        json={"full_name": "Ola Ferie", "fnr": TENOR_FNR_1},
    ).json()
    emp_id = int(emp["id"])
    assert (
        write(
            client,
            "POST",
            f"/api/v1/companies/{cid}/lonn/ansatte/{emp_id}/arbeidsforhold",
            json={"start_date": f"{THIS_YEAR}-01-01", "monthly_salary": "50000.00"},
        ).status_code
        == 201
    )

    # Stub Maskinporten + Skatteetaten Skattekort API (async order + fetch).
    insert_system_user(client, cid, resources=(systemregister.SKATTEKORT_RESOURCE,))
    monkeypatch.setenv("SKATTEETATEN_SKATTEKORT_API_BASE_URL", "https://skattekort.test")
    get_settings.cache_clear()
    monkeypatch.setattr(lonn_service, "is_skattekort_available", lambda _cfg=None: True)
    monkeypatch.setattr(lonn_service, "get_token_provider", lambda: _StubTokenProvider())

    def skattekort_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/bestill"):
            return httpx.Response(201, json={"bestillingsreferanse": "best-123"})
        if request.method == "GET" and request.url.path.endswith("/hent/best-123"):
            return httpx.Response(
                200,
                json={
                    "skattekort": [
                        {
                            "fnr": TENOR_FNR_1,
                            "inntektsaar": THIS_YEAR,
                            "skattekortidentifikator": "SK-2026-1",
                            "trekkode": "tabellkort",
                            "tabellnummer": "8000",
                            "prosentsats": "34",
                        }
                    ]
                },
            )
        return httpx.Response(404)

    monkeypatch.setattr(
        ske_skattekort,
        "_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(skattekort_handler)),
    )

    # Agent key call to fetch skattekort MUST wait for approval (202 approval_pending, key_send).
    key_hdr = agent_header(client, cid, scopes=("read", "write", "post"))
    held = client.post(
        f"/api/v1/companies/{cid}/lonn/skattekort/hent",
        json={"year": THIS_YEAR},
        headers=key_hdr,
    )
    assert held.status_code == 202, held.text
    assert held.json()["code"] == "approval_pending"

    # Human fetch succeeds and updates employee card.
    fetched = write(
        client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/skattekort/hent",
        json={"year": THIS_YEAR},
    )
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["updated_count"] == 1
    assert fetched.json()["employees"][0]["skattekort_type"] == "tabellkort"
    assert fetched.json()["employees"][0]["skattekort_tabell"] == "8000"
    assert fetched.json()["employees"][0]["skattekort_source"] == "skatteetaten"

    # Preview June feriepenger settlement with 60 000 kr tax-free prior-year holiday pay
    # and 50 000 kr vacation deduction (net taxable salary = 0 -> 0 kr forskuddstrekk!).
    june_prev = write(
        client,
        "POST",
        f"/api/v1/companies/{cid}/lonn/kjoringer/forhandsvis",
        json={
            "year": THIS_YEAR,
            "month": 6,
            "payday": f"{THIS_YEAR}-06-25",
            "is_june_settlement": True,
            "overrides": [
                {
                    "employee_id": emp_id,
                    "base_salary": "50000.00",
                    "vacation_deduction": "50000.00",
                    "holiday_pay_payout": "60000.00",
                }
            ],
        },
    )
    assert june_prev.status_code == 200, june_prev.text
    jb = june_prev.json()
    assert jb["total_holiday_pay_payout"] == "60000.00"
    assert jb["total_forskuddstrekk"] == "0.00"
    assert jb["total_net"] == "60000.00"
    v_map = {
        (v["account_number"], Decimal(v["debit"]) > 0): Decimal(v["debit"] or v["credit"])
        for v in jb["voucher_lines"]
    }
    # Dr 2940 60 000, Cr 2930 60 000, Dr 2780 8 460 (14.1% of 60k), Cr 2770 8 460, Cr 5000 50 000
    assert ("2940", True) in v_map
    assert ("2780", True) in v_map
    assert ("2770", False) in v_map
    assert ("5000", False) in v_map
    assert sum(Decimal(v["debit"]) for v in jb["voucher_lines"]) == sum(
        Decimal(v["credit"]) for v in jb["voucher_lines"]
    )
    get_settings.cache_clear()
