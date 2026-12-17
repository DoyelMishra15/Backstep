# Algorithm

## Observations per case
`I` seed state, `B`, `B'` old version on `I` (twice), `W` new version on `I`, `R` old version on `W`, and `R'` (a repeat of the old run on `W`, only taken when a finding needs confirming). States cover every key in the case footprint plus any stray key found.

## Case-level rules
| Rule | Condition | Result |
|---|---|---|
| E1 | infrastructure error, state reset failed | INCONCLUSIVE (INFRA / RESET_FAILED) |
| E2 | old version failed on `I` | INCONCLUSIVE (BASELINE_INVALID) |
| E3 | new version failed on `I` | INCONCLUSIVE (NEW_EVENT_FAILED) |
| E4 | old version failed on `W`, succeeded on `I`, failure reproduced | ROLLBACK_CRASH |
| E5 | failure on `W` not reproduced | INCONCLUSIVE (FLAKY) |

## Item-level rules (an item present or absent as a whole)
I1 the old version deletes the item on `I` too and on `W` → PRESERVED (deletion is its normal behaviour). I2 it deletes on `I` but not on `W` → REVIEW_REQUIRED. I3 the new version removed the item and it stays removed → PRESERVED. I4 the new version removed it but the old version brought it back → REVIEW_REQUIRED. I5 the item exists after the new write and is gone after the old version ran, although the old version normally keeps it → POTENTIAL_DROP. P1 the baselines disagree on whether the item exists → INCONCLUSIVE.

## Unit-level rules
Units are attribute paths. Maps that are present in every state are recursed into; everything else (scalars, lists, sets, maps missing in some state) is a leaf. Values are typed: missing ≠ NULL ≠ "" ≠ 0 ≠ false; numbers compare exactly as decimals; sets ignore order; lists do not.

* P0 volatile path (declared with a reason): excluded from the verdict, still listed in the report.
* P1 `B ≠ B'` → INCONCLUSIVE (UNSTABLE_BASELINE).
* P2 new did not change it (`W = I`): PRESERVED if `R = B`, else REVIEW_REQUIRED (P3).
* If new changed it and old normally does not (`B = I`): P4a `R = W` PRESERVED; P4b `R` absent → POTENTIAL_DROP; P4c `R = I` → POTENTIAL_REVERT; P4d otherwise → POTENTIAL_OVERWRITE.
* If both change it: P5a `R = W` PRESERVED; P5b otherwise REVIEW_REQUIRED.
* Derived paths (declared with a reason) are still compared; a loss verdict is capped at REVIEW_REQUIRED and the would-be verdict is recorded.
* CONFIRM: a loss or review finding must reproduce in the repeat run on `W`; otherwise it becomes INCONCLUSIVE (UNSTABLE_ROLLBACK_RESULT).
* NO_EFFECT: if no non-excluded unit differs between `I` and `W` and the case would otherwise be PRESERVED, it is INCONCLUSIVE (a more severe finding is never lowered). A test that changed nothing cannot show safety.

Case verdict = most severe unit/item verdict (CRASH > DROP > OVERWRITE > REVERT > REVIEW > INCONCLUSIVE > PRESERVED).

## Integrity (v0.2)
Case results carry `manifest_digest` and `case_hash`; on resume they must equal the current manifest, else the run is rejected. A case whose cleanup could not be verified is downgraded from PRESERVED to INCONCLUSIVE (cause `CLEANUP_FAILED`) and the run stops; the gate is then at best INCOMPLETE.

## Gate
FAIL on any loss or crash. NEEDS_ACKNOWLEDGEMENT for unacknowledged REVIEW/INCONCLUSIVE. INCOMPLETE if cases did not run. PASS otherwise. Acknowledgements need a reason and can be scoped by path and cause; loss and crash cannot be acknowledged.

## Case file format
```json
{
  "id": "c01_attribute_dropped", "title": "...", "description": "...",
  "seeds": [{"pk": "ORDER#1001", "status": "paid", "total": 250}],
  "new_event": {"op": "set_gift_note", "pk": "ORDER#1001", "gift_note": "Happy birthday"},
  "old_event": {"op": "set_address", "pk": "ORDER#1001", "address": {"street": "..", "city": "..", "zip": ".."}},
  "declarations": {"volatile": {"updated_at": "reason"}, "derived": {"total": "reason"}},
  "acknowledged": [{"verdict": "REVIEW_REQUIRED", "path": "updated_at", "reason": "checked by hand"}],
  "expected": {}
}
```
Plain JSON: strings, integers, booleans, null, objects, arrays. Floats are rejected; use `{"$n": "12.50"}`, `{"$ss": [...]}`, `{"$ns": [...]}`, `{"$b": "<base64>"}`, `{"$bs": [...]}`.
