---
title: Configure benefits, garnishments, custom pay codes, and portal links
description: How a person registers taxable benefits-in-kind (naturalytelser such as 2026 EKOM and firmabil), garnishments and union deductions (utleggstrekk, bidragstrekk, fagforening), custom pay codes (lønnsarter including styrehonorar, frilanser, and kår), and employee self-service portal links on the Lønn page in Myntos. Use when someone asks about EKOM, firmabil, naturalytelser, utleggstrekk, bidragstrekk, fagforeningstrekk, styrehonorar, frilanser, kår, lønnsarter, or linking a user to Min lønn.
pages: /lonn/
skill: myntos-lonn
---

# Configure benefits, garnishments, custom pay codes, and portal links

On «Lønn» (`/lonn/`), you can register recurring taxable benefits-in-kind
(naturalytelser), wage garnishments and union deductions (utleggstrekk,
bidragstrekk, fagforening), custom pay codes (lønnsarter) for board fees,
freelancers, and kår, and link employees to their Myntos user account for
self-service access on «Min lønn».

## They might ask

- «Hvordan legger jeg inn EKOM (telefon/internett) eller firmabil på en ansatt?»
- «Hvordan registrerer jeg utleggstrekk fra namsmannen eller fagforeningstrekk?»
- «Hvordan bokfører jeg styrehonorar, frilanser eller kår i lønnskjøringen?»
- «Hvordan oppretter jeg egne lønnsarter med egen konto og a-melding-kode?»
- «Hvordan gir jeg en ansatt tilgang til sine egne lønnsslipper i Min lønn?»
- "How do I set up EKOM, company car benefits, garnishments, or board fees in Myntos?"

## Before they start

- They need the role «Medlem», «Administrator» or «Eier» to edit payroll
  configuration («Leser» and «Revisor» can only view).
- Employees must already be registered under «Ansatte og skattekort».

## Steps

### Link an employee to the self-service portal (Min lønn)

1. Open «Lønn» (`https://myntos.no/lonn/`) and scroll to «Ansatte og skattekort».
2. Click «Koble bruker» on the employee's row.
3. Choose the employee's account under «Myntos-bruker i selskapet» and click
   «Lagre brukerkobling». The employee can now open «Min lønn» (`/min-lonn/`)
   to view and download their own payslips and annual summaries.

### Add taxable benefits (EKOM, firmabil, forsikring)

1. Scroll to «Naturalytelser, utleggstrekk og lønnsarter» → «Naturalytelser
   (EKOM, firmabil, forsikring)» and click «Legg til naturalytelse».
2. Choose «Ansatt» and «Type naturalytelse»:
   - For `EKOM (telefon / bredbånd — 366 kr/mnd)`, Myntos applies the 2026
     statutory cap of `366,00 kr/mnd` (`4 392 kr/år`) automatically.
   - For `Firmabil (standardregel 30 % / 20 %)`, fill in «Listepris som ny
     (kr)» and «Førstegangsregistrert (år)» to calculate the 2026 monthly
     taxable benefit automatically (30 % up to `362 300 kr` + 20 % above,
     reduced to 75 % basis when older than 3 years on January 1).
     A payroll run works the figure out again for its own year, so a car
     that passes three years later drops to the 75 % basis by itself; a
     value typed into «Skattepliktig verdi per måned (kr)» is never changed.
   - For `Skattepliktig forsikring`, `Fri bolig / losji`, or `Annen
     naturalytelse`, enter «Skattepliktig verdi per måned (kr)».
3. Fill in «Beskrivelse», «Startdato», and optional «Sluttdato (valgfritt)»,
   then click «Lagre naturalytelse».
4. Active benefits automatically increase forskuddstrekk and AGA basis on
   payroll runs without increasing net cash payout, book NS 4102
   `5200/5210/5220/5230/5280` against motkonto `5290`, and report
   `naturalytelse` in A-melding.

### Add garnishments and recurring deductions

1. Under «Utleggstrekk, bidragstrekk og fagforening», click «Legg til fast trekk».
2. Choose «Ansatt», «Trekktype» (`Utleggstrekk`, `Bidragstrekk`,
   `Fagforeningskontingent`, or `Annet fast lønnstrekk`), and fill in
   «Kreditor / mottaker», optional «Kontonummer kreditor (11 siffer, valgfritt)»,
   optional «KID (valgfritt)», either «Fast beløp per måned (kr)» or «Eller
   prosent av bruttolønn (%)», optional «Total gjeld / maksbeløp (kr, valgfritt)»,
   «Startdato», and optional «Sluttdato (valgfritt)».
3. Click «Lagre fast trekk».
4. On every payroll run, active deductions reduce net payout and book to
   `2620` (utleggstrekk/bidragstrekk) or `2690` (fagforening/annet). When
   «Total gjeld / maksbeløp» is set, Myntos caps the final deduction at the
   remaining balance and updates «Trukket / restgjeld» automatically on posting
   (and rolls it back if the run is reversed).

### Create custom pay codes and run styrehonorar, frilanser, or kår

1. Under «Egendefinerte lønnsarter (styrehonorar, frilanser, kår m.m.)», click
   «Ny lønnsart».
2. Fill in «Kode», «Navn», and «Kategori». Picking `Styrehonorar`,
   `Frilanser / oppdragstaker`, or `Kår / føderåd` fills in the Norwegian NS
   4102 defaults (`5330` / `5300`), AGA flag, feriepenger flag (off for board
   fees, freelancers, and kår), and A-melding description automatically.
3. Click «Opprett lønnsart».
4. When creating a payroll run under «Ny lønnskjøring», click «Legg til
   variabel linje» and select either your custom «Lønnsart (valgfritt)» or
   pick `Styrehonorar`, `Frilanser / oppdragstaker`, or `Kår / føderåd`
   directly in «Type».

## Good to know

- An AI agent with a key can configure benefits, custom pay codes, and
  deductions, but cannot set or change «Kontonummer kreditor» (rule 5 blocks
  payee account numbers for API keys). Enter the creditor account number
  directly on `/lonn/`.
- You can pause any benefit or deduction temporarily with «Deaktiver» without
  losing its history.

## Related

- [Use the employee self-service portal (Min lønn)](https://myntos.no/llms/help/payroll/use-employee-self-service-portal.md)
- [Run monthly payroll and download payslips](https://myntos.no/llms/help/payroll/run-monthly-payroll.md)
- [Submit A-melding and reconcile A07](https://myntos.no/llms/help/payroll/submit-a-melding-and-reconcile.md)
- An agent with a key can manage benefits, deductions, and pay codes via the API:
  [myntos-lonn](https://myntos.no/llms/skills/myntos-lonn.md)
