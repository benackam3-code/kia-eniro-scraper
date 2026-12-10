# Kia e-Niro scraper + LLM scoring (Python)

Každé ráno prohledá AutoScout24 a pošle e-mail jen s **novými nebo zlevněnými** vozy Kia e-Niro 64 kWh.
S nastaveným OpenAI API klíčem si LLM vyžádá výpočet skóre pomocí Python nástroje a po obdržení
výsledku napíše české vysvětlení ke každému vozu. Komentář se zobrazí v e-mailovém reportu.

## Úkol do kurzu: Python skript pro LLM API

Zadání: **zavolat LLM API, použít nástroj a vrátit výsledek zpět LLM**.

| Požadavek | Implementace |
|---|---|
| Volání LLM API | `client.responses.create()` v [llm_scoring.py](llm_scoring.py), oficiální OpenAI Python SDK |
| Použití nástroje | Model vrátí `function_call` pro `score_listings`; Python spustí výpočet v [scoring.py](scoring.py) |
| Výsledek zpět LLM | Druhé volání API obsahuje `function_call_output` a odpovídající `call_id` |
| Konečná odpověď | Model vrátí JSON s českými komentáři; Python je spojí s vypočtenými skóre podle id |

**Nejkratší ukázka pro lektora: `python llm_demo.py`.** Používá skutečné LLM API a dva fiktivní
vozy z [examples/listings.json](examples/listings.json). Nepotřebuje AutoScout24, Chromium ani Resend.

### Spuštění ukázky (Python 3.11+)

Ve Windows / PowerShellu:

```powershell
git clone https://github.com/benackam3-code/kia-eniro-scraper.git
cd kia-eniro-scraper
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

Na macOS / Linuxu použij `python3 -m venv .venv`, `source .venv/bin/activate` a `cp .env.example .env`.

Do `.env` doplň **vlastní `OPENAI_API_KEY`** z [OpenAI Platform](https://platform.openai.com/api-keys).
Pro ukázku nejsou potřeba e-mailové proměnné. `.env` je v `.gitignore` a nepatří do repozitáře.
Výchozí model je `gpt-6.1-terra`; lze jej změnit přes `OPENAI_MODEL` nebo argument `--model`
na dostupný model podporující Responses API, function calling, Structured Outputs a `reasoning.effort=low`.

```powershell
python llm_demo.py
python llm_demo.py --input examples/listings.json
```

Skript vypíše čtyři kroky: **Python → LLM → nástroj → výsledek zpět LLM → odpověď**.
Potom zobrazí JSON s `score`, `score_breakdown`, `category` a `llm_comment`.
Ukázkový vůz A má **13/13**, vůz B **4/13**; formulace komentářů se může lišit.
Chybějící klíč nebo chyba API ukázku ukončí s návratovým kódem 1. Ukázka nepředstírá LLM odpověď.

### Jak probíhá LLM scoring

1. Python odešle parametry vozů a definici nástroje `score_listings` do OpenAI Responses API.
2. První odpověď obsahuje `function_call`. Volba nástroje je vynucená, aby se tento krok nepřeskočil.
3. Python zavolá `score_listings()` nad původními daty, spočítá skóre 0–13 a rozpad bodů.
4. Druhé volání LLM obsahuje původní konverzaci, volání nástroje a `function_call_output` s výsledky.
5. LLM vysvětlí skóre a navrhne, co ověřit u prodejce. Odpověď má definované JSON schéma a kontrolují se id vozů.

Nástroj nebere argumenty: pracuje nad aktuální dávkou vozů, kterou drží Python. Model tak nemůže
přepsat cenu, nájezd nebo výbavu. Číselné skóre v reportu pochází z nástroje; LLM dodává slovní komentář.
Pravidla zůstávají stejná při každém běhu, ať scoring vyvolá LLM nebo se použije lokální režim.

Jedna dávka obsahuje nejvýše **10 vozů** a používá **dvě API volání** (případné opakování požadavku navíc).
Denní scraper rozdělí více vozů do dávek. OpenAI API spotřebovává účtované tokeny.
Posílají se jen vybrané parametry vozů, nikoli celý popis, fotografie nebo nastavení e-mailu.
Požadavky používají `store=False`; pro druhý krok se předává i šifrovaný reasoning kontext.

Dokumentace: [OpenAI function calling](https://developers.openai.com/api/docs/guides/function-calling).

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

## Skóre 0–13 (`SCORING` a funkce `score_listing` v `scoring.py`)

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
5. Nové / zlevněné kandidáty ohodnotí přes LLM + nástroj, pokud je nastavený `OPENAI_API_KEY`.
   Bez klíče nebo s `--no-llm` použije lokální pravidla. Při chybě API použije lokální scoring pro danou
   dávku a vypíše varování. V reportu je uveden zdroj skóre; LLM komentář se přidá jen po úspěšném API běhu.
6. Vybere auta splňující ALERT a pošle HTML report přes [Resend](https://resend.com). Jinak e-mail neposílá.
7. GitHub Actions commitne aktualizovaný `seen_cars.json` zpět do repozitáře.

`--dry-run` standardně nevolá LLM ani s nastaveným klíčem. Pro skutečný API test použij
`--dry-run --llm`. Režimy `--seed` a `--test-email` LLM nevolají.

## Lokální spuštění (Windows)

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m playwright install chromium
# Pokud ještě nemáš .env: copy .env.example .env (doplň Resend a případně OpenAI klíč)

python scraper.py --dry-run                     # jen výpis + souhrn, nic neukládá ani neposílá
python scraper.py --dry-run --llm               # skutečné LLM API, bez e-mailu a uložení stavu
python scraper.py --no-llm                      # běžný běh, scoring jen lokálně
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
- `OPENAI_API_KEY` – zapne LLM scoring při běžném denním běhu

Volitelná **Actions variable** `OPENAI_MODEL` přepíše výchozí `gpt-6.1-terra`.
Bez OpenAI klíče zůstává funkční lokální scoring. Samotné `--llm` bez klíče skončí chybou před scrapingem.

Odesílání ověříš lokálně přes `python scraper.py --test-email` (s vyplněným `.env`). Když chybí některá proměnná
nebo Resend e-mail odmítne, skript vypíše příčinu a skončí s exit code 1.

> S odesílatelem `onboarding@resend.dev` Resend doručuje jen na e-mail, pod kterým je založený Resend účet.

## Testy bez API klíče

```powershell
python -m unittest discover -s tests -v
```

Testy používají skutečné OpenAI SDK se simulovanou HTTP odpovědí. Ověřují oba požadavky API,
vrácení výsledku se správným `call_id`, zachování kontextu, bodové hranice, přiřazení komentářů,
chyby odpovědí, lokální režim při selhání API a bezpečné vložení textu do HTML reportu.
Neodesílají e-maily, neprovádějí scraping ani nevolají živé LLM API.

## Poznámky

- Mobile.de bylo opuštěno: jeho ochrana Akamai Bot Manager blokuje automatizované prohlížeče.
- Vozy, které detail označí jako havarované (`hadAccident`), se do reportu nezařadí.
