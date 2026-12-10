"""Samostatná ukázka pro kurz: python llm_demo.py (vyžaduje OPENAI_API_KEY)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from dotenv import load_dotenv
from openai import APIError

from llm_scoring import BATCH_SIZE, analyze_listings

BASE_DIR = Path(__file__).resolve().parent


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=BASE_DIR / "examples" / "listings.json",
                        help="JSON seznam nejvýše 10 vozů ve formátu ukázky")
    parser.add_argument("--model", help="přepíše OPENAI_MODEL")
    args = parser.parse_args()
    load_dotenv(BASE_DIR / ".env")
    try:
        listings = json.loads(args.input.read_text(encoding="utf-8"))
        if not isinstance(listings, list) or not listings or len(listings) > BATCH_SIZE:
            raise ValueError(f"Vstup musí být neprázdný JSON seznam nejvýše {BATCH_SIZE} vozů.")
        if any(not isinstance(car, dict) for car in listings):
            raise ValueError("Každý vůz musí být JSON objekt.")
        result = analyze_listings(listings, model=args.model, trace=print)
    except APIError as exc:
        print(f"CHYBA OpenAI API: {type(exc).__name__}. Ověř klíč, dostupnost modelu a API kredit.")
        return 1
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"CHYBA: {exc}")
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
