"""
Shared detection vocabulary.

This module exists to solve one concrete problem: `layer1_rules` (DP-02
Basket Sneaking) and `layer1_flow` (DP-12 SaaS Billing) both need to know
whether a control's label commits the user to a REPEATING charge, because
whichever of them claims a given pre-ticked control, the other must not also
report it. If either module imported that knowledge from the other, the two
would import each other in a cycle. Putting the vocabulary in a leaf module
that neither depends on keeps one definition and no cycle.

Everything here is plain text matching with no state, so it is also the
cheapest part of the system to unit-test directly.
"""

import re
from typing import List, Optional

# Terms establishing that a charge repeats rather than happening once.
RECURRING_BILLING_TERMS = [
    r"\bauto[\s-]?renew(s|al|ing)?\b",
    r"\brecurring\b",
    r"\bsubscription\b",
    # Not bare "subscribe": "Subscribe to our newsletter" and "Subscribe for
    # priority shipping ₹49" are not repeating charges (the extension never
    # had it either).
    r"\bper\s+(month|year|week)\b",
    r"/\s*(mo|month|yr|year|week)\b",
    r"\bmonthly\b", r"\byearly\b", r"\bannually\b",
    r"\bbilled\s+(monthly|annually|yearly)\b",
    r"\bfree trial\b", r"\btrial (then|converts)\b",
    r"\bthen\s*[₹$]\s?[\d,]+",
]


def matches_any(text: str, patterns: List[str]) -> Optional[str]:
    """Return the first matched span, or None.

    Returning the SPAN rather than a boolean is deliberate: every finding this
    project emits must be able to quote the exact text that triggered it, and
    a bare True gives a report nothing to show. Curly quotes are normalised
    first — a real, measured source of missed matches against live retail copy
    (see state_extractor.py, where the same fix moved confirm-shaming
    detection from 52% to 92.9% on the Mathur et al. dataset).
    """
    if not text:
        return None
    normalised = text.replace("’", "'").replace("‘", "'")
    for pattern in patterns:
        match = re.search(pattern, normalised, re.IGNORECASE)
        if match:
            return match.group(0)
    return None


# Paying for ONE purchase in instalments is not a subscription. "No-cost EMI
# ₹1,083/month" matched "/month" and a pre-selected payment option was
# reported as a recurring SaaS charge at PROVABLE.
EMI_RE = re.compile(r"\b(emi|emis|instal+ments?|pay\s*later|no[\s-]cost)\b", re.IGNORECASE)

# Pre-ticked controls that GIVE the shopper something or record a preference,
# rather than adding a charge (kept in step with BENEFIT_RE in
# extension/src/core.js). "Use my ₹50 wallet balance" is pre-ticked to save
# the shopper money; reporting it as basket sneaking accused shops of the
# opposite of what they did.
BENEFIT_RE = re.compile(
    r"\b(wallet|balance|cash\s*back|coupon|discount|offer\s+applied|points|super\s*coins|credits?|"
    r"rewards?|save|savings|use\s+my|apply|terms|agree|remember\s+me|keep\s+me|signed\s+in|notify|"
    r"whats\s*app|updates|newsletter|gst\s+invoice|billing\s+address|same\s+as)\b"
    r"|वॉलेट|कैशबैक|कूपन|छूट|शर्तें|सहमत", re.IGNORECASE)

# The narrow part of BENEFIT_RE: things that are a benefit or a preference
# BY THEMSELVES. Not "agree", "terms", "apply" or "save", which also appear
# in "I agree to auto-renew my Pro membership" -- a paid plan.
PREFERENCE_RE = re.compile(
    r"\b(wallet|balance|cash\s*back|coupon|points|super\s*coins|credits?|rewards?|notify|updates|newsletter|"
    r"whats\s*app|remember\s+me|keep\s+me|signed\s+in|gst\s+invoice|billing\s+address|same\s+as)\b"
    r"|वॉलेट|कैशबैक|कूपन", re.IGNORECASE)

# Wording that names a paid extra (kept in step with PAID_ADDON_RE in core.js).
PAID_ADDON_RE = re.compile(
    r"\b(insur(e|ance)|protect(ion|ed)?|warranty|secure\s+(my|your)\s+(trip|order|booking)|"
    r"donat(e|ion)|contribut(e|ion)|charity|tip|round\s+up|priority|express|gift\s*wrap|membership|"
    r"cover(age)?|assurance|guarantee|extended|meal|add[\s-]?on|fast\s*forward|premium)\b"
    r"|बीमा|दान|सहयोग\s*राशि|सुरक्षा\s*कवच", re.IGNORECASE)

# A ROW in an order breakdown that is a paid extra rather than a second
# product. Narrower than PAID_ADDON_RE on purpose: "Premium Phone Case",
# "Silicone Back Cover", "Express Charger" and "Meal Kit" are products, and
# treating them as charges kept a two-product basket from being recognised as
# two products. Only words that name an add-on on a bill are here.
# Not bare "warranty" or "tip" either: "Philips LED Bulb 9W (2 Year
# Warranty)" and "Parker Fine Tip Pen" are products. A warranty or a tip is
# a charge when it is named as one ("Extended Warranty", "Delivery tip") or
# is the whole row ("Warranty", "Tip for your rider").
CHARGE_ADDON_ROW_RE = re.compile(
    r"\b((?:order|trip|travel|device|damage|screen|purchase|shipping|delivery|parcel)\s+protection|protection\s+plan|"
    r"(?:extended|extra|additional|damage|accidental|device|appliance)\s+warranty|"
    r"(?:delivery|rider|driver|partner|valet|staff)\s+tip|"
    r"insurance|gift\s*wrap(?:ping)?|donation|charity|round\s+up|add[\s-]?on|seat\s+selection)\b"
    r"|^\s*warranty(?:\s+(?:plan|pack|cover|fee|charge))?\s*$"
    r"|^\s*tips?(?:\s+(?:for|to|your)\b.*)?$"
    r"|बीमा|दान", re.IGNORECASE)

# A radio option that says "no" to the extra ("No insurance", "I'll skip").
# A radio group is a REQUIRED choice: one of shipping / payment / size has to
# be selected, so a default there is not basket sneaking. It only is when the
# group offers an explicit "no" and the shop selected the paid option instead.
DECLINE_CHOICE_RE = re.compile(
    # "no", but not the "No" of "No-Cost EMI" / "No extra charge": those are
    # payment options, not a refusal of the add-on.
    r"\b(no(?!\s*-?\s*(?:cost|extra|hidden|fee|charge|interest))|don'?t|do not|skip|without|not\s+(now|required|needed)|"
    # "free", but not "Interest-free EMI" / "Worry-free delivery" /
    # "Hassle-free returns": "-" is a word boundary, so \bfree\b matched
    # them and a paid default beside them was reported as basket sneaking.
    # "I'll take the risk" refuses; "I'll take Express Shipping (₹99)" chooses.
    # "Free cancellation" / "free date change" describe a dearer fare tier,
    # not a refusal of anything.
    r"i'?ll\s+take\s+(?:the\s+|my\s+)?(?:risk|chances?)|none|"
    r"(?<![-\u2010\u2011])(?<!interest )(?<!hassle )(?<!worry )(?<!risk )(?<!duty )"
    r"(?<!toll )(?<!tax )(?<!cost )\bfree(?!\s+(?:cancell?ation|reschedul\w*|date\s+change|seat|breakfast|"
    r"wi-?fi|upgrade|meal|baggage)))\b", re.IGNORECASE)


# --- Figures in a label that are not what the label costs ------------------
# Shared by DP-02 (layer1_rules) and DP-12 (layer1_flow), which must agree on
# what a control charges; kept in step with WORTH_RE / THRESHOLD_CLAUSE_RE /
# SAVING_CLAUSE_RE / BENEFIT_CAP_RE in extension/src/detect.js.
_MONEY = r"(?:[₹$€£]|\brs\.?|\binr)\s*[\d,]+(?:\.\d+)?"
# "worth ₹99", "valued at ₹99" -- and the same written after the figure:
# "Free Priority Shipping (₹49 value)", "Complimentary Gift (₹99 worth)".
WORTH_RE = re.compile(r"\b(?:worth|valued\s+at|mrp)\s*" + _MONEY + r"|" + _MONEY + r"\s*(?:worth|value)\b",
                      re.IGNORECASE)
BENEFIT_CAP = (r"(?:\bcover(?:age)?\s*(?:of|up\s*to|upto|worth|for)?|\bsum\s+insured\s*(?:of)?|"
               r"\binsured\s+(?:for|up\s*to|upto)|\bup\s*to|\bupto)\s*" + _MONEY)
NON_CHARGE_AMOUNT_RE = re.compile(
    # an order threshold: "on orders above ₹499", "minimum order ₹999"
    r"\b(?:on\s+)?orders?\s+(?:above|over|under|below|of|worth)\s*" + _MONEY +
    # ...and the other side of a threshold: "Small cart fee on orders under
    # ₹499", "orders below ₹499", "less than ₹499" (as the extension's
    # THRESHOLD_CLAUSE_RE).
    r"|\b(?:above|over|under|below|less\s+than|more\s+than|min(?:imum)?(?:\s+order)?)\s*" + _MONEY +
    # a saving: "Save ₹100", "₹50 cashback", "Flat ₹40 off"
    r"|\b(?:save|saving|savings|cash\s*back|discount|off)\s*(?:up\s*to\s*)?" + _MONEY +
    r"|" + _MONEY + r"\s*(?:cash\s*back|off|discount|saved)\b"
    # a benefit cap: "cover up to ₹5,00,000"
    r"|" + BENEFIT_CAP, re.IGNORECASE)


def strip_non_charge_amounts(label: str) -> str:
    """The label with every figure that is not its price removed: a value
    ("worth ₹99"), an order threshold, a saving or a cover limit."""
    return NON_CHARGE_AMOUNT_RE.sub(" ", WORTH_RE.sub(" ", label or ""))


_AMOUNT_RE = re.compile(r"(?:[₹$€£]|\brs\.?|\binr\b)\s*([\d,]+(?:\.\d+)?)"
                        r"|([\d,]+(?:\.\d+)?)\s*(?:/-|\b(?:usd|inr|eur|gbp)\b)", re.IGNORECASE)
# A deduction, as core.js parseAmounts reads one: a minus touching the
# currency ("-₹50", "−₹50"), or a spaced minus that starts the text or
# follows "(" ("- ₹130", "(- ₹50)"). Never a spaced minus after a word:
# "Fee - ₹49" is still a ₹49 charge.
_NEGATIVE_BEFORE = re.compile(r"[-\u2212]$|(?:^|\()\s*[-\u2212]\s+$")


def positive_amounts(text: str) -> list:
    """Positive money amounts, prefix ("₹49", "Rs. 49") or suffix ("49/-",
    "10 USD") form. A deduction ("-₹50", "(- ₹50)") is not one."""
    out = []
    text = text or ""
    for m in _AMOUNT_RE.finditer(text):
        a, b = m.group(1), m.group(2)
        if m.group(1) is not None and _NEGATIVE_BEFORE.search(text[:m.start()]):
            continue
        try:
            v = float((a or b).replace(",", "") or 0)
        except ValueError:
            continue
        if v > 0:
            out.append(v)
    return out


def charges_something(label: str) -> bool:
    """Does this option carry a price of its own (once non-charge figures
    are removed)? A "decline" peer must not: "Flexi Fare (Free cancellation)
    ₹5,099" is a dearer choice, not a way to say no."""
    return bool(positive_amounts(strip_non_charge_amounts(label)))


# Pre-ticked controls with no price that are acknowledgements, card
# tokenisation or document delivery -- not purchases, whatever nouns they
# contain ("I accept the Data Protection Policy", "Protect and tokenise my
# card as per RBI guidelines", "Email me my warranty certificate").
NON_CHARGE_ACK_RE = re.compile(
    r"\b(privacy|data\s+protection|polic(?:y|ies)|tokeni[sz]\w*|rbi|save\s+(?:my\s+|this\s+)?card|"
    r"e-?mail\s+me|send\s+me|receipt|certificate|invoice|preferences?|"
    # GST details, the address book, a free-text gift note.
    r"gstin|gst\s+(?:details|number|no\.?)|address\s+book|saved\s+address(?:es)?|gift\s+(?:message|note|card\s+message))\b",
    re.IGNORECASE)

# Buying words. A document or policy box that also says one of these ("Add
# travel insurance and email me the certificate") is still a purchase.
# ...and committing words: "I agree to auto-renew my Pro membership monthly
# (Privacy Policy applies)" commits to a plan whatever policy it cites.
PURCHASE_VERB_RE = re.compile(
    r"\b(add|adding|buy|purchase|donate|contribute|auto[\s-]?renew(?:s|al|ing)?|renew|enrol+|enroll|activate|"
    r"upgrade|subscribe)\b", re.IGNORECASE)


# A document sent to you, or a policy you accept (kept in step with
# DOCUMENT_BOX_RE in core.js).
DOCUMENT_BOX_RE = re.compile(
    r"\b(e-?mail\s+me|send\s+me|receipt|certificate|invoice|polic(?:y|ies)|privacy|data\s+protection)\b",
    re.IGNORECASE)


def is_document_or_policy_box(label: str) -> bool:
    """An unpriced box about a document or a policy, not a purchase: "Email
    me my travel insurance certificate", "Send me my extended warranty
    receipt", "I accept the Travel Insurance Policy". Not when it also buys
    something ("Add travel insurance and email me the policy")."""
    return bool(DOCUMENT_BOX_RE.search(label or "")) and not PURCHASE_VERB_RE.search(label or "")


# With no price on the label, only these are unambiguously a paid extra.
# "Protect", "warranty", "cover", "premium", "priority" alone are too broad.
# Not bare "add" / "include": "Add GSTIN for tax credit", "Add this address
# to my address book" and "Include gift message" add nothing to the bill.
# Only "add/include" with the extra it adds.
UNPRICED_ADDON_RE = re.compile(
    r"\b((?:add|include)\s+(?:this\s+|an?\s+|the\s+|my\s+)?(?:\w+[\s-]+){0,2}"
    r"(?:extra|protection|warranty|insurance|cover|gift\s*wrap(?:ping)?|tip|donation|membership|plan|add[\s-]?on)"
    r"|add[\s-]?on|donat(?:e|ion)|contribut(?:e|ion)|charity|tip|round\s+up|insur(?:e|ance)|"
    r"gift\s*wrap|extended\s+warranty|protection\s+plan|membership|travel\s+insurance)\b"
    r"|बीमा|दान|सहयोग\s*राशि", re.IGNORECASE)


def is_recurring_label(text: str) -> bool:
    """Whether a control's own label commits the user to a repeating charge.
    Instalments of a single purchase (EMI, pay later) are not."""
    if text and EMI_RE.search(text):
        return False
    return matches_any(text, RECURRING_BILLING_TERMS) is not None
