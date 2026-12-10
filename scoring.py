"""Společná bodová pravidla pro lokální běh i nástroj volaný LLM."""

from __future__ import annotations

from copy import deepcopy

ANO, NE, NEZJISTENO = "ANO", "NE", "NEZJIŠTĚNO"

# Horní hranice včetně; první vyhovující pásmo vyhrává.
SCORING = {
    "price": [(16_500, 4), (17_500, 3), (18_500, 2), (19_000, 1)],
    "mileage": [(69_999, 3), (89_999, 2), (109_999, 1), (120_000, 0)],
    "features": {"heat_pump": 2, "ac_11kw": 1, "service_history": 1, "soh": 2},
}
MAX_SCORE = SCORING["price"][0][1] + SCORING["mileage"][0][1] + sum(SCORING["features"].values())
TOP_SCORE = 10
INTERESTING_SCORE = 7


def band_points(value: int | None, bands: list[tuple[int, int]]) -> int:
    if value is None:
        return 0
    for upper, points in bands:
        if value <= upper:
            return points
    return 0


def score_listing(listing: dict) -> None:
    """Doplní skóre 0–13, rozpad bodů a kategorii. Body jen za potvrzené údaje."""
    features = listing.get("features") or {}
    breakdown = {
        "price": band_points(listing.get("price"), SCORING["price"]),
        "mileage": band_points(listing.get("mileage"), SCORING["mileage"]),
        **{key: points if features.get(key) == ANO else 0
           for key, points in SCORING["features"].items()},
    }
    score = sum(breakdown.values())
    listing["score"] = score
    listing["score_breakdown"] = breakdown
    listing["category"] = (
        "TOP NABÍDKA" if score >= TOP_SCORE else "ZAJÍMAVÉ" if score >= INTERESTING_SCORE else "běžná nabídka"
    )


def score_listings(listings: list[dict]) -> list[dict]:
    """Výpočetní nástroj: ohodnotí kopie původních dat, vstup nemění."""
    scored = deepcopy(listings)
    for listing in scored:
        score_listing(listing)
    return scored
