"""Pure-Python NAV Inntektsmelding XML (v1) and printable summary PDF renderer.

Produces two deterministic artifacts for manual Altinn / nav.no upload until
direct NAV Maskinporten Inntektsmelding submission is enabled:

1. **NAV Inntektsmelding XML** structured per ``Inntektsmelding_M`` v1
   (``http://seres.no/xsd/NAV/Inntektsmelding_M/20181211``).
2. **Printable A4 summary PDF** built with Myntos's hand-written WinAnsi
   Helvetica PDF builder (:mod:`myntos.domain.faktura.pdf`).

**GDPR hard rules:**
- Printable PDFs NEVER print the employee's fødselsnummer (neither full nor
  masked) and are NEVER password-protected.
- XML exports emit the employee's 11-digit ``arbeidstakerFnr`` ONLY when the
  caller explicitly supplies ``employee_fnr_for_xml`` for a human session with
  ``ledger:write``; API agent keys and read-only callers receive masked
  ``fnr_masked`` so raw national IDs never leak into AI chats or logs.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from xml.etree import ElementTree as ET

from myntos import __version__
from myntos.domain.faktura.pdf import MARGIN, PAGE_HEIGHT, PAGE_WIDTH, _build_pdf, _Page, truncate
from myntos.domain.ledger.posting import ZERO, quantize_money
from myntos.domain.lonn.feriepenger import six_g_cap_on

INNTEKTSMELDING_NAMESPACE = "http://seres.no/xsd/NAV/Inntektsmelding_M/20181211"
RIGHT_X = PAGE_WIDTH - MARGIN

_YTELSE_XML_MAP: dict[str, str] = {
    "sykepenger": "Sykepenger",
    "foreldrepenger": "Foreldrepenger",
    "svangerskapspenger": "Svangerskapspenger",
    "pleiepenger": "Pleiepenger",
    "omsorgspenger": "Omsorgspenger",
}

_YTELSE_LABEL_NB: dict[str, str] = {
    "sykepenger": "Sykepenger",
    "foreldrepenger": "Foreldrepenger",
    "svangerskapspenger": "Svangerskapspenger",
    "pleiepenger": "Pleiepenger",
    "omsorgspenger": "Omsorgspenger",
}

_STATUS_LABEL_NB: dict[str, str] = {
    "utkast": "UTKAST",
    "klar": "KLAR FOR INNSENDING",
    "sendt_manuelt": "SENDT MANUELT",
}


@dataclass(frozen=True)
class InntektsmeldingRenderData:
    """Complete snapshot for rendering one NAV Inntektsmelding XML or summary PDF."""

    draft_id: int
    company_name: str
    company_orgnr: str
    underenhet_orgnr: str | None
    company_address: str | None
    employee_name: str
    employee_number: str | None
    arbeidsforhold_id: str | None
    fte_percent: Decimal | None
    ytelse: str
    status: str
    first_absence_day: date
    employer_period_start: date | None
    employer_period_end: date | None
    calculated_monthly_income: Decimal
    overridden_monthly_income: Decimal | None
    income_basis_note: str | None
    employer_requests_refund: bool
    refund_amount_monthly: Decimal
    naturalytelser_dropped_monthly: Decimal

    @property
    def effective_monthly_income(self) -> Decimal:
        if self.overridden_monthly_income is not None:
            return self.overridden_monthly_income
        return self.calculated_monthly_income

    @property
    def monthly_6g_cap(self) -> Decimal:
        return quantize_money(six_g_cap_on(self.first_absence_day) / Decimal("12"))


def _sub(parent: ET.Element, tag: str, text: str | None = None) -> ET.Element:
    elem = ET.SubElement(parent, tag)
    if text is not None:
        elem.text = text
    return elem


def _fmt_xml_amount(value: Decimal) -> str:
    return f"{quantize_money(value):.2f}"


def _fmt_kr(value: Decimal) -> str:
    sign = "-" if value < ZERO else ""
    abs_val = abs(value).quantize(Decimal("0.01"))
    whole, frac = f"{abs_val:.2f}".split(".")
    groups: list[str] = []
    while whole:
        groups.append(whole[-3:])
        whole = whole[:-3]
    formatted = " ".join(reversed(groups))
    return f"{sign}{formatted},{frac}"


def _fmt_orgnr(orgnr: str) -> str:
    digits = "".join(ch for ch in orgnr if ch.isdigit())
    if len(digits) == 9:
        return f"{digits[:3]} {digits[3:6]} {digits[6:]}"
    return orgnr


def _fmt_date(value: date) -> str:
    return value.strftime("%d.%m.%Y")


def _wrap_text(text: str, max_chars: int = 86) -> list[str]:
    """Simple deterministic word-wrap for Helvetica 8.5-9 pt notes on A4."""
    words = text.split()
    if not words:
        return []
    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        if len(current) + 1 + len(word) <= max_chars:
            current = f"{current} {word}"
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def build_inntektsmelding_xml(
    data: InntektsmeldingRenderData,
    *,
    employee_fnr_for_xml: str,
    fnr_is_masked: bool = False,
) -> str:
    """Serialize ``data`` into NAV Inntektsmelding_M v1 XML.

    Callers pass ``fnr_is_masked=True`` with ``employee.fnr_masked`` for agent
    keys and read-only callers so unmasked national IDs never leave human
    ``ledger:write`` sessions.
    """
    root = ET.Element("melding", {"xmlns": INNTEKTSMELDING_NAMESPACE})
    if fnr_is_masked:
        root.append(
            ET.Comment(
                " Fødselsnummer er maskert for denne tilgangen. Last ned XML innlogget "
                "i nettleseren med skriverettighet for å få 11-sifret fødselsnummer. "
            )
        )

    skjema = _sub(root, "Skjemainnhold")
    _sub(skjema, "ytelse", _YTELSE_XML_MAP.get(data.ytelse, "Sykepenger"))
    _sub(skjema, "aarsakTilInnsending", "Ny")

    arbeidsgiver = _sub(skjema, "arbeidsgiver")
    virksomhetsnr = data.underenhet_orgnr or data.company_orgnr
    _sub(arbeidsgiver, "virksomhetsnummer", virksomhetsnr)
    kontakt = _sub(arbeidsgiver, "kontaktinformasjon")
    _sub(kontakt, "kontaktinformasjonNavn", data.company_name[:120])
    _sub(kontakt, "telefonnummer", "")

    _sub(skjema, "arbeidstakerFnr", employee_fnr_for_xml)
    _sub(skjema, "naerRelasjon", "false")

    af = _sub(skjema, "arbeidsforhold")
    if data.arbeidsforhold_id:
        _sub(af, "arbeidsforholdId", data.arbeidsforhold_id)
    beregnet = _sub(af, "beregnetInntekt")
    _sub(beregnet, "beloep", _fmt_xml_amount(data.effective_monthly_income))
    if data.overridden_monthly_income is not None:
        _sub(beregnet, "aarsakVedEndring", "Feilregistrering")
    _sub(af, "foersteFravaersdag", data.first_absence_day.isoformat())

    refusjon = _sub(skjema, "refusjon")
    refund_monthly = data.refund_amount_monthly if data.employer_requests_refund else ZERO
    _sub(refusjon, "refusjonsbeloepPrMnd", _fmt_xml_amount(refund_monthly))

    if (
        data.ytelse == "sykepenger"
        and data.employer_period_start is not None
        and data.employer_period_end is not None
    ):
        agp_days = max(1, (data.employer_period_end - data.employer_period_start).days + 1)
        brutto_agp = quantize_money(
            data.effective_monthly_income * Decimal(agp_days) / Decimal("30")
        )
        syk_agp = _sub(skjema, "sykepengerIArbeidsgiverperioden")
        agp_liste = _sub(syk_agp, "arbeidsgiverperiodeListe")
        agp_el = _sub(agp_liste, "arbeidsgiverperiode")
        _sub(agp_el, "fom", data.employer_period_start.isoformat())
        _sub(agp_el, "tom", data.employer_period_end.isoformat())
        _sub(syk_agp, "bruttoUtbetalt", _fmt_xml_amount(brutto_agp))

    if data.naturalytelser_dropped_monthly > ZERO:
        nat_liste = _sub(skjema, "opphoerAvNaturalytelseListe")
        nat = _sub(nat_liste, "opphoerAvNaturalytelse")
        _sub(nat, "naturalytelseType", "annet")
        _sub(nat, "fom", data.first_absence_day.isoformat())
        _sub(nat, "beloepPrMnd", _fmt_xml_amount(data.naturalytelser_dropped_monthly))

    avsender = _sub(skjema, "avsendersystem")
    _sub(avsender, "systemnavn", "Myntos")
    _sub(avsender, "systemversjon", __version__)

    ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="unicode")
    return f'<?xml version="1.0" encoding="UTF-8"?>\n{body}\n'


def render_inntektsmelding_pdf(data: InntektsmeldingRenderData) -> bytes:
    """Render an A4 summary PDF for a NAV Inntektsmelding draft.

    GDPR: NEVER prints employee fødselsnummer (full or masked) and is never
    password-protected.
    """
    page = _Page()
    y = PAGE_HEIGHT - MARGIN

    status_badge = _STATUS_LABEL_NB.get(data.status, data.status.upper())
    ytelse_label = _YTELSE_LABEL_NB.get(data.ytelse, data.ytelse)

    # Header
    page.text(MARGIN, y, "INNTEKTSMELDING TIL NAV", size=16, bold=True)
    page.right(RIGHT_X, y + 2, f"Utkast #{data.draft_id} ({status_badge})", size=9.5, bold=True)
    y -= 18
    page.text(MARGIN, y, truncate(data.company_name, 10, 320), size=10, bold=True)
    page.right(RIGHT_X, y, f"Ytelse: {ytelse_label}", size=9.5, bold=True)
    y -= 13
    org_text = f"Org.nr. {_fmt_orgnr(data.company_orgnr)}"
    if data.underenhet_orgnr:
        org_text += f"   |   Virksomhetsnr. (underenhet): {_fmt_orgnr(data.underenhet_orgnr)}"
    page.text(MARGIN, y, org_text, size=8.5)
    y -= 12
    if data.company_address:
        page.text(MARGIN, y, truncate(data.company_address, 8.5, 340), size=8.5)
        y -= 12

    y -= 6
    page.line(MARGIN, y, RIGHT_X, width=0.8, grey=0.55)
    y -= 18

    # Employee section (strictly zero fnr!)
    page.text(MARGIN, y, "ARBEIDSTAKER (UTEN FØDSELSNUMMER AV PERSONVERNHENSYN)", size=8, bold=True)
    y -= 14
    page.text(MARGIN, y, truncate(data.employee_name, 10.5, 360), size=10.5, bold=True)
    y -= 14
    emp_details: list[str] = []
    if data.employee_number:
        emp_details.append(f"Ansattnr.: {data.employee_number}")
    if data.arbeidsforhold_id:
        emp_details.append(f"Arbeidsforhold-ID: {data.arbeidsforhold_id}")
    if data.fte_percent is not None:
        emp_details.append(f"Stillingsprosent: {data.fte_percent:.1f} %")
    if emp_details:
        page.text(MARGIN, y, "   |   ".join(emp_details), size=8.5)
        y -= 14

    y -= 4
    page.line(MARGIN, y, RIGHT_X, width=0.6, grey=0.7)
    y -= 18

    # Absence & employer period section
    page.text(MARGIN, y, "FRAVÆR OG ARBEIDSGIVERPERIODE", size=8.5, bold=True)
    y -= 15
    page.text(MARGIN, y, "Ytelsestype", size=9)
    page.right(RIGHT_X, y, ytelse_label, size=9, bold=True)
    y -= 14
    page.text(MARGIN, y, "Første fraværsdag", size=9)
    page.right(RIGHT_X, y, _fmt_date(data.first_absence_day), size=9, bold=True)
    y -= 14
    if data.employer_period_start and data.employer_period_end:
        agp_days = (data.employer_period_end - data.employer_period_start).days + 1
        page.text(MARGIN, y, "Arbeidsgiverperiode (folketrygdloven § 8-19)", size=9)
        agp_range = (
            f"{_fmt_date(data.employer_period_start)} - "
            f"{_fmt_date(data.employer_period_end)} ({agp_days} kalenderdager)"
        )
        page.right(RIGHT_X, y, agp_range, size=9, bold=True)
        y -= 14
    else:
        page.text(MARGIN, y, "Arbeidsgiverperiode", size=9)
        page.right(RIGHT_X, y, "Ikke oppgitt / ikke relevant for ytelsen", size=8.5)
        y -= 14

    y -= 6
    page.line(MARGIN, y, RIGHT_X, width=0.6, grey=0.7)
    y -= 18

    # Income calculation (folketrygdloven § 8-28)
    page.text(MARGIN, y, "BEREGNET MÅNEDSINNTEKT (FOLKETRYGDLOVEN § 8-28)", size=8.5, bold=True)
    y -= 15

    income_rows: list[tuple[str, str, bool]] = [
        (
            "Beregnet månedsinntekt (snitt siste 3 kalendermåneder / fastlønn)",
            f"{_fmt_kr(data.calculated_monthly_income)} kr/mnd",
            False,
        ),
    ]
    if data.overridden_monthly_income is not None:
        income_rows.append(
            (
                "Manuelt overstyrt månedsinntekt",
                f"{_fmt_kr(data.overridden_monthly_income)} kr/mnd",
                False,
            )
        )
    income_rows.append(
        (
            "Innrapportert månedsinntekt til NAV",
            f"{_fmt_kr(data.effective_monthly_income)} kr/mnd",
            True,
        )
    )
    for label, val, is_bold in income_rows:
        page.text(MARGIN, y, label, size=9, bold=is_bold)
        page.right(RIGHT_X, y, val, size=9.5 if is_bold else 9, bold=is_bold)
        y -= 15

    if data.income_basis_note:
        y -= 2
        page.text(MARGIN, y, "Beregningsgrunnlag:", size=8.5, bold=True)
        y -= 12
        for line in _wrap_text(data.income_basis_note, max_chars=92):
            page.text(MARGIN, y, line, size=8.5)
            y -= 11

    cap_monthly = data.monthly_6g_cap
    cap_note = (
        f"Merk: NAV dekker maksimalt 6G i årsinntekt ({_fmt_kr(cap_monthly)} kr/mnd med "
        f"grunnbeløpet per {data.first_absence_day.isoformat()}, folketrygdloven § 8-10). "
        "Arbeidsgiver skal likevel innrapportere faktisk avtalt/beregnet månedsinntekt."
    )
    y -= 4
    for line in _wrap_text(cap_note, max_chars=92):
        page.text(MARGIN, y, line, size=8)
        y -= 11

    y -= 8
    page.line(MARGIN, y, RIGHT_X, width=0.6, grey=0.7)
    y -= 18

    # Refund & naturalytelser
    page.text(MARGIN, y, "REFUSJON TIL ARBEIDSGIVER OG NATURALYTELSER", size=8.5, bold=True)
    y -= 15
    page.text(MARGIN, y, "Krever arbeidsgiver refusjon fra NAV?", size=9)
    refund_answer = (
        "Ja (arbeidsgiver forskutterer lønn)"
        if data.employer_requests_refund
        else "Nei (NAV utbetaler direkte)"
    )
    page.right(RIGHT_X, y, refund_answer, size=9, bold=True)
    y -= 15
    refund_val = data.refund_amount_monthly if data.employer_requests_refund else ZERO
    page.text(MARGIN, y, "Refusjonsbeløp per måned", size=9)
    page.right(RIGHT_X, y, f"{_fmt_kr(refund_val)} kr/mnd", size=9.5, bold=True)
    y -= 15
    page.text(MARGIN, y, "Bortfalte naturalytelser per måned", size=9)
    page.right(
        RIGHT_X,
        y,
        f"{_fmt_kr(data.naturalytelser_dropped_monthly)} kr/mnd",
        size=9,
    )
    y -= 20

    page.line(MARGIN, y, RIGHT_X, width=0.6, grey=0.7)
    y -= 16

    # Manual upload guidance
    page.text(MARGIN, y, "VEILEDNING FOR INNSENDING TIL NAV / ALTINN", size=8.5, bold=True)
    y -= 13
    guidance = (
        "Bruk tallene over ved utfylling i NAVs inntektsmeldingstjeneste på nav.no/arbeidsgiver "
        "eller last opp den tilhørende XML-filen i Altinn. Når NAV har behandlet kravet kan du "
        "bokføre refusjonskravet mot konto 1579 / 5800 (eller 5820) og redusert AGA under Lønn."
    )
    for line in _wrap_text(guidance, max_chars=92):
        page.text(MARGIN, y, line, size=8.5)
        y -= 12

    # Footer
    footer_y = MARGIN + 18
    page.line(MARGIN, footer_y + 12, RIGHT_X, width=0.4, grey=0.8)
    page.text(
        MARGIN,
        footer_y,
        "Sammendrag av NAV Inntektsmelding (uten fødselsnummer). Produsert av Myntos.",
        size=7.5,
    )
    page.right(RIGHT_X, footer_y, "Side 1 av 1", size=7.5)

    return _build_pdf([page])
