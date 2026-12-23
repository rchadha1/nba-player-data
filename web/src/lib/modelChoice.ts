// Every contract's chance = 90% model + 10% Kalshi's mid ("Blend"). Halfway test 2026-11-24: more
// accurate on all 5 nights. The Original | Blend switch was removed 2026-12-22 (no clear difference in
// results; the user only used Blend since Dec 1). Server-side pick logging (bet_grader.py) stays on the
// unblended model so the open tests stay consistent.
export const BLEND_WEIGHT = 0.9;
