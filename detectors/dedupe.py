"""
Report one element once, however many steps it was seen at.

In a single-page app the DOM persists between steps, so the same mandatory
consent box, the same faint "Sponsored" label or the same lopsided
accept/decline pair is captured -- and was reported -- at every step. DP-02
and DP-12 already de-duplicated by the element's identity; the other
element-level patterns did not, so one design choice became three or four
findings. The first sighting is kept and the later steps are listed on it.
"""
from typing import Dict, List, Tuple

# What makes two findings the same element, per pattern.
IDENTITY: Dict[str, Tuple[str, ...]] = {
    "DP-03": ("quoted_text",),
    "DP-04": ("control_id", "label_text", "modal_signature"),
    "DP-06": ("accept_text", "decline_text"),
    "DP-09": ("disclosure_text",),
    "DP-11": ("quoted_text",),
    "DP-13": ("signature", "href", "anchor_text"),
    # The same pop-up coming back at steps 2, 3 and 4 is one nagging
    # finding with the later steps listed, as in the extension.
    "DP-10": ("modal_signature",),
    # The same price card or the same page-wide right-click block, captured
    # again at every step of a single-page app.
    "DPAF-SN-RP": ("claimed_was_price", "claimed_now_price"),
    "DPAF-OB-PC": ("css_or_js_blocking_selection",),
}


def _identity(v):
    keys = IDENTITY.get(v.pattern_code)
    if not keys:
        return None
    ev = v.evidence or {}
    values = tuple(" ".join(str(ev.get(k) or "").lower().split()) for k in keys)
    if not any(values):
        return None
    return (v.pattern_code,) + values


def dedupe_across_steps(violations: List) -> List:
    out, first = [], {}
    for v in violations:
        ident = _identity(v)
        if ident is None:
            out.append(v)
            continue
        kept = first.get(ident)
        if kept is None:
            first[ident] = v
            out.append(v)
            continue
        if v.step_name != kept.step_name:
            also = kept.evidence.setdefault("also_seen_at_steps", [])
            if v.step_name not in also:
                also.append(v.step_name)
    return out
