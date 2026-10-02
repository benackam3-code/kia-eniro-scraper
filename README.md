# Kia e-Niro scraper (AutoScout24 → e-mail)

Každé ráno prohledá AutoScout24 a pošle e-mail jen s **novými nebo zlevněnými** vozy Kia e-Niro 64 kWh.

## Země
DE, FR, IT, BE, NL (konfigurace `COUNTRIES` v `scraper.py`, jdou jednotlivě vypnout).
Dánsko AutoScout24 nenabízí – v logu se vypíše upozornění, je potřeba samostatný zdroj.

## Filtry (`SEARCH_FILTERS`)
- elektro, výkon od 150 kW (praktický identifikátor 64kWh verze)
- první registrace od 2020, max. 120 000 km
- bez deklarovaně poškozených / bouraných vozů, prodejci i soukromníci (Seller: DEALER / PRIVATE / UNKNOWN)

## Hledání vs. upozornění
- `SEARCH_MAX_PRICE = 22000` – sleduje se širší trh, všechna auta se ukládají do `seen_cars.json` (historie cen).
- E-mailem jde jen nové / zlevněné auto s cenou ≤ `ALERT_MAX_PRICE` (19 000 €) **nebo** se skóre ≥ `ALERT_MIN_SCORE` (7).
  U slevy se posuzuje cena po slevě.

## Baterie
- `64 kWh CONFIRMED` – inzerát výslovně uvádí 64 kWh.
- `64 kWh LIKELY` – kapacita neuvedena, ale výkon 150 kW → auto zůstává ve výběru.
- `WRONG_BATTERY` – inzerát uvádí kapacitu pod 60 kWh (např. 39,2 kWh) → auto se úplně vyřadí
  (žádný scoring, e-mail ani záznam v `seen_cars.json`), v logu jen `VYŘAZENO: 39 kWh verze`.
- Spotřeba typu „15,9 kWh/100 km“ se za kapacitu baterie nepovažuje.

## Výbava: ANO / NE / NEZJIŠTĚNO
Tepelné čerpadlo, 11kW / 3fázové AC nabíjení, servisní historie a SoH / certifikát baterie se
rozpoznávají z popisu a výbavy v detailu (DE / EN / FR / IT / NL, `KEYWORDS`).
Když údaj v inzerátu chybí, je **NEZJIŠTĚNO** – nikdy automaticky NE. Rozpor v inzerátu (např.
„3-fasen, 7.2 kW“) je taky NEZJIŠTĚNO.

## Skóre 0–13 (`SCORING`, funkce `score_listing`)
| Kritérium | Body |
|---|---|
| Cena ≤ 16 500 / ≤ 17 500 / ≤ 18 500 / ≤ 19 000 € | 4 / 3 / 2 / 1 |
| Nájezd < 70 000 / < 90 000 / < 110 000 / ≤ 120 000 km | 3 / 2 / 1 / 0 |
| Potvrzené tepelné čerpadlo | +2 |
| Potvrzená 11kW / 3fázová AC nabíječka | +1 |
| Potvrzená servisní historie | +1 |
| Uvedený SoH / certifikát baterie | +2 |

10–13 = **TOP NABÍDKA**, 7–9 = **ZAJÍMAVÉ**. Skóre je jen priorita pro ruční prověření.

## Jak to funguje
1. `scraper.py` načte výsledky pro každou zemi přes Playwright (headless Chromium), data čte z `__NEXT_DATA__`.
2. Odstraní duplicity (stejné ID, nebo shodný dealer + cena + nájezd + rok + název).
3. Porovná se `seen_cars.json` – dál jdou jen NOVÉ a SLEVA (s původní cenou a rozdílem).
4. Pro ně načte detail (při timeoutu 1 retry; když selže i ten, auto zůstává jako „DETAIL NENAČTEN“).
5. Pokud je co hlásit, pošle HTML report přes [Resend](https://resend.com). Jinak e-mail neposílá.
6. GitHub Actions commitne aktualizovaný `seen_cars.json` zpět do repozitáře.

## Lokální spuštění (Windows)
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m playwright install chromium
copy .env.example .env   # a doplň RESEND_API_KEY
python scraper.py --dry-run                     # jen výpis + souhrn, nic neukládá ani neposílá
python scraper.py --dry-run --max-price 25000   # test s jiným SEARCH_MAX_PRICE
python scraper.py --seed                        # před 1. ostrým během: uloží všechna auta, bez e-mailu
python scraper.py --seed --seen-file test.json  # seed do testovacího souboru (produkční stav nedotčen)
python scraper.py --test-email                  # jen testovací e-mail přes Resend (bez scrapingu, seen_cars.json nedotčen)
python scraper.py --headful                     # viditelné okno prohlížeče (debug)
python scraper.py
```

## GitHub Actions
Workflow `.github/workflows/daily_scraper.yml` běží denně v 08:12 pražského času (letní/zimní čas řeší `timezone: 'Europe/Prague'`) a lze ho spustit ručně (*Run workflow*).

V repozitáři nastav **Settings → Secrets and variables → Actions**:
- `RESEND_API_KEY`
- `TO_EMAIL` (např. `benackam3@gmail.com`)
- `FROM_EMAIL` (`onboarding@resend.dev`)

Odesílání ověříš lokálně přes `python scraper.py --test-email` (s vyplněným `.env`). Když chybí některá proměnná
nebo Resend e-mail odmítne, skript vypíše příčinu a skončí s exit code 1.

> S odesílatelem `onboarding@resend.dev` Resend doručuje jen na e-mail, pod kterým je založený Resend účet.

## Poznámky
- Mobile.de bylo opuštěno: jeho ochrana Akamai Bot Manager blokuje automatizované prohlížeče.
- Vozy, které detail označí jako havarované (`hadAccident`), se do reportu nezařadí.
