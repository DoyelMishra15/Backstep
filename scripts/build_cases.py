"""Writes cases/orders/*.json.

The expected states are written out by hand below, from reading the sample apps, and are
independent of the comparison engine. tests/offline checks the real handlers and the engine
against them. Run: python scripts/build_cases.py
"""

import json
from pathlib import Path

PK = "ORDER#1001"
T0, T1, T2 = "2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z"
ADDR = {"street": "12 MG Road", "city": "Pune", "zip": "411001"}
ADDR2 = {"street": "7 FC Road", "city": "Pune", "zip": "411004"}
LINE_A = {"sku": "A1", "qty": 1, "price": 250}
LINE_B = {"sku": "B2", "qty": 1, "price": 100, "discount": 10}

S1 = {"pk": PK, "status": "paid", "address": ADDR, "items": [LINE_A], "total": 250, "updated_at": T0}
S2 = {**S1, "status": "pending"}
S3 = {**S1, "promo_code": "SAVE10", "promo_history": ["SAVE10"]}

OLD_ADDR = {"op": "set_address", "pk": PK, "address": ADDR2, "now": T2}
OLD_EFFECT = {"address": ADDR2, "updated_at": T2}  # what either old version always does to the address


def patch(**sets):
    """A state patch relative to the seed. Use remove=[...] for removed attributes."""
    remove = sets.pop("remove", [])
    return {PK: {"set": sets, "remove": remove}}


ABSENT = {PK: None}
CASES = []


def case(cid, title, description, seed, new_event, old_event, unsafe, corrected, declarations=None):
    CASES.append({
        "id": cid, "title": title, "description": description, "seeds": [seed],
        "new_event": new_event, "old_event": old_event,
        "declarations": declarations or {"volatile": {}, "derived": {}},
        "expected": {"unsafe": unsafe, "corrected": corrected},
    })


def exp(verdict, cause, findings, states, excluded=()):
    return {"verdict": verdict, "cause": cause, "findings": findings, "excluded": list(excluded), "states": states}


# c01 -------------------------------------------------------------
case("c01_attribute_dropped", "New attribute dropped by a full-model write",
     "The new version stores gift_note. The old version rewrites the whole order from its own model.",
     S1, {"op": "set_gift_note", "pk": PK, "gift_note": "Happy birthday"}, OLD_ADDR,
     exp("POTENTIAL_DROP", None, {"gift_note": "POTENTIAL_DROP"},
         {"B": patch(**OLD_EFFECT), "W": patch(gift_note="Happy birthday"), "R": patch(**OLD_EFFECT)}),
     exp("PRESERVED", None, {},
         {"B": patch(**OLD_EFFECT), "W": patch(gift_note="Happy birthday"), "R": patch(gift_note="Happy birthday", **OLD_EFFECT)}))

# c02 -------------------------------------------------------------
case("c02_unknown_enum_overwritten", "Unknown status coerced to a different value",
     "The new version sets status gift_hold. The old version does not know it and coerces it to pending.",
     S1, {"op": "set_status", "pk": PK, "status": "gift_hold"}, OLD_ADDR,
     exp("POTENTIAL_OVERWRITE", None, {"status": "POTENTIAL_OVERWRITE"},
         {"B": patch(**OLD_EFFECT), "W": patch(status="gift_hold"), "R": patch(status="pending", **OLD_EFFECT)}),
     exp("PRESERVED", None, {},
         {"B": patch(**OLD_EFFECT), "W": patch(status="gift_hold"), "R": patch(status="gift_hold", **OLD_EFFECT)}))

# c03 -------------------------------------------------------------
case("c03_unknown_enum_reverted", "Unknown status reverted to its original value",
     "The original status is pending. The new version sets gift_hold; the old version coerces it back to pending.",
     S2, {"op": "set_status", "pk": PK, "status": "gift_hold"}, OLD_ADDR,
     exp("POTENTIAL_REVERT", None, {"status": "POTENTIAL_REVERT"},
         {"B": patch(**OLD_EFFECT), "W": patch(status="gift_hold"), "R": patch(**OLD_EFFECT)}),
     exp("PRESERVED", None, {},
         {"B": patch(**OLD_EFFECT), "W": patch(status="gift_hold"), "R": patch(status="gift_hold", **OLD_EFFECT)}))

# c04 -------------------------------------------------------------
case("c04_removed_value_restored", "Removed promo code restored from history",
     "The new version removes promo_code. The old version restores it from promo_history.",
     S3, {"op": "clear_promo", "pk": PK}, OLD_ADDR,
     exp("POTENTIAL_REVERT", None, {"promo_code": "POTENTIAL_REVERT"},
         {"B": patch(**OLD_EFFECT), "W": patch(remove=["promo_code"]), "R": patch(**OLD_EFFECT)}),
     exp("PRESERVED", None, {},
         {"B": patch(**OLD_EFFECT), "W": patch(remove=["promo_code"]), "R": patch(remove=["promo_code"], **OLD_EFFECT)}))

# c05 -------------------------------------------------------------
case("c05_intentional_delete", "Intentional delete is not loss",
     "The new version deletes the order; the old version finds nothing and does nothing.",
     S1, {"op": "delete_order", "pk": PK}, OLD_ADDR,
     exp("PRESERVED", None, {}, {"B": patch(**OLD_EFFECT), "W": ABSENT, "R": ABSENT}),
     exp("PRESERVED", None, {}, {"B": patch(**OLD_EFFECT), "W": ABSENT, "R": ABSENT}))

# c06 / c07 -------------------------------------------------------
NEW_LINE = {"op": "add_line", "pk": PK, "sku": "B2", "price": 100, "discount": 10}
W_LINE = {"items": [LINE_A, LINE_B], "total": 340}
case("c06_derived_total_declared", "Derived total recomputed (declared)",
     "The new version adds a discounted line (total 340). The old version recomputes 350 and keeps the line list.",
     S1, NEW_LINE, OLD_ADDR,
     exp("REVIEW_REQUIRED", None, {"total": "REVIEW_REQUIRED"},
         {"B": patch(**OLD_EFFECT), "W": patch(**W_LINE), "R": patch(items=[LINE_A, LINE_B], total=350, **OLD_EFFECT)}),
     exp("PRESERVED", None, {}, {"B": patch(**OLD_EFFECT), "W": patch(**W_LINE), "R": patch(**W_LINE, **OLD_EFFECT)}),
     declarations={"volatile": {}, "derived": {"total": "total is computed from the line items"}})
case("c07_derived_total_undeclared", "Derived total recomputed (not declared)",
     "Same as c06 without a declaration: the changed total is reported as an overwrite.",
     S1, NEW_LINE, OLD_ADDR,
     exp("POTENTIAL_OVERWRITE", None, {"total": "POTENTIAL_OVERWRITE"},
         {"B": patch(**OLD_EFFECT), "W": patch(**W_LINE), "R": patch(items=[LINE_A, LINE_B], total=350, **OLD_EFFECT)}),
     exp("PRESERVED", None, {}, {"B": patch(**OLD_EFFECT), "W": patch(**W_LINE), "R": patch(**W_LINE, **OLD_EFFECT)}))

# c08 / c09 -------------------------------------------------------
SHIP = {"op": "ship", "pk": PK, "now": T1}
W_SHIP = {"status": "shipped", "updated_at": T1}
case("c08_timestamp_volatile_declared", "Timestamp declared volatile",
     "Both versions stamp updated_at. It is declared volatile with a reason, so it is excluded but still listed.",
     S1, SHIP, OLD_ADDR,
     exp("PRESERVED", None, {}, {"B": patch(**OLD_EFFECT), "W": patch(**W_SHIP), "R": patch(status="shipped", **OLD_EFFECT)},
         excluded=["updated_at"]),
     exp("PRESERVED", None, {}, {"B": patch(**OLD_EFFECT), "W": patch(**W_SHIP), "R": patch(status="shipped", **OLD_EFFECT)},
         excluded=["updated_at"]),
     declarations={"volatile": {"updated_at": "set from the request time by both versions"}, "derived": {}})
case("c09_timestamp_undeclared_review", "Timestamp not declared",
     "Same as c08 without a declaration: the difference cannot be attributed, so a person must review it.",
     S1, SHIP, OLD_ADDR,
     exp("REVIEW_REQUIRED", None, {"updated_at": "REVIEW_REQUIRED"},
         {"B": patch(**OLD_EFFECT), "W": patch(**W_SHIP), "R": patch(status="shipped", **OLD_EFFECT)}),
     exp("REVIEW_REQUIRED", None, {"updated_at": "REVIEW_REQUIRED"},
         {"B": patch(**OLD_EFFECT), "W": patch(**W_SHIP), "R": patch(status="shipped", **OLD_EFFECT)}))

# c10 -------------------------------------------------------------
case("c10_no_effect", "New event changes nothing",
     "The new event sets the status it already has. Nothing changed, so nothing can be tested.",
     S1, {"op": "set_status", "pk": PK, "status": "paid"}, OLD_ADDR,
     exp("INCONCLUSIVE", "NO_EFFECT", {}, {"B": patch(**OLD_EFFECT), "W": patch(), "R": patch(**OLD_EFFECT)}),
     exp("INCONCLUSIVE", "NO_EFFECT", {}, {"B": patch(**OLD_EFFECT), "W": patch(), "R": patch(**OLD_EFFECT)}))

# c11 -------------------------------------------------------------
LABEL = {"op": "label", "pk": PK}
case("c11_rollback_crash", "Old version crashes only on new data",
     "The old label operation works on the original data but raises on status gift_hold.",
     S1, {"op": "set_status", "pk": PK, "status": "gift_hold"}, LABEL,
     exp("ROLLBACK_CRASH", "OLD_VERSION_FAILS_ON_NEW_DATA", {}, {"B": patch(), "W": patch(status="gift_hold"), "R": {"error": "KeyError"}}),
     exp("PRESERVED", None, {}, {"B": patch(), "W": patch(status="gift_hold"), "R": patch(status="gift_hold")}))

# c12 -------------------------------------------------------------
VOL = "$volatile"
case("c12_unstable_baseline", "Old version is not repeatable",
     "The old operation stamps the real clock, so B and B' differ. The verdict for updated_at is inconclusive.",
     S1, {"op": "set_status", "pk": PK, "status": "shipped"}, {"op": "set_address_clock", "pk": PK, "address": ADDR2},
     exp("INCONCLUSIVE", "UNSTABLE_BASELINE", {"updated_at": "INCONCLUSIVE"},
         {"B": patch(address=ADDR2, updated_at=VOL), "W": patch(status="shipped"), "R": patch(status="shipped", address=ADDR2, updated_at=VOL)}),
     exp("INCONCLUSIVE", "UNSTABLE_BASELINE", {"updated_at": "INCONCLUSIVE"},
         {"B": patch(address=ADDR2, updated_at=VOL), "W": patch(status="shipped"), "R": patch(status="shipped", address=ADDR2, updated_at=VOL)}))

# c13 -------------------------------------------------------------
case("c13_null_vs_missing", "Explicit null is not missing",
     "The new version stores gift_note as an explicit NULL. A missing attribute after rollback is a loss.",
     S1, {"op": "set_gift_note_null", "pk": PK}, OLD_ADDR,
     exp("POTENTIAL_DROP", None, {"gift_note": "POTENTIAL_DROP"},
         {"B": patch(**OLD_EFFECT), "W": patch(gift_note=None), "R": patch(**OLD_EFFECT)}),
     exp("PRESERVED", None, {}, {"B": patch(**OLD_EFFECT), "W": patch(gift_note=None), "R": patch(gift_note=None, **OLD_EFFECT)}))

# c14 -------------------------------------------------------------
FLAGS = {"gift_wrap": False, "loyalty_points": 0, "gift_message": ""}
case("c14_zero_false_empty", "False, zero and empty string are real values",
     "The new version stores false, 0 and an empty string. Losing them is a loss, not 'nothing'.",
     S1, {"op": "set_flags", "pk": PK}, OLD_ADDR,
     exp("POTENTIAL_DROP", None, {"gift_wrap": "POTENTIAL_DROP", "loyalty_points": "POTENTIAL_DROP", "gift_message": "POTENTIAL_DROP"},
         {"B": patch(**OLD_EFFECT), "W": patch(**FLAGS), "R": patch(**OLD_EFFECT)}),
     exp("PRESERVED", None, {}, {"B": patch(**OLD_EFFECT), "W": patch(**FLAGS), "R": patch(**FLAGS, **OLD_EFFECT)}))

# c15 -------------------------------------------------------------
ADDR_LM = {**ADDR, "landmark": "Near temple"}
case("c15_nested_attribute_loss", "Nested attribute lost inside a map",
     "The new version adds address.landmark. The old version replaces the whole address map.",
     S1, {"op": "set_landmark", "pk": PK, "landmark": "Near temple"}, OLD_ADDR,
     exp("POTENTIAL_DROP", None, {"address.landmark": "POTENTIAL_DROP"},
         {"B": patch(**OLD_EFFECT), "W": patch(address=ADDR_LM), "R": patch(**OLD_EFFECT)}),
     exp("PRESERVED", None, {},
         {"B": patch(**OLD_EFFECT), "W": patch(address=ADDR_LM), "R": patch(address={**ADDR2, "landmark": "Near temple"}, updated_at=T2)}))


def main():
    out = Path(__file__).resolve().parent.parent / "cases" / "orders"
    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob("*.json"):
        old.unlink()
    for entry in CASES:
        (out / f"{entry['id']}.json").write_text(json.dumps(entry, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    print(f"wrote {len(CASES)} cases to {out}")


if __name__ == "__main__":
    main()
