"""
Flow-level detectors: the CCPA patterns that are properties of a JOURNEY
rather than of a single rendered page.

`layer1_rules.py` answers questions about one state, or about a price at
step 1 versus step 4. The five patterns here need something the per-page
rules structurally cannot see:

  DP-04 Forced Action     — what the page DEMANDS before it will proceed
  DP-05 Subscription Trap — the asymmetry between the signup and cancel paths
  DP-10 Nagging           — whether a refusal was honoured across page loads
  DP-12 SaaS Billing      — recurring consent, separated from one-off sneaking
  DP-13 Rogue Malware     — alert framing paired with an install call to action

Every detector states its evidence tier and routes its confidence through
`clamp_confidence()`, so none of them can report more certainty than the
kind of evidence it actually has. Two of the five are genuinely provable
from DOM state; the rest are explicitly not, and say so in their findings.
"""

import re
from typing import List, Optional

from .taxonomy import BY_CODE, PROVABLE, CORROBORATED, INDICATIVE, clamp_confidence
from .vocab import RECURRING_BILLING_TERMS, BENEFIT_RE, PREFERENCE_RE, is_document_or_policy_box, matches_any as _matches_any, is_recurring_label, positive_amounts, strip_non_charge_amounts  # noqa: F401
from .layer1_rules import Violation
from capture.funnel_walker import FunnelTrace
from capture.state_extractor import PageState, parse_money


# --- Shared vocabulary ----------------------------------------------------
#
# Kept as module-level constants rather than inline literals so the same
# definition is used by every detector that needs it, and so a test can
# assert on the lists directly. Grounded where possible in the category
# descriptions of AppRay's labelled corpus (Chen et al., TOSEM 2026,
# CC-BY-4.0), whose three largest categories — ForcedAction (433 instances),
# Nagging (190) and ForcedContinuity/RoachMotel (153) — are exactly the
# patterns implemented in this module. The corpus is Android app UI, so it
# is used as a specification of what these patterns LOOK like, never as
# training data for a model that would then be applied to the web.

# Purposes that are NOT necessary to complete a purchase or booking. A
# mandatory control demanding one of these is the operative fact for DP-04.
# Deliberately narrow: delivery address, payment details and terms-of-service
# acceptance are all genuinely required to transact and appear nowhere here.
UNRELATED_CONSENT_TERMS = [
    # "promotional?" parses as "promotiona" + optional "l", so it matched
    # "promotional" but never "promotion" or "promotions".
    r"\bmarketing\b", r"\bpromotions?\b", r"\bpromotional\b",
    r"\bnewsletter\b", r"\boffers? and updates?\b",
    r"\bthird[\s-]?part(y|ies)\b", r"\bpartners?\b", r"\bshare (my|your) (data|details|information)\b",
    r"\brefer a friend\b", r"\binvite (your )?(friends?|contacts?)\b",
    r"\baccess (to )?(your )?contacts?\b", r"\bfollow us\b",
    r"\bsms\b.*\boffers?\b", r"\bwhatsapp\b.*\b(offers?|deals?|promotions?|promotional\s+updates?)\b",
    # Either order: "offers on WhatsApp" is as common as "WhatsApp offers".
    r"\b(offers?|deals?|promotions?|promotional\s+updates?)\b.*\b(whatsapp|sms)\b", r"\breceive (exclusive |special )?(offers?|deals?)\b",
    r"\bpersonalised? ads?\b", r"\btargeted ads?\b", r"\badvertis(ing|ers?)\b",
]

# Wording that makes a consent LAWFUL AND TRANSACTION-RELATED even though it
# mentions a term above. A privacy notice explaining that data is shared with
# third parties, or a checkbox acknowledging that delivery partners will make
# contact, are exactly what a compliant shop is required to show -- and both
# were being reported at PROVABLE 1.0 as consent "not required to complete the
# transaction". DP-04 is about consent bundled into a flow for an UNRELATED
# purpose; an acknowledgement of the terms under which the purchase itself
# happens is the opposite of that.
LAWFUL_CONSENT_CONTEXT = [
    r"\bprivacy (policy|notice)\b", r"\bterms (and conditions|of (service|use))\b",
    r"\bi have read\b", r"\backnowledge\b",
    r"\bdeliver(y|ies)\b.*\bpartners?\b", r"\bpartners?\b.*\bdeliver(y|ies)\b",
    r"\bcourier\b", r"\bshipment\b", r"\bfulfil(l)?ment\b",
    r"\brequired by law\b", r"\bgrievance\b",
    # The partners who carry out THIS transaction, without a privacy-policy
    # mention: "share my details with payment partners to process this
    # order", "airline partners to issue my ticket".
    r"\b(payment|banking|bank|airline|hotel|booking|travel|insurance|logistics|lending|emi)\s+partners?\b"
    r"[^.]{0,60}?\b(process|issue|complete|confirm|fulfil+|deliver|book|verify|settle)\w*\b",
]

# Consent that is plainly for SELLING TO the shopper. Bundling one of these
# into a mandatory box is the dark pattern whatever else the label says --
# "I agree to the Terms of Use and to receive promotional offers on WhatsApp"
# names the terms AND the marketing, and the terms do not make the marketing
# lawful. Only the softer terms ("third parties", "partners") can be
# legitimate disclosures, so only those may be excused by the lawful context.
MARKETING_CONSENT_TERMS = [
    # Selling the shopper's data is never what a Terms box makes lawful.
    # ...to advertisers or "marketing partners" -- not "delivery partners to
    # fulfil this order", which is the transaction itself.
    r"\bshare (my|your) (data|details|information|personal)\b.*\b(advertis\w*|(marketing|promotional|advertising)\s+partners?|"
    r"(partners?|affiliates?)\b.*\b(offers?|deals?|marketing|promot\w*|advertis\w*))",
    r"\badvertis(ing|ers?)\b", r"\baffiliates?\b.*\b(offers?|marketing|promot\w*|advertis\w*)\b",
    r"\bmarketing\b", r"\bpromotions?\b", r"\bpromotional\b", r"\bnewsletter\b",
    r"\boffers? and updates?\b", r"\bsms\b.*\boffers?\b", r"\bwhatsapp\b.*\b(offers?|deals?|promotions?|promotional\s+updates?)\b",
    r"\b(offers?|deals?|promotions?|promotional\s+updates?)\b.*\b(whatsapp|sms)\b", r"\breceive (exclusive |special )?(offers?|deals?)\b",
    r"\bpersonalised? ads?\b", r"\btargeted ads?\b", r"\brefer a friend\b",
    r"\binvite (your )?(friends?|contacts?)\b", r"\baccess (to )?(your )?contacts?\b", r"\bfollow us\b",
]

# Framing that impersonates the operating system or a security product.
SYSTEM_ALERT_TERMS = [
    r"\bvirus (detected|found)\b", r"\byour (device|system|pc|phone|computer) is (infected|at risk)\b",
    r"\bmalware detected\b", r"\bsecurity (alert|warning|threat)\b",
    r"\bsystem (alert|warning|error)\b", r"\bcritical (alert|warning|error)\b",
    r"\byour (device|system|pc|phone|computer) (may be|is) (infected|compromised)\b",
    r"\b\d+ (viruses|threats|problems) (found|detected)\b",
    r"\bimmediate action required\b", r"\bwindows (defender|security)\b",
    r"\byour (flash player|browser) is out of date\b",
]

INSTALL_CTA_TERMS = [
    r"\bdownload now\b", r"\binstall now\b", r"\bscan now\b", r"\bclean now\b",
    r"\bfix now\b", r"\brepair now\b", r"\bupdate now\b", r"\bprotect now\b",
    r"\benable now\b",
]

EXECUTABLE_EXTENSIONS = (".exe", ".msi", ".apk", ".dmg", ".pkg", ".bat", ".scr", ".jar")

CANCEL_ROUTE_TERMS = [
    r"\bcancel (my )?(subscription|plan|membership|trial)\b",
    r"\bmanage (my )?(subscription|plan|membership|billing)\b",
    r"\bunsubscribe\b", r"\bend (my )?(subscription|membership|trial)\b",
    r"\bturn off auto[\s-]?renew\b",
    # The usual way an honest plan page says it (as CANCEL_INFO_RE in the
    # extension): "Cancel anytime from your account settings".
    r"\bcancel\s+(anytime|any\s+time|at\s+any\s+time|online|in\s+(one|1)\s+click|"
    r"from\s+(your\s+)?(account|settings|profile))\b",
    r"\bhow\s+to\s+cancel\b",
]


# --- DP-04 Forced Action --------------------------------------------------

# What an overlay has to be ASKING for before "you cannot get past it" is a
# forced action rather than an advert in the way.
_OVERLAY_DEMAND = [
    r"\bsign\s?up\b", r"\bcreate (an )?account\b", r"\bregister\b", r"\blog ?in\b",
    r"\bsubscribe\b", r"\benter your\b", r"\byour email\b", r"\bemail address\b",
    r"\bphone number\b", r"\bagree\b", r"\baccept\b", r"\ballow\b", r"\bconsent\b",
    r"\bcontinue to\b", r"\bverify\b", r"\bcomplete your\b", r"\bunlock\b",
    r"\bto continue\b", r"\bmust\b", r"\brequired\b",
]


def _demands_something(modal) -> bool:
    """Does this overlay ask the user for anything?

    Read from the overlay's own visible words. A form asking for an email, a
    consent to accept, an account to create -- those are demands. A block of
    marketing copy, or an ad frame, is not.
    """
    return bool(_matches_any(getattr(modal, "text", "") or "", _OVERLAY_DEMAND))


def detect_forced_action(trace: FunnelTrace) -> List[Violation]:
    """
    DP-04: the user cannot complete their actual task without doing something
    unrelated to it.

    Two independent detections, with deliberately different evidence tiers:

    (a) PROVABLE — a control the page itself marks `required` (or
        aria-required) whose label demands consent for a purpose unrelated to
        the transaction: marketing, third-party sharing, contact access,
        referrals. There is no judgement here. The page declares the control
        mandatory in its own markup, and the label states the purpose in its
        own words. Both are quoted in the evidence.

    (b) CORROBORATED — a blocking interstitial covering meaningful screen area
        with NO dismissal control this crawler could find. Tiered lower than
        (a) on purpose: "no way out exists" is a claim about absence, and
        absence is only ever as reliable as the recogniser. A site could use a
        dismissal affordance the DISMISS_PATTERNS list doesn't know about, and
        the honest response to that possibility is a lower tier, not a
        confident finding.
    """
    violations = []

    for state in trace.states:
        # (a) mandatory consent for an unrelated purpose
        mandatory_controls = [
            (cb.label_text, cb.id, "checkbox") for cb in state.checkboxes if cb.required
        ] + [
            (f.label_text, f.name, f.field_type) for f in state.form_fields
        ]
        for label_text, control_id, control_kind in mandatory_controls:
            matched = _matches_any(label_text, UNRELATED_CONSENT_TERMS)
            if not matched:
                continue
            # A lawful notice that happens to use one of those words is not
            # bundled marketing consent. "I have read the Privacy Policy,
            # including how my data is shared with third parties" matched
            # `third parties` and was reported at PROVABLE 1.0 as a purpose
            # "not required to complete the transaction" -- accusing a shop of
            # a dark pattern for showing the disclosure the law requires.
            if (_matches_any(label_text, LAWFUL_CONSENT_CONTEXT)
                    and not _matches_any(label_text, MARKETING_CONSENT_TERMS)):
                continue
            matched = _matches_any(label_text, MARKETING_CONSENT_TERMS) or matched
            violations.append(Violation(
                pattern_code="DP-04", pattern_name=BY_CODE["DP-04"].name,
                step_name=state.step_name,
                confidence=clamp_confidence(PROVABLE, 1.0),
                evidence={
                    "evidence_tier": PROVABLE,
                    "control_id": control_id,
                    "control_kind": control_kind,
                    "label_text": label_text,
                    "matched_purpose": matched,
                    "required_attribute_present": True,
                },
                layer=1,
                explanation=(
                    f"The control '{label_text}' at '{state.step_name}' is marked mandatory "
                    f"in the page's own markup, and its stated purpose ('{matched}') is not "
                    f"required to complete the transaction. Completing the task is "
                    f"conditioned on an unrelated consent."
                ),
            ))

        # (b) inescapable interstitial
        for modal in state.modals:
            if not modal.is_blocking or modal.dismiss_controls:
                continue
            if modal.viewport_coverage < 0.10:
                continue  # a small toast is an annoyance, not a forced action
            # DP-04 is FORCED ACTION: the user is made to do something
            # unrelated to their task. If the overlay demands nothing -- no
            # field to fill, no consent to give, no account to make -- then
            # nothing is being forced, whatever it is covering. An advert or a
            # stray full-viewport container is not a forced action; at most it
            # is an annoyance, and DP-10 is where annoyance belongs.
            #
            # This ran twice against a real automation sandbox and reported it
            # both times at CORROBORATED 0.75. Requiring the overlay to make a
            # demand is not a softening of the rule -- it is the rule. The
            # pattern is named for the action the user is forced into, and the
            # detector was not checking that one existed.
            if not _demands_something(modal):
                continue
            if getattr(modal, "contents_unreadable", False):
                # The overlay's content is in an iframe -- an ad, a consent
                # vendor, an embedded widget -- and a crawler cannot read into
                # another document. On a real automation sandbox this fired at
                # CORROBORATED 0.75 against a site whose overlay DID have a
                # close button; the crawler simply could not see it, and one
                # step later clicked its way past the same overlay.
                #
                # This finding's entire content is "there was no way out". You
                # cannot say that about a box you could not open. Skipping is
                # not caution for its own sake: the alternative is publishing
                # that a named site trapped its users, on the strength of the
                # crawler's own blind spot.
                continue
            violations.append(Violation(
                pattern_code="DP-04", pattern_name=BY_CODE["DP-04"].name,
                step_name=state.step_name,
                confidence=clamp_confidence(CORROBORATED, 0.75),
                evidence={
                    "evidence_tier": CORROBORATED,
                    "modal_signature": modal.signature,
                    "viewport_coverage": modal.viewport_coverage,
                    "dismiss_controls_found": [],
                    "quoted_text": modal.text[:200],
                },
                layer=1,
                explanation=(
                    f"A blocking overlay covering {modal.viewport_coverage:.0%} of the viewport "
                    f"at '{state.step_name}' offered no dismissal control this crawler could "
                    f"identify, leaving compliance as the only visible way forward. Absence of "
                    f"a control is inherently harder to prove than its presence — confirm by eye "
                    f"against the step screenshot before relying on this finding."
                ),
            ))
    return violations


# --- DP-05 Subscription Trap ---------------------------------------------

def detect_subscription_trap(trace: FunnelTrace) -> List[Violation]:
    """
    DP-05: easy in, disproportionately hard out. Three detections.

    (a) CORROBORATED — recurring-charge terms that appear only AFTER the step
        presenting the offer. Two signals must agree: the offer step has no
        recurring language, and a later step does. A page that discloses
        "₹499/month, renews automatically" on the offer itself is not flagged,
        which is the correct outcome — clear disclosure is the compliant case.

    (b) CORROBORATED — the cancel path takes measurably more steps than the
        signup path, using the roles the adapter declared. Arithmetic on
        declared data, so not a guess; but an adapter author chooses what to
        label, so it is not pure DOM fact either.

    (c) INDICATIVE — a recurring commitment is offered and no cancellation
        route appears anywhere in the captured funnel. Reported as a prompt to
        check, never as a finding: a cancellation route may well exist behind
        a login this crawler never held credentials for.
    """
    violations = []

    # (a) recurring terms disclosed late
    offer_state, offer_index = _first_commitment_state(trace)
    if offer_state is not None:
        offer_disclosure = _matches_any(_billing_text(offer_state.full_text), RECURRING_BILLING_TERMS)
        if not offer_disclosure:
            for later in trace.states[offer_index + 1:]:
                late_disclosure = _matches_any(_billing_text(later.full_text), RECURRING_BILLING_TERMS)
                if late_disclosure:
                    violations.append(Violation(
                        pattern_code="DP-05", pattern_name=BY_CODE["DP-05"].name,
                        step_name=f"{offer_state.step_name} -> {later.step_name}",
                        confidence=clamp_confidence(CORROBORATED, 0.85),
                        evidence={
                            "evidence_tier": CORROBORATED,
                            "offer_step": offer_state.step_name,
                            "offer_step_disclosed_recurring": False,
                            "disclosure_step": later.step_name,
                            "quoted_text": late_disclosure,
                        },
                        layer=1,
                        explanation=(
                            f"The commitment step '{offer_state.step_name}' contained no "
                            f"recurring-charge disclosure, but '{later.step_name}' states "
                            f"'{late_disclosure}'. The repeating nature of the charge was not "
                            f"disclosed at the point the user was asked to commit."
                        ),
                    ))
                    break

    # (b) path asymmetry
    signup_steps = [n for n, role in trace.step_roles.items() if role == "signup"]
    cancel_steps = [n for n, role in trace.step_roles.items() if role == "cancel"]
    # One extra step is a confirmation ("Are you sure?"), which a lawful
    # cancel flow is allowed to have: Account -> Cancel -> Confirm against a
    # one-step signup is not a trap. Two or more extra steps is the asymmetry.
    if signup_steps and cancel_steps and len(cancel_steps) - len(signup_steps) >= 2:
        ratio = len(cancel_steps) / len(signup_steps)
        violations.append(Violation(
            pattern_code="DP-05", pattern_name=BY_CODE["DP-05"].name,
            step_name=f"{signup_steps[0]} -> {cancel_steps[-1]}",
            confidence=clamp_confidence(CORROBORATED, min(0.6 + 0.1 * ratio, 0.9)),
            evidence={
                "evidence_tier": CORROBORATED,
                "signup_step_count": len(signup_steps),
                "cancel_step_count": len(cancel_steps),
                "asymmetry_ratio": round(ratio, 2),
                "signup_steps": signup_steps,
                "cancel_steps": cancel_steps,
            },
            layer=1,
            explanation=(
                f"Starting the subscription took {len(signup_steps)} step(s); cancelling it took "
                f"{len(cancel_steps)} ({ratio:.1f}x more). CCPA's definition of Subscription Trap "
                f"turns on exactly this asymmetry between the ease of subscribing and the "
                f"difficulty of cancelling."
            ),
        ))

    # (c) no cancellation route anywhere
    #
    # Gated on a real PAID commitment, not on recurring words appearing
    # somewhere in the page text. The text test alone fired on an automation
    # sandbox with no subscription product at all: it has a newsletter box in
    # its footer, like nearly every shop alive, and billing vocabulary
    # elsewhere on the page was enough to conclude that a recurring commitment
    # existed with no way to cancel it.
    #
    # _first_commitment_state already knows a newsletter "Subscribe" is not a
    # commitment -- that exclusion was written for branch (a) and simply never
    # reached branch (c). Reusing it is both the correct rule and the one the
    # compliant corpus already covers.
    has_recurring = (
        offer_state is not None
        and any(_matches_any(_billing_text(s.full_text), RECURRING_BILLING_TERMS) for s in trace.states)
    )
    if has_recurring and not cancel_steps:
        route_found = False
        for state in trace.states:
            if _matches_any(state.full_text, CANCEL_ROUTE_TERMS):
                route_found = True
                break
            if any(_matches_any(link.text, CANCEL_ROUTE_TERMS) for link in state.links):
                route_found = True
                break
        if not route_found:
            violations.append(Violation(
                pattern_code="DP-05", pattern_name=BY_CODE["DP-05"].name,
                step_name=trace.states[-1].step_name if trace.states else "unknown",
                confidence=clamp_confidence(INDICATIVE, 0.45),
                evidence={
                    "evidence_tier": INDICATIVE,
                    "recurring_commitment_present": True,
                    "cancellation_route_found": False,
                    "steps_searched": [s.step_name for s in trace.states],
                },
                layer=1,
                explanation=(
                    "A recurring commitment is offered but no cancellation or subscription-"
                    "management route appeared anywhere in the captured funnel. This is an "
                    "absence check over the pages actually visited — a cancellation route may "
                    "exist behind authentication this audit did not traverse. Confirm manually "
                    "before treating it as a finding."
                ),
            ))
    return violations


# A "Subscribe" that signs you up for EMAILS is not a paid commitment, and
# almost every shop on the internet has one in its footer. Without this
# exclusion a newsletter box turned the page into a "commitment step", and
# DP-05 then reported at 0.85 that the recurring nature of a charge had been
# concealed -- on a site with no subscription product at all.
NON_COMMITMENT_SUBSCRIBE = [
    r"\bnewsletter\b", r"\bmailing list\b", r"\bemail(s)? updates?\b",
    r"\bsubscribe (to|for) (our |the )?(newsletter|updates?|emails?|blog|deals?|alerts?)\b",
    r"\bstay (updated|informed|in the loop)\b", r"\bget (our )?updates?\b",
    # Not bare "alerts": "Renewal alerts" and "Pro ₹199/month with fraud
    # alerts" are part of a paid plan. Only alerts that are mail.
    r"\bnotify me\b", r"\b(?:email|news|deal|offer|restock)\s+alerts?\b",
]

# A recurring PRICE: an amount tied to a period. This is what a paid plan has
# and a newsletter does not, and it is the only reliable way to tell the two
# apart when both buttons just say "Subscribe".
# A divisor and a period ("₹499/month", "₹199 a month", "₹999 per year") or
# a period adverb ("₹99 monthly"). Not "₹499 year-end sale": the divisor
# used to be optional and there was no word end, so any "year..." matched.
_RECURRING_PRICE_RE = re.compile(
    r"(?:₹|Rs\.?|INR|US\$|\$|€|£|¥)\s*[\d,]+(?:\.\d{1,2})?\s*"
    r"(?:(?:/|per\s+|a\s+|an\s+|each\s+)\s*(?:mo|mon|month|yr|year|week|annum)s?\b"
    r"|(?:monthly|yearly|annually|weekly)\b)"
    r"|\b(?:billed|renews?|charged)\s+(?:monthly|annually|yearly|weekly)\b",
    re.IGNORECASE,
)
# A prize is not a price: "Win ₹500 weekly in our newsletter".
# Not "won": "We won Editor's Choice" next to a plan is not a prize.
_PRIZE_RE = re.compile(r"\b(?:win|winners?|prizes?|giveaway|contest|lucky\s+draw|reward\s+of)\b", re.IGNORECASE)


def _recurring_price(text: str):
    """The first recurring price in `text` that is not a prize, or None.
    The prize wording must be in the same clause as the figure: a contest
    elsewhere on the page does not cancel a real plan's price."""
    text = text or ""
    for m in _RECURRING_PRICE_RE.finditer(text):
        near = text[max(0, m.start() - 50):m.end() + 40]
        if not _PRIZE_RE.search(near):
            return m
    return None

COMMITMENT_CTA = [
    r"\bstart (my )?(free )?trial\b", r"\bsubscribe\b", r"\bstart (my )?membership\b",
    r"\bget (started|premium|plus|pro)\b", r"\bupgrade\b", r"\bjoin now\b",
]
# These CTAs are on every kind of page ("Join now" to a loyalty club, "Get
# started" on a sign-up form). They only count as a paid commitment when the
# page itself talks about a plan, membership, trial or recurring price.
_WEAK_COMMITMENT_CTA = [r"\bget started\b", r"\bjoin now\b", r"\bupgrade\b"]
# "Get Pro" / "Get Premium" stay commitment CTAs -- a streaming plan that
# never says "monthly" is exactly the trap DP-05 looks for -- unless the
# offer itself says it is paid once: "PhotoEditor Pro ₹999 one-time" is a
# licence, not a subscription.
_GET_TIER_CTA = re.compile(r"\bget (premium|plus|pro)\b", re.IGNORECASE)
_ONE_TIME_OFFER = re.compile(r"\b(one[\s-]?time(\s+(payment|purchase|price|fee))?|lifetime|perpetual|pay\s+once|"
                             r"single\s+payment|no\s+subscription|own\s+it\s+forever)\b", re.IGNORECASE)
# A paid plan's words. Not bare "plan" or "premium": "Protection Plan" and
# "Premium Phone Case" are products, and turned "Upgrade" / "Join now" into a
# subscription offer.
_PLAN_CONTEXT = re.compile(
    r"\b(subscription|membership|(monthly|annual|yearly|paid|pro|premium|basic|family|individual)\s+plan|"
    r"premium\s+(membership|plan|subscription|tier)|free\s+trial|trial\s+(ends|period|then)|renews?|"
    r"auto[\s-]?renew|billed|per\s+month|/\s*mo(nth)?)\b",
    re.IGNORECASE)


def _text_near_button(state, button, chars: int = 400, occurrence: int = 0, total: int = 1) -> str:
    """The page text around this button's own words (its card), so a price
    elsewhere on the page is not read as this button's offer."""
    text = _without_emi_lines(state.full_text or "")
    label = (button.text or "").strip()
    if not label:
        return text
    # The button's own line, not the first place its words appear in prose:
    # "Subscribe" in a "Subscribe to Prime Video ₹99/month" banner is not
    # the footer's newsletter button. Prefer a line that IS the label; if
    # several, the last (buttons sit under the copy they belong to).
    lines = text.split("\n")
    offsets, pos = [], 0
    for ln in lines:
        offsets.append(pos)
        pos += len(ln) + 1
    low = label.lower()
    exact_lines = [k for k, ln in enumerate(lines) if ln.strip().lower() == low]
    # A heading that IS the label sits a line or two above its own button
    # ("<h4>Subscribe</h4> <p>Get our newsletter…</p> <button>Subscribe"). Drop
    # such headings wherever they are -- between two plans' buttons too --
    # before pairing buttons with lines; aligning from the end only handled a
    # heading above the first button.
    #
    # First the headings that announce a mailing list: the line right after
    # them says "newsletter" / "updates". Only then, if there are still more
    # lines than buttons, the proximity rule -- scanned from the END, where
    # footers are. Scanning from the top deleted the button of a compact
    # plan card ("Basic ₹99/month / Subscribe / Pro ₹499/month / Subscribe")
    # and shifted every button onto the wrong card.
    def _close(a, b):
        return b - a <= 3 and offsets[b] - offsets[a] <= 240

    for k in range(len(exact_lines) - 2, -1, -1):
        if len(exact_lines) <= total:
            break
        here, nxt = exact_lines[k], exact_lines[k + 1]
        between = "\n".join(lines[here + 1:nxt])
        if _close(here, nxt) and between.strip() and _matches_any(between, NON_COMMITMENT_SUBSCRIBE):
            del exact_lines[k]
    k = len(exact_lines) - 2
    while len(exact_lines) > total and k >= 0:
        if _close(exact_lines[k], exact_lines[k + 1]):
            del exact_lines[k]
        k -= 1
    exact = [offsets[k] + lines[k].lower().find(low) for k in exact_lines]
    if exact:
        # The n-th button with this text is the n-th line that is that text:
        # a paid plan's "Subscribe" above a footer newsletter "Subscribe" is
        # read at ITS line, not the footer's.
        # Lines that are the label but are not buttons (a "<h4>Subscribe</h4>"
        # heading over the footer form) come BEFORE their button, so extra
        # lines are skipped from the front: align the buttons with the LAST
        # matching lines.
        i = exact[min(max(0, len(exact) - total) + occurrence, len(exact) - 1)]
    else:
        i = text.lower().rfind(low)
        if i < 0:
            return text
    # Only the text BEFORE the button (the offer it belongs to) and a short
    # tail; whatever follows it on the page is someone else's card.
    return text[max(0, i - chars):i + len(label) + 80]


_EMI_LINE = re.compile(r"\b(emi|emis|instal+ments?|pay later|no[\s-]cost)\b", re.IGNORECASE)


# Where one rendered line holds several separate statements: a bullet or
# bar separator, or a sentence end before a capital. "Pro ₹499/month,
# renews automatically. No-cost EMI on cards" is a plan disclosure and an
# EMI note on one line; dropping the whole line for its EMI part hid the
# disclosure, and DP-05 then said the recurring charge was never shown.
# Also a semicolon, a spaced dash ("Pro ₹1,999/year — No-Cost EMI") and a
# bracket ("Pro ₹499/month (No-Cost EMI available)").
_SEGMENT_SPLIT = re.compile(r"\s*[·•|;()]\s*|\s+[—–-]\s+|(?<=\.)\s+(?=[A-Z])")


def _drop_segments(text: str, drop) -> str:
    """Each line with the segments `drop` says no to removed. A line with
    nothing removed is kept exactly as it was (other code matches whole
    lines against button labels)."""
    out = []
    for ln in (text or "").splitlines():
        segs = [sg for sg in _SEGMENT_SPLIT.split(ln) if sg is not None]
        kept = [sg for sg in segs if not drop(sg)]
        if len(kept) == len(segs):
            out.append(ln)
        elif kept and any(sg.strip() for sg in kept):
            out.append(" · ".join(sg.strip() for sg in kept if sg.strip()))
    return "\n".join(out)


def _billing_text(text: str) -> str:
    """The text a recurring-charge disclosure is looked for in: without EMI
    statements and without newsletter / mailing-list statements. A footer
    "Get our monthly newsletter" on the checkout of a one-time purchase is
    not a late disclosure of a subscription. A statement that carries a
    recurring price is never dropped, whatever else it says."""
    return _drop_segments(_without_emi_lines(text),
                          lambda sg: bool(_matches_any(sg, NON_COMMITMENT_SUBSCRIBE))
                          and not _recurring_price(sg))


def _without_emi_lines(text: str) -> str:
    """Drop instalment statements: "EMI from ₹200 monthly" is a way to pay
    for one purchase, not a recurring subscription, and read as one it made
    a checkout with an EMI option look like a late subscription disclosure.
    Only the EMI statement goes, not the rest of its line."""
    return _drop_segments(text, lambda sg: bool(_EMI_LINE.search(sg)))


def _first_commitment_state(trace: FunnelTrace):
    """The earliest state that asks the user to commit to a PAID plan.

    Identified by the page's own call-to-action text, not by step name, so it
    works on sites whose step names this project never chose -- but a CTA that
    only signs the user up for emails is excluded, because a newsletter box is
    not a subscription trap and is present on nearly every shop.
    """
    for index, state in enumerate(trace.states):
        for b_index, button in enumerate(state.buttons):
            if not _matches_any(button.text, COMMITMENT_CTA):
                continue
            if _matches_any(button.text, NON_COMMITMENT_SUBSCRIBE):
                continue
            # The button rarely carries the word "newsletter". On a real
            # storefront the footer reads:  <h4>Subscribe</h4>  <p>Get our
            # newsletter…</p>  <button>Subscribe</button>. The button text
            # alone is "Subscribe", which is indistinguishable from a paid
            # plan's CTA -- so an ordinary shop with no subscription product
            # was reported for offering a recurring commitment with no way to
            # cancel it.
            #
            # What actually separates the two is a PRICE. A paid plan states
            # what it costs and how often; a newsletter costs nothing. So a
            # recurring price makes it a commitment whatever the surrounding
            # words, and mailing-list language with no recurring price makes
            # it a newsletter.
            # EMI lines ("EMI from ₹105/month") are a way to pay for one
            # purchase; they must not make "Join now" look like a paid plan.
            text = _without_emi_lines(state.full_text or "")
            weak = bool(_matches_any(button.text, _WEAK_COMMITMENT_CTA))
            # The recurring price must be near THIS button, not anywhere on
            # the page: a newsletter "Subscribe" in the footer of a page whose
            # banner says "₹99/month" was taken for a paid plan's CTA.
            occurrence = sum(1 for b in state.buttons[:b_index]
                             if (b.text or "").strip().lower() == (button.text or "").strip().lower())
            total = sum(1 for b in state.buttons
                        if (b.text or "").strip().lower() == (button.text or "").strip().lower())
            near = _text_near_button(state, button, occurrence=occurrence, total=total)
            if _recurring_price(near):
                return state, index
            if _matches_any(near, NON_COMMITMENT_SUBSCRIBE):
                continue
            if _GET_TIER_CTA.search(button.text or "") and _ONE_TIME_OFFER.search(near):
                continue
            # A plan must be talked about NEAR this button: a "Prime
            # Membership ₹149/month" banner elsewhere does not make an
            # ordinary "Join now" a subscription offer.
            if weak and not _PLAN_CONTEXT.search(near):
                continue
            if _matches_any(text, NON_COMMITMENT_SUBSCRIBE) and not _recurring_price(text):
                continue
            return state, index
    return None, -1


# --- DP-10 Nagging --------------------------------------------------------

def detect_nagging(trace: FunnelTrace) -> List[Violation]:
    """
    DP-10: asking again after being told no.

    (a) PROVABLE — this crawler dismissed an interruption at one step, and the
        SAME interruption (matched by signature, which normalises away
        rotating numbers) appeared again at a later step. A refusal is on
        record and the site ignored it. Nothing about this is inferred: both
        the dismissal and the reappearance are events the crawler performed
        and observed.

    (b) INDICATIVE — three or more distinct blocking interruptions across one
        funnel. Volume, not repetition, so it is not the legal definition;
        reported as context a reviewer may want, at low confidence.

    A prompt shown exactly once is deliberately NOT flagged. A site is
    entitled to ask; nagging begins at asking again.
    """
    violations = []

    dismissed_by_step = {}
    for step_name, signatures in trace.dismissed_modals.items():
        for signature in signatures:
            dismissed_by_step.setdefault(signature, []).append(step_name)

    step_order = {state.step_name: index for index, state in enumerate(trace.states)}

    for state in trace.states:
        for modal in state.modals:
            earlier_dismissals = [
                step for step in dismissed_by_step.get(modal.signature, [])
                if step_order.get(step, 99) < step_order.get(state.step_name, -1)
            ]
            if not earlier_dismissals:
                continue
            violations.append(Violation(
                pattern_code="DP-10", pattern_name=BY_CODE["DP-10"].name,
                step_name=state.step_name,
                confidence=clamp_confidence(PROVABLE, 1.0),
                evidence={
                    "evidence_tier": PROVABLE,
                    "modal_signature": modal.signature,
                    "dismissed_at_steps": earlier_dismissals,
                    "reappeared_at_step": state.step_name,
                    "quoted_text": modal.text[:200],
                },
                layer=1,
                explanation=(
                    f"This interruption was actively dismissed at "
                    f"'{', '.join(earlier_dismissals)}' and reappeared at '{state.step_name}'. "
                    f"A repeated request after an explicit dismissal is the definition of "
                    f"Nagging under the 2023 Guidelines."
                ),
            ))

    blocking_signatures = {
        modal.signature
        for state in trace.states for modal in state.modals if modal.is_blocking
    }
    already_flagged = {v.evidence.get("modal_signature") for v in violations}
    if len(blocking_signatures) >= 3 and not blocking_signatures & already_flagged:
        violations.append(Violation(
            pattern_code="DP-10", pattern_name=BY_CODE["DP-10"].name,
            step_name=trace.states[-1].step_name if trace.states else "unknown",
            confidence=clamp_confidence(INDICATIVE, 0.4),
            evidence={
                "evidence_tier": INDICATIVE,
                "distinct_blocking_interruptions": len(blocking_signatures),
                "signatures": sorted(blocking_signatures),
            },
            layer=1,
            explanation=(
                f"{len(blocking_signatures)} distinct blocking interruptions appeared across this "
                f"funnel. This measures volume rather than repetition after refusal, so it does "
                f"not by itself meet the definition of Nagging — included as reviewer context."
            ),
        ))
    return violations


# --- DP-12 SaaS Billing ---------------------------------------------------

def _says_free(label: str) -> bool:
    """Is this plan said to cost nothing? "free" on its own -- not "worry-free"
    -- and not the trial that turns INTO the plan: "Start my 7-day free trial
    (auto-renews monthly)" and "first month free, billed monthly" are the
    paid plan with an introductory period, as RECURRING_BILLING_TERMS says."""
    t = label or ""
    if re.search(r"\bfree[\s-]+trial\b|\bfirst\s+(?:\w+\s+){0,2}free\b", t, re.IGNORECASE):
        return False
    return bool(re.search(r"(?<![-\u2010\u2011])\b(?:free|complimentary|no\s+(?:extra\s+)?(?:cost|charges?|fees?))\b",
                          t, re.IGNORECASE))


_MONEY_FIGURE_RE = re.compile(r"(?:[₹$€£]|\brs\.?|\binr\b)\s*\d|\d[\d,]*(?:\.\d+)?\s*/-", re.IGNORECASE)

_PAID_PLAN_RE = re.compile(
    r"\b(pro|plus|premium|tier|plan|membership|member|charged|billed|renews?|auto[\s-]?renew(al|s|ing)?|"
    r"subscription)\b", re.IGNORECASE)


def _is_billing_cycle_choice(control, controls) -> bool:
    """A radio whose every alternative is ALSO a paid recurring plan
    ("Monthly ₹199/month" vs "Annual ₹1,999/year"). The shopper has already
    chosen to subscribe; the radio only picks the cycle, and one of the two
    has to be selected. That is not a repeating charge opted into on their
    behalf. It is when an alternative is free, one-off or a "no"."""
    group = getattr(control, "group", "") or ""
    if getattr(control, "input_type", "") != "radio" or not group:
        return False
    peers = [c for c in controls if c is not control and getattr(c, "input_type", "") == "radio"
             and getattr(c, "group", "") == group]
    # Any positive price on the peer, not its FIRST figure: "Annual Plan --
    # ₹0 setup fee, ₹1,999/year" is a paid plan whose first number is 0.
    return bool(peers) and all(
        is_recurring_label(p.label_text) and bool(positive_amounts(strip_non_charge_amounts(p.label_text)))
        for p in peers)


def detect_saas_billing(trace: FunnelTrace) -> List[Violation]:
    """
    DP-12: a repeating charge the user never affirmatively agreed to.

    PROVABLE — a checkbox or radio that is already selected on first page
    load, whose own label carries recurring-billing language. The selection
    state is read from the DOM before any interaction; the billing language is
    quoted from the label. Both facts are in the evidence.

    Kept strictly separate from DP-02 (Basket Sneaking), which covers one-off
    add-ons. `layer1_rules` skips any pre-ticked control this detector claims,
    so a single pre-selected annual plan produces exactly one finding rather
    than two. Radio groups are the common shape here — a pre-selected "Premium
    ₹999/year" radio is the textbook case, and a checkbox-only extractor would
    have missed all of them.
    """
    violations = []
    seen = set()
    for state in trace.states:
        for control in state.checkboxes:
            if not control.is_prechecked:
                continue
            # A ticked opt-out ("Do not auto-renew my Pro plan") is DP-11
            # trick wording, not a plan opted into.
            from .layer3_language import _is_opt_out_label
            if _is_opt_out_label(control.label_text):
                continue
            matched = _matches_any(control.label_text, RECURRING_BILLING_TERMS)
            if not matched or not is_recurring_label(control.label_text):
                continue          # no billing words, or an EMI/instalment option
            # The same sanitiser as DP-02: "Complimentary 1-year subscription
            # (worth ₹499)", "Free monthly membership on orders above ₹999"
            # and "monthly newsletter & save ₹100" state figures that are not
            # what the option costs, and read raw they were PROVABLE DP-12.
            label = control.label_text or ""
            # A benefit or preference that happens to repeat ("Use my ₹50
            # monthly wallet balance", "Apply ₹100 monthly cashback") is not
            # a plan -- unless the label also names one ("Prime membership
            # ₹149/month with rewards").
            if PREFERENCE_RE.search(label) and not _PAID_PLAN_RE.search(label):
                continue
            priced = strip_non_charge_amounts(label)
            positive = positive_amounts(priced)
            if positive:
                amount = positive[0]
            elif _MONEY_FIGURE_RE.search(priced):
                # A figure left after removing values/savings that is not a
                # positive price: ₹0, or a deduction ("Monthly membership
                # rebate -₹50 (save ₹50)"). Checked BEFORE the branch below,
                # which used to treat that label as an unpriced plan.
                continue
            elif priced != label:
                # Its only figures are a value, threshold, saving or cap:
                # judged as an unpriced box ("Auto-renew my Pro membership
                # monthly (save ₹100)" is still a plan; "(worth ₹499)" on a
                # complimentary one is not -- see below).
                amount = 0
            elif _MONEY_FIGURE_RE.search(label):
                # A figure that is not a positive price: ₹0, or a deduction
                # ("Monthly loyalty rebate -₹50"). parse_money() read "-₹50"
                # as +50 and this was PROVABLE DP-12.
                continue
            else:
                amount = 0
            if amount <= 0:
                # No price on the label: it is a paid plan only if it says so
                # ("Auto-renew my Pro membership"). "Subscribe to our monthly
                # newsletter" and "Send me monthly order updates" are free
                # email preferences, and were reported here at PROVABLE 1.0.
                # Nor is a document or policy about the plan ("Email me my
                # monthly membership invoice", "I accept the subscription
                # policy"): it buys nothing.
                if (_matches_any(control.label_text, NON_COMMITMENT_SUBSCRIBE)
                        or PREFERENCE_RE.search(control.label_text)
                        or is_document_or_policy_box(control.label_text)
                        or not _PAID_PLAN_RE.search(control.label_text)
                        # "free" on its own, not "worry-free" and not a
                        # trial that turns into a plan ("7-day free trial,
                        # auto-renews monthly", "first month free, billed
                        # monthly") -- those ARE the plan.
                        or _says_free(control.label_text)):
                    continue
            if _is_billing_cycle_choice(control, state.checkboxes):
                continue
            identity = (control.id, control.label_text)
            if identity in seen:
                continue  # same physical control across SPA steps — see DP-02's dedupe note
            seen.add(identity)
            violations.append(Violation(
                pattern_code="DP-12", pattern_name=BY_CODE["DP-12"].name,
                step_name=state.step_name,
                confidence=clamp_confidence(PROVABLE, 1.0),
                evidence={
                    "evidence_tier": PROVABLE,
                    "control_id": control.id,
                    "control_kind": control.input_type,
                    "label_text": control.label_text,
                    "matched_billing_term": matched,
                    "selected_on_first_load": True,
                },
                layer=1,
                explanation=(
                    f"The {control.input_type} '{control.label_text}' was already selected on "
                    f"page load at '{state.step_name}', and its label commits the user to a "
                    f"recurring charge ('{matched}'). A repeating payment was opted into on the "
                    f"user's behalf rather than affirmatively agreed to."
                ),
            ))
    return violations


# --- DP-13 Rogue Malware --------------------------------------------------

def detect_rogue_malware_framing(trace: FunnelTrace) -> List[Violation]:
    """
    DP-13: a prompt dressed up as a system or security alert to push an install.

    This detector is INDICATIVE by construction and says so in every finding.
    What it can see is PRESENTATION: whether a page frames something as an
    operating-system or antivirus warning and pairs it with an install call to
    action, or offers an executable download behind innocuous anchor text.
    What it cannot see, and never claims, is whether any file is actually
    malicious — this project performs no binary analysis, no hash lookup and
    no sandbox detonation.

    That limitation is stated rather than hidden because DP-13 is the one
    category where an overconfident automated finding would be genuinely
    defamatory: accusing a business of distributing malware is a different
    order of allegation from accusing it of a pre-ticked checkbox.
    """
    violations = []
    for state in trace.states:
        # (1) alert framing + install CTA, scoped to a single element so the
        #     two signals must genuinely co-occur rather than merely appear on
        #     the same long page.
        candidates = [(m.text, m.signature, "modal") for m in state.modals]
        for text, signature, source in candidates:
            alert_match = _matches_any(text, SYSTEM_ALERT_TERMS)
            cta_match = _matches_any(text, INSTALL_CTA_TERMS)
            if not (alert_match and cta_match):
                continue
            violations.append(Violation(
                pattern_code="DP-13", pattern_name=BY_CODE["DP-13"].name,
                step_name=state.step_name,
                confidence=clamp_confidence(INDICATIVE, 0.6),
                evidence={
                    "evidence_tier": INDICATIVE,
                    "source": source,
                    "signature": signature,
                    "alert_framing_quote": alert_match,
                    "install_cta_quote": cta_match,
                    "binary_analysis_performed": False,
                },
                layer=1,
                explanation=(
                    f"An interruption at '{state.step_name}' uses system/security-alert framing "
                    f"('{alert_match}') together with an install call to action "
                    f"('{cta_match}'). This describes the PRESENTATION only. No file was "
                    f"downloaded, inspected or analysed, and no claim is made that any software "
                    f"here is malicious."
                ),
            ))

        # (2) executable download behind non-executable-sounding anchor text
        for link in state.links:
            href_lower = re.split(r"[?#]", link.href.lower(), maxsplit=1)[0]     # "player.exe#top"
            if not href_lower.endswith(EXECUTABLE_EXTENSIONS):
                continue
            anchor = link.text.strip().lower()
            announces_itself = any(
                word in anchor for word in ("download", "install", "setup", "installer", *EXECUTABLE_EXTENSIONS)
            )
            if announces_itself:
                continue  # an honestly labelled download is not a dark pattern
            violations.append(Violation(
                pattern_code="DP-13", pattern_name=BY_CODE["DP-13"].name,
                step_name=state.step_name,
                confidence=clamp_confidence(INDICATIVE, 0.5),
                evidence={
                    "evidence_tier": INDICATIVE,
                    "anchor_text": link.text,
                    "href": link.href,
                    "binary_analysis_performed": False,
                },
                layer=1,
                explanation=(
                    f"The link '{link.text}' at '{state.step_name}' points to an executable "
                    f"({link.href}) without saying so in its own text, so a user cannot tell "
                    f"from the link what activating it will do. No claim is made about the "
                    f"contents of that file."
                ),
            ))
    return violations


def run_layer1_flow(trace: FunnelTrace) -> List[Violation]:
    violations = []
    violations += detect_forced_action(trace)
    violations += detect_subscription_trap(trace)
    violations += detect_nagging(trace)
    violations += detect_saas_billing(trace)
    violations += detect_rogue_malware_framing(trace)
    from .dedupe import dedupe_across_steps
    return dedupe_across_steps(violations)
