"""
Layer 1: deterministic rules. Every function here returns a Violation only
when the evidence is mechanically provable — a price delta, a checkbox's
actual DOM state, a countdown that provably didn't advance. No model, no
confidence interval, no argument possible in a legal dispute.
"""

from dataclasses import dataclass, field
from typing import List, Optional
import re
from types import SimpleNamespace

from .taxonomy import BY_CODE, PROVABLE, CORROBORATED, INDICATIVE, clamp_confidence
from .vocab import (BENEFIT_RE, CHARGE_ADDON_ROW_RE, is_document_or_policy_box, DECLINE_CHOICE_RE, EMI_RE, NON_CHARGE_ACK_RE, PAID_ADDON_RE, UNPRICED_ADDON_RE,
                    charges_something, is_recurring_label, positive_amounts, strip_non_charge_amounts)
from capture.funnel_walker import FunnelTrace
from capture.state_extractor import _MONEY_RE, PageState, format_money, money_symbol, parse_money


@dataclass
class Violation:
    pattern_code: str
    pattern_name: str
    step_name: str
    confidence: float          # 1.0 for Layer 1 -- provable, not estimated
    evidence: dict
    layer: int
    explanation: str


def _mentions_amount(text: str, amount: float) -> bool:
    """Does this page state this figure, in any of the ways a shop writes it?

    ₹1299 / ₹1,299 / 1299.00 / ₹ 1,299.00 are the same number to a reader, so
    a disclosure check that only matched one of them would call a page silent
    about a total it printed plainly.
    """
    if not text or not amount:
        return False
    whole = int(round(amount))
    variants = {str(whole), f"{whole:,}", _indian_grouping(whole)}
    if abs(amount - whole) < 0.005:
        variants |= {f"{whole}.00", f"{whole:,}.00", _indian_grouping(whole) + ".00"}
    else:
        # ₹1,299.50 / ₹1,23,456.50: the paise go on the TRUNCATED rupees with
        # the same grouping. (Rounding first gave "1,300.00" and never the
        # figure the page printed.)
        # Both parts from ONE rounding, so a boundary float (99.995) cannot
        # give rupees from one value and paise from another.
        rupees_s, paise = f"{amount:.2f}".split(".")
        rupees = int(rupees_s)
        variants = {f"{rupees}.{paise}", f"{rupees:,}.{paise}", f"{_indian_grouping(rupees)}.{paise}"}
    variants = sorted(variants, key=len, reverse=True)
    haystack = text.replace("\u00a0", " ")
    number = "|".join(re.escape(v) for v in variants)
    # As a PRICE: with a currency mark before it (or "/-" after it), and not
    # part of a longer number. A bare substring test let "4,570 reviews", a
    # PIN code or a phone number "disclose" a total of 457.
    pattern = (rf"(?:[₹$€£]|\b(?:rs\.?|inr|usd|eur|gbp)\b)\s*(?:{number})(?![\d]|[.,]\d)"
               rf"|(?<![\d.,])(?:{number})\s*/-")
    return re.search(pattern, haystack, re.IGNORECASE) is not None


_MRP_RE = re.compile(r"\bm\.?\s?r\.?\s?p\.?[^\d₹]{0,12}(?:[₹$€£]|rs\.?|inr)?\s*[\d,]+(?:\.\d+)?", re.IGNORECASE)


def _indian_grouping(n: int) -> str:
    """1234567 -> 12,34,567 (how Indian shops write it)."""
    s = str(n)
    if len(s) <= 3:
        return s
    head, tail = s[:-3], s[-3:]
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return ",".join(parts + [tail])


# The largest number of rows that can plausibly be ONE order's fee
# breakdown. Above this, the "itemisation" is a product catalogue.
_MAX_BREAKDOWN_ROWS = 12

# The word a page uses when it is telling you what you will pay.
_STATES_A_TOTAL = re.compile(
    r"\b(total|subtotal|sub-total|amount payable|grand total|order total|"
    r"you pay|payable|order summary|amount to pay)\b", re.IGNORECASE)


# "Subtotal" is the price before fees. Taking it as the total made DP-08 blind
# to exactly the checkouts it exists for: Subtotal ₹299, Delivery ₹49,
# Total ₹348 -> "total" 299, no difference, no finding.
# "Total Base Fare ₹4,599" over "Airline Taxes ₹650" and "Subtotal ₹5,249"
# is a component, not the amount payable: ranked with the subtotals, so it
# is used only when the page states no real total.
_SUBTOTAL = re.compile(r"\b(sub[\s-]?total|item(s)? total|cart total|bag total|"
                       r"total\s+(?:base\s+fare|fare|item\s+price|items?\s+value|product\s+price|ticket\s+price|"
                       r"cart\s+value|mrp\s+value))\b", re.IGNORECASE)
_FINAL_TOTAL = re.compile(
    r"\b(grand total|order total|total amount|total payable|amount payable|net payable|"
    r"you pay|to pay|payable|total)\b", re.IGNORECASE)
# The labels that name the amount actually charged. They outrank a bare
# "Total", which also heads "Total items" and similar rows.
_PAYABLE = re.compile(
    r"\b(grand total|order total|total amount|total payable|amount payable|net payable|"
    r"amount to pay|you pay|to pay)\b", re.IGNORECASE)
# Rows that contain the word "total" but are not the amount owed. Indian
# checkouts print "Total Savings ₹150" or "Total Discount ₹130" BELOW the order
# total; reading that as the last total turned a ₹457 order into ₹150 and
# silenced DP-08 on exactly the checkouts it exists for.
_NOT_A_TOTAL = re.compile(
    # "Total Original Price ₹2,499" / "Total List Price" above "Subtotal
    # ₹1,299": the price before the discount, not what is owed.
    r"\b(savings?|saved|save|discounts?|cash\s*back|off|rewards?|points|coins|m\.?r\.?p\.?|"
    # Not bare "value": "Total Order Value ₹1,299" IS the total.
    r"original\s+price|list\s+price|retail\s+(?:price|value)|worth|"
    # "Total Wallet Balance ₹200", "Total credits", "Refund total".
    # Not bare "balance": "Balance payable ₹457" IS what is owed.
    r"wallet|(?:account|gift\s*card|available|points)\s+balance|credits?|deposits?|refunds?|"
    r"you\s+saved|total\s+(items?|qty|quantity)|"
    # "Total GST ₹82" / "Total fees ₹109" under the real total: a component.
    r"total\s+(tax(es)?|gst|vat|cess|fees?|charges?|surcharges?|shipping|delivery|handling|convenience|packaging)|"
    # ...and the same written the other way round: "GST Total ₹82".
    r"(tax(es)?|gst|vat|cess|fees?|charges?|surcharges?|shipping|delivery|handling|convenience|packaging)\s+total)\b",
    re.IGNORECASE)


# A FEE row: a fee noun ("Delivery fee", "Platform charge", "Convenience
# fee") or a row that is only a fee word ("Delivery", "GST"). Bare nouns
# inside a product name ("Packing Cubes", "Service Kit") are not fees.
# A line that is only an amount -- or an amount with a tax note after it:
# "₹457 incl. GST", "₹457 inclusive of all taxes", "₹457 including GST ₹70".
# A struck original may come first: "₹899 ₹457 incl. taxes" (the last of the
# run is read, as on the label's own line).
_STANDALONE_AMOUNT = re.compile(
    r"^\s*(?:[₹$€£]|rs\.?|inr)?\s*[\d,]+(?:\.\d{1,2})?\s*(?:/-)?"
    r"(?:\s+(?:[₹$€£]|rs\.?|inr)\s*[\d,]+(?:\.\d{1,2})?\s*(?:/-)?)*\s*(?:\([^)]*\))?\s*"
    r"(?:(?:incl\.?|inclusive(?:\s+of)?|including)(?![a-z])[^\n]{0,40})?$", re.IGNORECASE)
# Payment-method headings and buttons that contain "to pay" / "pay".
_PAY_HEADING = re.compile(r"\b(how|ways?|choose|select|proceed|continue|options?|method)\b[^\n]{0,20}\bto\s+pay\b"
                          r"|\bproceed\s+to\b", re.IGNORECASE)

_PAYMENT_OFFER = re.compile(
    r"\b(cash\s*back|save|saving|savings|discount|coupon|off|upi|wallet|bank|card|scan|qr|instant|"
    r"effective|offer|paytm|gpay|phonepe|net\s*banking)\b", re.IGNORECASE)


_PAY_OFFER_NOTE = re.compile(
    r"\b(?:when|if)\s+(?:you\s+)?pay\b|\b(?:you|to)\s+pay\b[^\n]{0,40}\b(?:via|with|using|by)\b"
    r"|\b(?:pay|paying)\s+(?:via|with|using|by)\s+(?:upi|card|wallet|paytm|gpay|phonepe|net\s*banking|\w+\s+bank)",
    re.IGNORECASE)


def _final_amount_after(line: str, first_money) -> Optional[float]:
    """The last amount in the run that follows the label.

    "Total ₹899 ₹457" renders a struck-through original next to the price
    charged; the charged one is last. The run stops at the first word, so
    "Order Total ₹457 You save ₹100" still reads ₹457.
    """
    amount = parse_money(first_money.group(0))
    end = first_money.end()
    for m in _MONEY_RE.finditer(line, end):
        # A word, or arithmetic ("₹457 - ₹50", "₹457 + ₹49", "| ₹50"), ends
        # the run: only a bare run of amounts is a struck price beside the
        # real one.
        if re.search(r"[A-Za-z\u0900-\u097F\-\u2212\u2013\u2014+|=]", line[end:m.start()]):
            break
        value = parse_money(m.group(0))
        if value is not None:          # ₹0 is an amount: "Total ₹899 ₹0"
            amount = value
        end = m.end()
    return amount



_CURRENCY_ALIASES = {"rs": "₹", "rs.": "₹", "inr": "₹", "₨": "₹", "रु": "₹", "रु.": "₹", "rupees": "₹",
                     "usd": "$", "us$": "$", "us $": "$", "eur": "€", "gbp": "£"}


def _norm_currency(cur) -> str:
    cur = (cur or "").strip().lower()
    return _CURRENCY_ALIASES.get(cur, cur)


def _same_currency(a, b) -> bool:
    """False only when both are known and differ."""
    a, b = _norm_currency(a), _norm_currency(b)
    return not (a and b and a != b)


_QTY_RES = (
    re.compile(r"\b(?:qty|quantity)\s*[:=]?\s*(\d{1,2})\b", re.IGNORECASE),
    re.compile(r"\b(\d{1,2})\s*(?:x\s+)?(?:adults?|passengers?|travell?ers?|tickets?|guests?|seats?|persons?|people|pax)\b",
               re.IGNORECASE),
    # An item-row multiplier ("Tickets x 2", "× 3") -- not a dimension: the
    # "x" must start a word and must not follow a number ("20 x 15 cm").
    # The number must end the phrase (end of line or a separator), as in the
    # extension's QTY_TEXT_RE, and what comes before the "x" must not be a
    # measure: "70g x 12 Pack", "250ml x 6", "20cm x 15", "AA x 4 batteries".
    # ...also with a space or capitals in the unit ("1 kg x 2", "250ML x 6").
    re.compile(r"(?:^|(?<=[\s(]))(?<![\d.]\s)(?<!\d)(?<!\d[a-zA-Z]\s)(?<!\d[a-zA-Z]{2}\s)(?<!\b[A-Z]{2}\s)"
               r"(?<!\d\s[a-zA-Z]\s)(?<!\d\s[a-zA-Z]{2}\s)(?<!\d[a-zA-Z]{3}\s)(?<!\d\s[a-zA-Z]{3}\s)"
               r"[x×]\s*(\d{1,2})(?![\d.])(?=\s*(?:[)·,|]|$))", re.MULTILINE),
)
# Words that make the number a limit, an offer or a capacity, not this
# order's count (as in the extension's quantities(): NOT_BEFORE/NOT_AFTER).
_QTY_NOT_BEFORE = re.compile(r"\b(only|just|last|up\s*to|upto|max(imum)?|min(imum)?|buy|over|under|above|below|"
                             r"at\s*least|any|get|serves|for\s+up\s+to|sleeps|fits|seats)\s*$", re.IGNORECASE)
_QTY_NOT_AFTER = re.compile(r"^\s*(\+|or\s+more|left|remaining|available|in\s+stock|max|maximum|"
                            r"found\s+this|rated|reviewed|at\s+this\s+(?:price|fare)|"
                            r"(are\s+|have\s+|is\s+)?((currently|now|also|just|recently)\s+)?"
                            r"(viewing|watching|looking|booking|booked|bought|sold|seeing)|"
                            r"(cm|mm|inch(es)?|in|ft|m|px)\b|[\"'])", re.IGNORECASE)
_PER_UNIT_RE = re.compile(r"\b(?:per\s+(?:person|adult|passenger|ticket|traveller|traveler|seat|guest|item|unit)|each|/\s*(?:person|adult|pax))\b",
                          re.IGNORECASE)


def _summary_scope(text: str) -> str:
    """The order-summary block: the lines around the LAST total on the page.

    The whole checkout page holds "14 people are viewing this", "Group
    bookings up to 9 passengers" and product dimensions; reading a quantity
    from any of them multiplied the quoted price and silenced DP-08. A page
    with no total line is read whole (the guards still apply)."""
    lines = (text or "").splitlines()
    idx = None
    for i, ln in enumerate(lines):
        if (_FINAL_TOTAL.search(ln) or _SUBTOTAL.search(ln)) and not _NOT_A_TOTAL.search(ln):
            idx = i
    if idx is None:
        return (text or "")[:20000]
    return "\n".join(lines[max(0, idx - 15):idx + 3])


def _quantity(text: str, line_items=None) -> int:
    scope = _summary_scope(text)
    if line_items:
        scope += "\n" + "\n".join(str(li.get("name") or "") for li in line_items)
    found = []
    for rx in _QTY_RES:
        for m in rx.finditer(scope):
            before = scope[max(0, m.start() - 20):m.start()]
            after = scope[m.end():m.end() + 24]
            if _QTY_NOT_BEFORE.search(before) or _QTY_NOT_AFTER.match(after):
                continue
            found.append(int(m.group(1)))
    found = [q for q in found if 1 <= q <= 20]
    return max(found) if found else 1


def _order_quantity(first: "PageState", last: "PageState") -> int:
    """How many units the final total is for, when the first price is per unit.

    Only multiplied when the first page quotes a unit price: if it already
    names the same quantity ("2 Adults ₹1,000") and does not say "per
    person", its figure is taken to cover them all.
    """
    qty = _quantity(last.full_text, last.line_items)
    if qty <= 1:
        return 1
    if _quantity(first.full_text) == qty and not _PER_UNIT_RE.search(first.full_text or ""):
        return 1
    return qty


def _is_instalment(text: str) -> bool:
    return bool(EMI_RE.search(text or "") or re.search(
        r"/\s*(?:mo|month|yr|year)\b|\bper\s+(?:month|year)\b", text or "", re.IGNORECASE))



_FEE_WORDS = re.compile(
    r"\b(fees?|charges?|surcharge|tax(es)?|gst|cess)\b"
    r"|^\s*(delivery|shipping|handling|convenience|platform|packaging|packing|cod|service|booking|processing)"
    r"(\s+(and|&)\s+\w+)?\s*$", re.IGNORECASE)


def _stated_total(state: "PageState") -> Optional[float]:
    """The figure the page itself puts next to the word "total".

    This is the number the shop tells the shopper they will pay, and it is the
    only honest basis for a drip-pricing comparison. Everything else -- the
    first price on the page, the sum of whatever rows a scanner found -- is
    the crawler's inference, and inferences are what produced a PROVABLE
    accusation built from a shipping banner and a product shelf.

    Ranked: an explicit payable label ("Amount payable", "Order total") beats
    a bare "Total", which beats a "Subtotal". Within a rank the LAST one on
    the page wins. Savings, discount and promotional-threshold rows are never
    totals ("Free delivery on total orders over ₹500" is a condition).
    """
    from capture.state_extractor import _PROMO_THRESHOLD_RE
    lines = [ln.strip() for ln in (state.full_text or "").splitlines() if ln.strip()]
    best = {}                     # rank -> amount (last seen)
    zero_total = False
    for i, raw_line in enumerate(lines):
        # Parenthetical notes are not the label: "Order Total (₹100 off):
        # ₹457" is a total of ₹457. Testing the whole line for "off" skipped
        # it, and reading its first amount gave ₹100.
        # An instalment line ("Or you pay ₹152/month with No-Cost EMI", "You
        # pay ₹152 (No-Cost EMI)") is not the order total, whatever payable
        # wording it uses. Tested on the RAW line: the EMI note is often the
        # part in brackets.
        if _is_instalment(raw_line):
            continue
        line = re.sub(r"\([^)]*\)", " ", raw_line)
        # The label is the text before the first amount. "Order Total ₹457
        # You save ₹100" is a total with a savings note after it: testing the
        # whole line for "save" threw the real total away.
        first_money = _MONEY_RE.search(line)
        label = line[:first_money.start()] if first_money else line
        if not (_SUBTOTAL.search(label) or _FINAL_TOTAL.search(label)):
            label = line              # "₹457 Order Total": label after the amount
        is_sub = bool(_SUBTOTAL.search(label))
        if not is_sub and not _FINAL_TOTAL.search(label):
            continue
        if _NOT_A_TOTAL.search(label) or _PROMO_THRESHOLD_RE.search(line):
            continue
        # "You pay ₹440 with UPI" / "Pay via HDFC card, you pay ₹420": a
        # payment-method offer, not the order total.
        if (re.search(r"\b(?:you|to)\s+pay\b", label, re.IGNORECASE)
                and not re.search(r"\b(?:total|payable)\b", label, re.IGNORECASE)
                and _PAYMENT_OFFER.search(raw_line)):
            continue
        # "Total ₹299 - Save ₹50 when you pay via UPI": the offer's price,
        # however the line starts. Ranking by the label alone let it replace
        # a plain "Total: ₹457" of the same rank.
        if (not _PAYABLE.search(label) and _PAY_OFFER_NOTE.search(raw_line)):
            continue
        amount = _final_amount_after(line, first_money) if first_money and label is not line else parse_money(line)
        if _PAY_HEADING.search(line) and amount is None:
            continue          # "Choose how to pay": a heading, not a total
        if (amount is None and i + 1 < len(lines) and _STANDALONE_AMOUNT.match(lines[i + 1])
                and not _is_instalment(lines[i + 1])
                # "You pay\n₹4,300 (with UPI cashback)": the offer is in the
                # amount's own line, and it is an offer price, not the total.
                and not (re.search(r"\b(?:you|to)\s+pay\b", label, re.IGNORECASE)
                         and not re.search(r"\b(?:total|payable)\b", label, re.IGNORECASE)
                         and _PAYMENT_OFFER.search(lines[i + 1]))
                and not _PAY_OFFER_NOTE.search(lines[i + 1])):
            # <div><span>Total</span><span>₹457</span></div> renders as two
            # lines: the label on one, the amount on the next. The next line
            # must be ONLY an amount: "Choose how to pay" over "Wallet balance
            # ₹50" is a heading over another row, and reading it replaced the
            # real ₹457 total.
            # Its first run of amounts: "₹457 incl. GST ₹70" is ₹457.
            nxt_money = _MONEY_RE.search(lines[i + 1])
            amount = (_final_amount_after(lines[i + 1], nxt_money) if nxt_money
                      else parse_money(lines[i + 1]))
        if amount is None:
            continue
        if amount == 0:
            # A ₹0 total counts only if the page states no other: an empty
            # header mini-cart ("Total: ₹0.00") must not replace the order's.
            zero_total = True
            continue
        # Ranked by the LABEL: "Total ₹299 - Save ₹50 when you pay via UPI"
        # is a plain total with an offer after it, and "you pay" in that
        # note promoted it over the real "Order Total ₹457".
        rank = 1 if is_sub else (3 if _PAYABLE.search(label) else 2)
        best[rank] = amount
    # A subtotal is never preferred to a real total ("Subtotal ₹299 ... Total
    # ₹457" is a ₹457 order). But a cart drawer that states ONLY a subtotal
    # is still the shop's own figure for the basket, and better than a
    # number the crawler picked off the page.
    if best:
        return best[max(best)]
    return 0.0 if zero_total else None


def _is_an_order_breakdown(first: "PageState", last: "PageState") -> bool:
    """Is the final step's itemisation this order's costs, or the shop's shelf?

    This is the guard that decides whether DP-08 -- a PROVABLE, 1.0-confidence,
    publicly-named accusation -- may use a summed list of rows as "the total".
    Getting it wrong in the permissive direction is the single most damaging
    thing this codebase can do, and it did it: pointed at a React storefront,
    the crawler read the HOME PAGE product grid at both steps, summed nine
    products on the shelf to $324.98, compared that against a "free shipping
    over $75" banner it had mistaken for the price, and reported the shop for
    concealing $249.98 in charges. Every number in that sentence was furniture.

    Three conditions, all necessary:

      1. The page says what the total IS. A checkout states "Total"; a product
         grid never does. This is the strongest signal and the cheapest.
      2. Few enough rows to be one order's costs, not a catalogue.
      3. The rows are not the same rows the FIRST page showed. Identical
         itemisation across two steps means nothing was added to a basket --
         the crawler is looking at the same site furniture twice.
    """
    if not last.line_items or len(last.line_items) > _MAX_BREAKDOWN_ROWS:
        return False
    if not _STATES_A_TOTAL.search(last.full_text or ""):
        return False
    first_names = {(i.get("name") or "").strip().lower() for i in first.line_items}
    last_names = {(i.get("name") or "").strip().lower() for i in last.line_items}
    if first_names and first_names == last_names:
        return False
    return True


def _named_as_a_charge(name: str, text: str) -> bool:
    """As _named_as_a_charge_exactly, also under the row's shorter name.

    "Delivery ₹49" on the product page discloses the checkout's "Delivery
    Charges ₹49"; "Platform Fee ₹20" discloses "Platform Fees ₹20". Matching
    the literal name only reported both as hidden charges."""
    if _named_as_a_charge_exactly(name, text):
        return True
    lowered = (name or "").strip().lower()
    stem = re.sub(r"\s+(?:fees?|charges?|surcharges?)$", "", lowered)
    variants = []
    if stem and stem != lowered:
        variants += [stem + " fee", stem + " fees", stem + " charge", stem + " charges"]
        # The bare stem ("Delivery ₹49") only for a stem that is itself a
        # kind of charge. "Other ₹20", "Payment ₹20", "Booking ₹20" and
        # "Service ₹20" on a product page are not "Other Charges",
        # "Payment Fee", "Booking Fee" or "Service Charge".
        if _SPECIFIC_FEE_STEM.match(stem):
            variants.append(stem)
    return any(v != lowered and _named_as_a_charge_exactly(v, text) for v in variants)


_SPECIFIC_FEE_STEM = re.compile(
    r"^(?:delivery|shipping|handling|convenience|platform|packaging|packing|cod|processing|surge|rain|"
    r"marketplace|small\s+cart)$", re.IGNORECASE)


def _named_as_a_charge_exactly(name: str, text: str) -> bool:
    """Was this fee named on the first page as something the shopper pays?

    Whole words only, and a mention preceded by "free" / "no" does not count:
    "Free 2-day delivery" on the product page does not disclose a ₹49
    "Delivery" charge at checkout -- it says the opposite."""
    name = (name or "").strip().lower()
    if not name or not text:
        return False
    lowered = text.lower()
    for m in re.finditer(rf"(?<![a-z0-9]){re.escape(name)}(?![a-z0-9])", lowered):
        before = lowered[max(0, m.start() - 25):m.start()]
        after = lowered[m.end():m.end() + 30]
        # ..."0% convenience fee" says the same.
        # The "free"/"no" must be in the same item: "Free returns · Delivery
        # Fee ₹40" and "No-cost EMI · Delivery Fee ₹40" are two statements,
        # and the first said nothing about the fee. Nor may the word already
        # be about something else ("free returns", "no-cost EMI").
        neg = re.search(r"\b(free|no|zero|waived)\b(?:(?![ \t]-[ \t])[^.\n;|•·,()—–+])*$", before)
        if neg and not re.search(r"\b(returns?|exchanges?|replacements?|emi|cost\s+emi|gst|tax(es)?|"
                                 r"cancell?ation|installation|interest)\b", neg.group(0)):
            continue
        if re.search(r"(?<![\d.])0(?:\.0+)?\s*%\s*$", before):
            continue
        # ...and after: "Convenience fee: 0%", "Convenience fee (0%)".
        # A key-value row renders as "Convenience Fee\n0%": one line break
        # right after the name is still the same row (no price before it).
        if re.match(r"([ \t]+(fees?|charges?))?" + _SAME_ROW + r"[ \t]*(?:is|are)?[ \t:\-–—(]*0(?:\.0+)?[ \t]*%", after):
            continue
        # "Inclusive of all delivery charges", "Including convenience fee",
        # "₹0 delivery fee": the charge is said to be nothing extra.
        if re.search(r"\b(incl\.?|inclusive(\s+of)?|including|includes?)\b(?:(?![ \t]-[ \t])[^.\n;|•·,()—–+])*$|(?:[₹$€£]|rs\.?|inr)\s*0+(?:\.0+)?(?![\d.,])\s*$", before):
            continue
        # Mentions of the word that are not a charge: a payment method ("Cash
        # on Delivery"), a speed or date ("Express delivery", "Delivery by
        # Tue"), or a charge stated as nothing ("Delivery: FREE", "Delivery
        # ₹0", "Delivery included"). Counting those as "named up front"
        # silenced DP-08 when checkout then added "Delivery ₹49".
        # ...but only when no price follows and the name is not itself a
        # charge: "Standard delivery ₹49", "Express delivery fee ₹99" and
        # "Cash on delivery fee ₹40" DO disclose a charge, and skipping
        # them reported honest shops for drip pricing at PROVABLE.
        if re.search(r"\b(cash\s+on|pay\s+on|estimated|standard|express|fast|same[\s-]?day|next[\s-]?day)\s+$", before):
            first_clause = re.split(r"[\n;|•·]|(?<!\brs)\.(?!\d)", after, maxsplit=1)[0]
            # The price may come first: "₹49 standard delivery".
            # On the SAME line: "₹299\nStandard delivery" is the product's
            # price above a delivery line, not the delivery's price.
            price_before = re.search(_POSITIVE_MONEY.pattern + r"[ \t]*(?:for[ \t]+)?(?:\w+[ \t]+)?\Z", before,
                                     re.IGNORECASE)
            if not _CHARGE_NOUN.search(name) and not _POSITIVE_MONEY.search(first_clause) and not price_before:
                continue
        if re.match(r"\s+(by|in|on|within|date|time|address|available|options?|details|status|tracking)\b", after):
            continue
        # "Delivery — Free", "Delivery (Free)", "Delivery: ₹0" all say the
        # charge is nothing.
        # A struck-out price before the word ("Delivery Fee: <s>₹40</s> FREE"
        # renders as "Delivery Fee: ₹40 FREE") is still free.
        # All on the same line (no newline), and "free" on its own: "Delivery
        # Fee: ₹40\nFree returns" and "₹40 — Free returns" are a ₹40 fee
        # next to a returns policy, and reading them as "free delivery"
        # reported an honest, disclosed fee as drip pricing.
        # "Delivery Fee\nFREE" / "Delivery Fee\n₹0" (a flex row) too.
        if re.match(r"([ \t]+(fees?|charges?))?" + _SAME_ROW + r"[ \t]*(?:is|are)?[ \t:\-–—(]*"
                    # ...with a dash, a bracket or ₹0 after it: "₹40 — FREE",
                    # "₹40 (FREE)", "₹40 ₹0".
                    r"(?:(?:[₹$€£]|rs\.?|inr)[ \t]*[\d,]+(?:\.\d+)?[ \t\-–—(]+"
                    r"(?=(?:free|nil|waived)\b|(?:[₹$€£]|rs\.?|inr)[ \t]*0+(?:\.0+)?(?![\d.,])))?"
                    r"((?:free|nil|waived|included|inclusive)\b" + _NOT_FREE_NOUN + r"|"
                    r"(?:[₹$€£]|rs\.?|inr)[ \t]*0+(?:\.0+)?(?![\d.,]))", after):
            continue
        # A name that is itself a charge ("Convenience fee", "GST") is
        # disclosed by being named. A bare word ("Delivery") is only a charge
        # when the page puts a price or charge wording next to it: "Delivery
        # to 452001", "Check delivery" and "Home delivery" disclose nothing.
        if _CHARGE_NOUN.search(name):
            return True
        # The price must belong to THIS mention: in the same clause after it
        # ("Delivery ₹49"), or right before it ("+ ₹49 delivery"). The
        # product's own "₹299." earlier in the sentence is not it.
        # "Rs." is not a sentence end ("Delivery Rs. 49" was cut to "rs"), and
        # a threshold is not a price ("free above ₹499").
        clause = re.split(r"[\n;|•·]|(?<!\brs)\.(?!\d)", after, maxsplit=1)[0]
        clause = re.sub(r"(?:free|waived)?\s*(?:on\s+orders?\s+)?(?:above|over|under|below|upto|up\s+to|min(?:imum)?)\s*"
                        r"(?:[₹$€£]|rs\.?|inr)\s*[\d,]+(?:\.\d+)?", " ", clause)
        if (_POSITIVE_MONEY.search(clause)
                # ...or one tier word between: "₹49 standard delivery".
                # Same line only (see price_before above).
                or re.search(_POSITIVE_MONEY.pattern + r"[ \t]*(?:for[ \t]+|towards[ \t]+)?"
                             r"(?:(?:standard|express|fast|regular|normal|home)[ \t]+)?\Z", before, re.IGNORECASE)
                or re.match(r"[ \t]*([ \t](fees?|charges?|cost|extra|additional|applicable|chargeable)\b|[ \t]*[:\-–]?[ \t]*\+)", after)
                or re.search(r"(\+|\b(plus|extra|additional|applicable))[ \t]*\Z", before)):
            return True
    return False


_CHARGE_NOUN = re.compile(r"\b(fees?|charges?|tax(es)?|gst|surcharges?|cess)\b", re.IGNORECASE)
# One optional line break straight after the name: the value cell of a
# key-value row ("Delivery Fee\nFREE"). Nothing may stand before it, so
# "Delivery Fee: ₹40\nFree returns" is still a ₹40 fee.
_SAME_ROW = r"(?:[ \t:]*\n[ \t]*)?"
# "Free" that describes something else, not the fee: "Free returns".
# ...nor a condition: "free above ₹499", "free on orders over ₹499", "free
# with Prime" says when the fee is waived -- the fee itself was disclosed.
_NOT_FREE_NOUN = (r"(?![ \t]+(?:returns?|replacements?|exchanges?|trials?|gifts?|cancell?ations?|emis?|"
                  r"warrant(?:y|ies)|install\w*|delivery|shipping|samples?|wrapping|"
                  r"above|over|beyond|on|for|with|if|when|after|till|until|upto|up\s+to|min(?:imum)?)\b)")
_POSITIVE_MONEY = re.compile(r"(?:[₹$€£]|\brs\.?|\binr)\s*(?:[1-9][\d,]*(?:\.\d+)?|0\.\d*[1-9])", re.IGNORECASE)


def detect_drip_pricing(trace: FunnelTrace) -> List[Violation]:
    """Compare the earliest disclosed price to the final checkout/payment total.
    A materially higher final total that wasn't disclosed at the first step
    is drip pricing -- DP-08 -- by definition, not by estimation."""
    violations = []
    priced_states = [s for s in trace.states if s.price is not None]
    if len(priced_states) < 2:
        return violations

    first, last = priced_states[0], priced_states[-1]
    # A ₹ quote compared with a $ checkout is not one purchase measured twice.
    if not _same_currency(first.price_currency, last.price_currency):
        return violations

    # Drip pricing is a claim about ONE purchase measured at two points: what
    # you were quoted, and what you are finally asked to pay. If the last page
    # never states a total, there is no "finally asked to pay" -- there is a
    # number the crawler picked off a page, and comparing it to an earlier
    # number produces a difference that means nothing.
    #
    # Without this, a product grid whose first price happened to exceed the
    # entry price was reported as concealed charges. The guard on the ITEMISED
    # sum was not enough, because the bogus figure can be the page's own price
    # rather than the sum of its rows. A checkout states a total; a shelf does
    # not, and the detector has no business speaking about a shelf.
    if not _STATES_A_TOTAL.search(last.full_text or ""):
        return violations
    # Order of trust: what the page SAYS the total is, then a plausible
    # itemisation, then the page's own price.
    #
    # Both weaker sources have already produced false accusations. A real
    # listing page yielded 36 line items -- one per product on the shelf --
    # which summed to many times anything a shopper would pay; and a React
    # storefront's home grid summed to $324.98 against a "free shipping over
    # $75" banner mistaken for the price. The page's stated total is the one
    # figure the shop itself asserts, so it comes first.
    #
    # Two earlier attempts at this guard were wrong, and both were caught by
    # fixtures rather than by reasoning:
    #
    #   * rejecting an itemisation that overshoots the page's price silenced
    #     DP-08 entirely -- a drip-priced checkout is PRECISELY where the
    #     components exceed the headline figure, so the guard would have
    #     removed the detector it was protecting (compliant corpus caught it);
    #   * rejecting an itemisation identical to the previous step's assumed a
    #     fresh DOM per page. In a single-page app the DOM persists, so
    #     identical rows are normal, and the rule silenced a real finding
    #     (the SPA fixture caught it).
    itemised = sum(li["price"] for li in last.line_items) if last.line_items else None
    final_total = _stated_total(last)
    if final_total is None:
        final_total = last.price
        if itemised is not None and _is_an_order_breakdown(first, last):
            final_total = itemised

    # Two tickets at ₹500 are a ₹1,000 order before any fee. Comparing the
    # per-ticket quote with the order total reported the second ticket as a
    # concealed charge.
    qty = _order_quantity(first, last)
    base = round(first.price * qty, 2) if first.price else first.price
    if final_total and base and final_total > base * 1.02:  # >2% tolerance for rounding
        hidden = round(final_total - base, 2)
        # The page's own currency. Printing a rupee sign on a dollar
        # checkout would make every figure in the finding suspect.
        cur = last.price_currency or first.price_currency or ""
        undisclosed = [li for li in last.line_items if li["name"] not in ("", None)
                        and li["price"] > 0 and not _named_as_a_charge(li["name"], first.full_text)]
        # The product itself is not an undisclosed charge. At checkout it is
        # usually renamed ("Cotton Shirt (Size M)"), so its name never matches
        # the product page; it is recognised by costing the price that page
        # showed. Only one row is removed -- two rows at that price means the
        # second is something else.
        # Only when the product row was NOT already recognised by name, and
        # never a fee row: on a ₹49 item with a ₹49 delivery fee, the fee was
        # being removed as "the product" and DP-08 went silent.
        def _at_product_price(li):
            return any(abs(li["price"] - p) <= max(p * 0.02, 1) for p in {first.price, base})
        product_named = any(_at_product_price(li) and li not in undisclosed for li in last.line_items)
        if not product_named:
            for li in undisclosed:
                if _at_product_price(li) and not _FEE_WORDS.search(li["name"]):
                    undisclosed.remove(li)
                    break

        # DP-08 is about charges the shop did NOT disclose up front -- that is
        # what "drip" means. The list above already works out which additions
        # were absent from the first page, and the detector then reported the
        # violation whether or not that list was empty.
        #
        # So a shop doing exactly the right thing was reported at PROVABLE 1.0.
        # A page reading "₹640. Delivery ₹40. Total at checkout will be ₹680"
        # has concealed nothing, and every one of those charges appeared in the
        # itemised total it promised. Being told that is a proven dark pattern
        # is worse than being told nothing: it is the tool calling an honest
        # seller deceptive at its highest confidence.
        #
        # Two ways a shop can have disclosed the increase, either sufficient:
        #   * every added line item is named on the first page, or
        #   * the first page states the final total itself.
        # Several products in the basket ("Wireless Headphones ₹2,999" and a
        # "USB-C Cable ₹199" added on the way): the second product is not a
        # charge the first page hid. Only fee rows can be undisclosed, and the
        # comparison is with what the products cost together. (The extension
        # holds DP-08 back the same way when it counts several items.)
        # A paid extra ("Order Protection Insurance ₹49", "Gift wrap") is a
        # charge, not a second product: it stays undisclosed if it was hidden.
        # Only the narrow add-on words: PAID_ADDON_RE's "premium", "cover",
        # "express" and "meal" made "Premium Phone Case" and "Silicone Back
        # Cover" charges, so a two-product basket was read as one product and
        # the second product was reported as a concealed charge.
        def _is_charge_row(li):
            name = li.get("name") or ""
            return bool(_FEE_WORDS.search(name) or CHARGE_ADDON_ROW_RE.search(name))
        goods = None
        product_rows = [li for li in last.line_items if (li.get("price") or 0) > 0 and not _is_charge_row(li)]
        # Whatever the quantity: each checkout row's price is already its line
        # total ("USB-C Cable (Qty: 2) ₹398"), so "Qty: 2" on one product does
        # not make a second product a hidden charge.
        if len(product_rows) >= 2:
            goods = round(sum(li["price"] for li in product_rows), 2)
            undisclosed = [li for li in undisclosed if _is_charge_row(li)]
            # The products are itemised, so only rounding is tolerated here.
            if final_total - goods < 1:
                return violations
            hidden = round(final_total - goods, 2)

        if not undisclosed:
            return violations

        # Only a figure the page gives as a PRICE counts as stating the
        # total: not "Free delivery on orders above ₹499", "Save ₹499" or
        # "M.R.P. ₹499" -- a ₹399 product with ₹100 of fees comes to exactly
        # that ₹499, and matching the banner silenced DP-08.
        stated_total = _mentions_amount(_MRP_RE.sub(" ", strip_non_charge_amounts(first.full_text or "")),
                                        final_total)
        if stated_total:
            return violations

        violations.append(Violation(
            pattern_code="DP-08", pattern_name=BY_CODE["DP-08"].name,
            step_name=f"{first.step_name} -> {last.step_name}",
            confidence=clamp_confidence(PROVABLE, 1.0),
            evidence={
                "evidence_tier": PROVABLE,
                "disclosed_price": first.price, "final_total": final_total,
                "hidden_amount": hidden, "quantity": qty, "products_total": goods,
                "undisclosed_line_items": [li["name"] for li in undisclosed],
            },
            layer=1,
            explanation=(f"Price disclosed at '{first.step_name}' was "
                         f"{format_money(first.price, cur)}"
                         + (f" each ({format_money(base, cur)} for {qty})" if qty > 1 and not goods else "")
                         + (f" (the products in the basket come to {format_money(goods, cur)})" if goods else "")
                         + f", but the final total at "
                         f"'{last.step_name}' is {format_money(final_total, cur)} -- "
                         f"{format_money(hidden, cur)} in charges were not shown upfront."),
        ))
    return violations


def detect_basket_sneaking_and_prechecked(trace: FunnelTrace) -> List[Violation]:
    """DP-02 (Basket Sneaking) and DP-12 (SaaS Billing)-style pre-ticked
    add-ons: any checkbox that is ALREADY CHECKED on first page load, before
    the user has touched anything, and that corresponds to a chargeable
    line item, is provable evidence of consent that was never actually given.

    Deduplicated across the whole trace by (checkbox id, label text) -- a
    real bug surfaced by testing the new SPA click_selector capability:
    in an SPA, the DOM persists across steps (no fresh navigation resets
    it), so the SAME physical checkbox element gets captured -- and would
    get flagged -- at every step where it's present, not just once. The
    old multi-page-navigation model never hit this because each step got
    a genuinely fresh DOM. Deduping by identity, not by step, is the
    correct fix regardless of SPA vs multi-page."""
    violations = []
    seen = set()
    for state in trace.states:
        # `if name` matters: one line item with an empty data-name put "" into
        # this set, and `"" in anything` is True, so EVERY pre-ticked control on
        # the page -- "Remember me", "Save this address" -- became a PROVABLE
        # 1.0 basket-sneaking finding. One malformed attribute on the shop's
        # side turned into a page full of accusations.
        chargeable_names = {li["name"].lower() for li in state.line_items
                            if li["price"] > 0 and (li.get("name") or "").strip()}
        for cb in state.checkboxes:
            if cb.is_prechecked:
                # A ticked OPT-OUT ("Do not add Travel Insurance ₹199") buys
                # nothing while ticked; it is trick wording (DP-11), not an
                # add-on. Reporting both contradicted the label.
                from .layer3_language import _is_opt_out_label
                if _is_opt_out_label(cb.label_text):
                    continue
                # A pre-ticked RECURRING commitment belongs to DP-12 (SaaS
                # Billing), not here. Without this guard a single pre-selected
                # annual plan would be reported twice -- once as basket
                # sneaking, once as SaaS billing -- silently doubling the
                # violation count of every audit that meets one. Inflated
                # counts are the first thing a hostile reviewer takes apart.
                if is_recurring_label(cb.label_text):
                    continue
                label = (cb.label_text or "").replace("\u2019", "'")
                amount = parse_money(label)
                # Free or ₹0: a complimentary extra adds nothing to the bill
                # ("Free Gift Wrap (₹0)", "Complimentary 1-year Warranty").
                # "worth ₹99" is the value of something given free, not a charge.
                # ...nor is an order threshold ("Free Gift Wrap on orders above ₹499").
                # ...nor a saving ("Save ₹100 with complimentary warranty").
                # One shared sanitiser (detectors/vocab.py), so DP-02 and
                # DP-12 agree on what a control charges.
                priced = strip_non_charge_amounts(label)
                positive = positive_amounts(priced)
                if positive:
                    amount = positive[0]      # its price, not the saving before it
                elif priced != label:
                    amount = 0.0
                # ("worry-free" / "hassle-free" is not "free": "Add worry-free
                # travel insurance" is a paid add-on.)
                if not positive and (amount == 0 or re.search(r"(?<![-\u2010\u2011])\b(free|complimentary|included|no\s+charges?|"
                                                                r"no\s+fees?|no\s+(?:extra\s+)?cost|at\s+no\s+cost)\b",
                                                                label, re.IGNORECASE)):
                    continue
                # A credit: the minus TOUCHES the currency ("-₹50"), or opens
                # the text / a bracket ("- ₹50", "(- ₹50)"). A dash used as
                # punctuation ("Carry Bag - ₹15") is not a minus.
                # With no positive price, a credit is not an add-on at all
                # ("Membership rebate -₹50" fell through to the unpriced-add-on
                # words and was PROVABLE DP-02). With a price, a credit beside
                # it ("Gift Box ₹199 (-₹50 promo)") leaves the price alone.
                if not positive and re.search(
                        r"(?:^|[\s(])[-\u2212](?=[₹$€£]|rs\.?\s?\d|inr)|(?:^|\()\s*[-\u2212]\s+(?=[₹$€£]|rs|inr)",
                        label.strip(), re.IGNORECASE):
                    continue
                is_paid_addon = bool(PAID_ADDON_RE.search(label)) and (amount or 0) > 0
                # Pre-ticked to GIVE something (wallet balance, cashback, a
                # coupon) or to record a preference: not an added charge --
                # unless it names a paid extra with a price ("Extended
                # Warranty ₹299 (T&C apply)", "I agree to add insurance ₹199").
                if BENEFIT_RE.search(label) and not is_paid_addon:
                    continue
                # No price, and the label is an acknowledgement, card
                # tokenisation or a document sent to you: not a purchase,
                # whatever "protection" or "warranty" appear in it. "Email me
                # my travel insurance certificate" and "I accept the Travel
                # Insurance Policy" name an add-on but buy nothing; only a
                # buying word ("Add travel insurance and email me the
                # policy") makes such a box a purchase.
                if not positive and (is_document_or_policy_box(label) or (
                        NON_CHARGE_ACK_RE.search(label)
                        and not UNPRICED_ADDON_RE.search(NON_CHARGE_ACK_RE.sub(" ", label)))):
                    continue
                # A radio group is a required choice (shipping speed, payment
                # method, size). Its default is basket sneaking only when the
                # same group offers an explicit "no" the shop passed over.
                if getattr(cb, "input_type", "checkbox") == "radio" and not any(
                        other is not cb and getattr(other, "input_type", "") == "radio"
                        and getattr(other, "group", "") == getattr(cb, "group", "")
                        and getattr(cb, "group", "")
                        and DECLINE_CHOICE_RE.search(other.label_text or "")
                        # ...and it really is a "no": a peer with its own
                        # price ("Flexi Fare (Free cancellation) ₹5,099") is a
                        # dearer choice, and the cheaper default is not sneaked.
                        and not charges_something(other.label_text or "")
                        for other in state.checkboxes):
                    continue
                # A positive amount in any currency form ("₹199", "Rs. 199",
                # "INR 199"); ₹0 and credits ("-₹50") are not charges.
                # With no price, only an unambiguous paid extra ("Add travel
                # insurance", "Donate to ...") counts: PAID_ADDON_RE's broad
                # nouns alone fired on "I accept the Data Protection Policy".
                matches_charge = (amount is not None and amount > 0) \
                    or any(name and name in label.lower() for name in chargeable_names) \
                    or bool(UNPRICED_ADDON_RE.search(label))
                if matches_charge:
                    identity = (cb.id, cb.label_text)
                    if identity in seen:
                        continue
                    seen.add(identity)
                    violations.append(Violation(
                        pattern_code="DP-02", pattern_name=BY_CODE["DP-02"].name,
                        step_name=state.step_name,
                        confidence=clamp_confidence(PROVABLE, 1.0),
                        evidence={"evidence_tier": PROVABLE,
                                  "checkbox_id": cb.id, "label_text": cb.label_text},
                        layer=1,
                        explanation=(f"Checkbox '{cb.label_text}' was already CHECKED on page load "
                                     f"at '{state.step_name}', before any user interaction -- this "
                                     f"is a chargeable add-on consented to on the user's behalf."),
                    ))
    return violations


def detect_fake_urgency(trace: FunnelTrace) -> List[Violation]:
    """DP-01: urgency framing whose claimed VALUE did not move across a reload
    with real elapsed time.

    Three cases, and they are not equally strong. Treating them as one was a
    bug that made this detector accuse honest shops:

    * A COUNTDOWN that shows the same clock after a real delay is fabricated,
      and provably so -- a real countdown must have decreased. CORROBORATED.

    * A SCARCITY COUNT that has not moved is much weaker. A shop that really
      does have two left legitimately still has two left a second later, and
      most shops are not selling something every second. Reporting that at
      0.9 as "fabricated" accuses a truthful seller. INDICATIVE, and worded as
      something a human should check rather than something proven.

    * Urgency language with NO value at all -- "Hurry!", "Limited time offer"
      -- proves nothing and is no longer reported. It used to be: the old
      comparison re-matched the same regex on both loads, so for a phrase
      pattern the two sides were equal by construction and every page saying
      "Hurry" twice produced a 0.9 finding. "In stock: 42 units" -- the honest
      way to state availability -- was reported as a fabricated countdown.

    Deciding what NOT to report is the whole job here. A false positive in
    this tool is a public accusation that a named company is being deceptive.
    """
    violations = []
    for step_name, (first, second) in trace.reload_pairs.items():
        if not first.urgency_phrases_found:
            continue
        first_text = _straight_quotes(first.full_text)
        second_text = _straight_quotes(second.full_text)

        # Each claim is compared with ITSELF across the reload. Joining every
        # value into one string ("00:04:59 2") made the clock unparseable and
        # silently dropped every finding on a page with a timer AND a stock
        # count -- the commonest combination there is.
        clocks, counts = [], []
        for p in first.urgency_phrases_found:
            v1 = _extract_urgent_value(first_text, p)
            if not v1:
                continue
            v2 = _extract_urgent_value(second_text, p)
            (clocks if ":" in v1 else counts).append((p, v1, v2))

        kind, first_value, second_value = "", "", ""
        for p, v1, v2 in clocks:
            s1, s2 = _clock_to_seconds(v1), _clock_to_seconds(v2)
            # An expired timer reading 00:00:00 on both loads is a finished
            # sale, not a clock that refuses to move.
            if s1 is not None and s2 is not None and s1 > 0 and s2 >= s1:
                kind, first_value, second_value = "countdown", v1, v2
                break
        if not kind:
            for p, v1, v2 in counts:
                if v2 and v1 == v2:
                    kind, first_value, second_value = "count", v1, v2
                    break
        if not kind:
            continue

        if kind == "countdown":
            # Do NOT require the two clocks to be byte-identical. A fake timer
            # restarts from its starting value on every load, and the two
            # captures happen at slightly different offsets into the page's
            # life, so a reset timer reads 00:04:58 then 00:04:59 -- close, but
            # not equal, and an equality test missed it. Equality also can't
            # tell "reset" from "frozen".
            #
            # The real question is simpler and timing-proof: a genuine
            # countdown must have gone DOWN over real elapsed time. One that
            # did not has no deadline behind it.
            pass          # established above: it did not go down

        if kind == "countdown":
            tier, confidence = CORROBORATED, 1.0
            explanation = (
                f"Page shows a countdown ({first.urgency_phrases_found}) reading "
                f"'{first_value}', and after a reload with real elapsed time it "
                f"read '{second_value}' -- it did not go down. A countdown that "
                f"does not count down is not measuring a real deadline."
            )
        elif kind == "count":
            tier, confidence = INDICATIVE, 1.0
            explanation = (
                f"Page pairs urgency language ({first.urgency_phrases_found}) with "
                f"a quantity of '{first_value}' that was unchanged after a reload. "
                f"This is consistent with a fabricated scarcity claim, but a shop "
                f"that genuinely has {first_value} in stock would also show this -- "
                f"a human should confirm before treating it as a finding."
            )
        else:
            continue

        violations.append(Violation(
            pattern_code="DP-01", pattern_name=BY_CODE["DP-01"].name,
            step_name=step_name,
            confidence=clamp_confidence(tier, confidence),
            evidence={
                "evidence_tier": tier,
                "claim_kind": kind,
                "urgency_language": first.urgency_phrases_found,
                "first_load_value": first_value,
                "second_load_value_after_delay": second_value,
            },
            layer=1,
            explanation=explanation,
        ))
    return violations


# A countdown reads as a clock; a scarcity claim reads as a bare count. They
# are DIFFERENT strengths of evidence and DP-01 now treats them differently,
# so they are extracted separately.
# Up to four parts (DD:HH:MM:SS), never part of a longer clock: the old
# pattern cut "02:14:33:12" to "02:14:33", which an honest multi-day timer
# shows on both loads 2 s apart, so it was reported as frozen.
_CLOCK_RE = re.compile(r"(?<![:\d])\d{1,3}\s*:\s*\d{2}(?:\s*:\s*\d{2}){0,2}(?![:\d])")
# "10:00 - 18:00" is opening hours, not a countdown.
_TIME_RANGE_AFTER = re.compile(r"^\s*(?:[-–—]|to)\s*\d{1,2}\s*:\s*\d{2}", re.IGNORECASE)
_TIME_RANGE_BEFORE = re.compile(r"\d{1,2}\s*:\s*\d{2}\s*(?:[-–—]|to)\s*$", re.IGNORECASE)
# "04h 22m 18s", "4 hrs 22 mins", "08m 12s" -- how Flipkart, Myntra and
# Amazon write their timers.
_UNIT_CLOCK_RE = re.compile(
    # Seconds REQUIRED (as parseCountdown in extension/src/core.js): an
    # honest "ends in 04h 22m" cannot tick within a 2-second reload, and
    # "02h 15m" is usually a flight time.
    r"\b(?:(\d{1,2})\s*h(?:rs?|ours?)?\s*(\d{1,2})\s*m(?:ins?|inutes?)?\s*(\d{1,2})\s*s(?:ecs?|econds?)?"
    r"|(\d{1,2})\s*m(?:ins?|inutes?)?\s*(\d{1,2})\s*s(?:ecs?|econds?)?)\b", re.IGNORECASE)
# A clock that names a TIME OF DAY is a fixed closing time, not a countdown:
# "Sale ends at 11:59 PM", "Offer ends 23:59 IST". Unchanged across a reload
# is exactly what a closing time should be.
_WALL_CLOCK_AFTER = re.compile(r"^\s*(a\.?m\.?|p\.?m\.?|ist|utc|gmt|hrs\b|o'?clock)", re.IGNORECASE)
# "11:59 tonight" is a closing time; "ends in 00:04:59 tonight" is a timer.
_DAY_WORD_AFTER = re.compile(r"^\s*(tonight|today|tomorrow)\b", re.IGNORECASE)
_IN_BEFORE = re.compile(r"\bin\s*:?\s*$", re.IGNORECASE)
_WALL_CLOCK_BEFORE = re.compile(r"\b(at|until|till|by|before|on)\s*$", re.IGNORECASE)


def _find_clock(span: str) -> str:
    """The first countdown-looking clock in this span, normalised to
    H:MM:SS / MM:SS, or "" when there is none (time-of-day clocks skipped)."""
    found = []
    for m in _CLOCK_RE.finditer(span):
        found.append((m.start(), m.end(), m.group(0).replace(" ", "")))
    for m in _UNIT_CLOCK_RE.finditer(span):
        if m.group(1) is not None:
            h, mi, se = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
            found.append((m.start(), m.end(), f"{h}:{mi:02d}:{se:02d}"))
        else:
            found.append((m.start(), m.end(), f"{int(m.group(4))}:{int(m.group(5)):02d}"))
    for start, end, value in sorted(found):
        if _WALL_CLOCK_AFTER.search(span[end:end + 12]) or _WALL_CLOCK_BEFORE.search(span[:start]):
            continue
        if _TIME_RANGE_AFTER.search(span[end:end + 12]) or _TIME_RANGE_BEFORE.search(span[:start]):
            continue
        if _DAY_WORD_AFTER.search(span[end:end + 12]) and not _IN_BEFORE.search(span[:start]):
            continue
        return value
    return ""
_COUNT_RE = re.compile(r"\b\d{1,6}\b")


def _straight_quotes(text: str) -> str:
    """The urgency patterns were matched on text with curly quotes made
    straight; values must be read from the same text, or "Don’t miss out"
    matches and then yields nothing."""
    return (text or "").replace("\u2019", "'").replace("\u2018", "'")


def _clock_to_seconds(value: str):
    """'00:04:59' -> 299. Returns None if it is not a clock."""
    parts = (value or "").strip().split(":")
    if not 2 <= len(parts) <= 4:
        return None
    if len(parts) == 4:                       # DD:HH:MM:SS
        try:
            d, h, m, sec = (int(x) for x in parts)
        except ValueError:
            return None
        return d * 86400 + h * 3600 + m * 60 + sec
    try:
        numbers = [int(x) for x in parts]
    except ValueError:
        return None
    seconds = 0
    for n in numbers:
        seconds = seconds * 60 + n
    return seconds


# Only these urgency phrases ASSERT A DEADLINE. The distinction matters more
# than it looks: a real flight results page reads
#
#     "Hurry! Only 3 seats left    07:15 DEL   02h 15m   09:30 BOM"
#
# and 07:15 is when the aircraft departs, not a countdown. Looking ahead for a
# clock after ANY urgency phrase turned that departure time into a "countdown",
# and a departure time is identical on every reload -- so every airline seat
# page carrying a seats-left message was reported at CORROBORATED 0.9 for
# "a countdown that does not count down". A clock is only a countdown when the
# words next to it claim a deadline.
#
# "Hurry" is not a deadline either: "Hurry! 07:15 DEL -- Only 3 seats left"
# put a departure time within reach of the word, and it was read as a frozen
# countdown.
_DEADLINE_PATTERNS = (
    "offer ends", "sale ends", "limited time", "ends in", "expires",
    "deal ends", "khatam", "samapt", "खत्म", "समाप्त", "सीमित",
)

# Digits that belong to a PRICE are not a scarcity count. "Rs 7,475 Only 2
# seats left" was yielding the value "2 7" -- the 7 being the first digit of
# the fare -- which is meaningless as evidence and can differ between loads
# purely because the price changed.
_CURRENCY_LEAD = re.compile(r"(?:[₹$€£]|\brs\.?|\binr\b)\s*[\d,]*$", re.IGNORECASE)


def _is_deadline_pattern(pattern: str) -> bool:
    lowered = pattern.lower()
    return any(word in lowered for word in _DEADLINE_PATTERNS)


def _count_in(span: str) -> str:
    """The scarcity count inside this span, ignoring any currency amount.

    Takes the LAST qualifying number, because scarcity phrasing puts the count
    immediately before the depletion word ("only 3 seats left"), while a price
    that leaked into the span sits at the front.
    """
    best = ""
    for m in re.finditer(r"\b(\d{1,4})\b", span):
        before = span[:m.start()]
        if _CURRENCY_LEAD.search(before):
            continue                      # part of a price
        if m.start() > 0 and span[m.start() - 1] == ",":
            continue                      # a comma group: the 475 of 7,475
        best = m.group(1)
    return best


def _clock_after(text: str, m) -> str:
    """A clock on the phrase's line, or alone on the very next line.

    A timer is often its own element: "Offer ends in" / "00:04:59" renders as
    two lines, and reading only the first line missed every such timer. The
    next line is used only when the phrase ends its own line and that line is
    short (the clock and its units, not another sentence)."""
    window = text[m.start():m.end() + 48]
    lines = window.split("\n")
    clock = _find_clock(lines[0])
    if clock:
        return clock
    # The match itself may run onto the next line ("ends in\n0" for a
    # `ends in\s*\d` pattern), so measure from the phrase's own line.
    tail = text[m.start():].split("\n", 3)
    phrase_on_line = m.group(0).split("\n")[0]
    if len(tail) > 1 and not tail[0][len(phrase_on_line):].strip(" :-–"):
        # innerText puts a blank line between block elements
        # (<h3>Offer ends in</h3><div>00:04:59</div>): skip one.
        rest = tail[1:]
        if rest and not rest[0].strip() and len(rest) > 1:
            rest = rest[1:]
        nxt = rest[0].strip() if rest else ""
        if nxt and len(nxt) <= 40:
            return _find_clock(nxt)
    return ""


def _extract_urgent_value(text: str, pattern: str) -> str:
    """The VALUE an urgency claim is making, or "" when it is making none.

    This used to return the matched span itself, which made DP-01's central
    comparison vacuous: for a phrase pattern like `hurry` the span is the
    literal word "hurry" on every load, so first == second was true BY
    CONSTRUCTION and any page saying "Hurry" twice was reported at 0.9 as
    having a fabricated countdown. An honest "Sale ends Sunday. Hurry!" was
    indistinguishable from a fake timer.

    DP-01's premise is "a value that PROVABLY did not change". A claim with no
    value in it cannot support that premise, so it now yields "" and the
    caller emits nothing.

    The window extends a little past the match because the number often sits
    just after the phrase ("Offer ends in: 00:04:59", "Only 2 left").
    """
    # EVERY occurrence, not just the first: a header "Limited time offer"
    # with no value used to hide a frozen timer further down the page.
    for m in re.finditer(pattern, text, re.IGNORECASE):
        # A clock may sit just past the phrase ("Offer ends in: 00:04:59"), so
        # look a little way ahead -- but ONLY when this phrase claims a
        # deadline. See _DEADLINE_PATTERNS: next to a seats-left message, a
        # clock is a departure time.
        if _is_deadline_pattern(pattern):
            # Far enough for "04 hours 22 minutes 18 seconds", not past the line.
            clock = _clock_after(text, m)
            if clock:
                return clock
        # A COUNT, though, must be inside the phrase itself ("only 2 left").
        # Reading ahead for it swept up any number that happened to follow --
        # "Hurry, offer ends 15 August" yielded "15" and a real sale with a
        # real calendar date was reported as static fake scarcity. A date is
        # not a depleting quantity, and the scarcity patterns that matter all
        # bind the number to a depletion word inside the match.
        count = _count_in(m.group(0).split("\n")[0])
        if count:
            return count
    return ""


def _urgency_value_kind(text: str, patterns: List[str]) -> str:
    """"countdown" if any urgency claim carries a clock, else "count"/""."""
    kind = ""
    for pattern in patterns:
        for m in re.finditer(pattern, text, re.IGNORECASE):
            if _is_deadline_pattern(pattern) and _clock_after(text, m):
                return "countdown"
            if _count_in(m.group(0)):
                kind = "count"
    return kind


def detect_reference_pricing(trace: FunnelTrace) -> List[Violation]:
    """
    DPAF SN-RP (Reference Pricing) -- no CCPA-13 equivalent, added from
    cross-referencing Li et al. 2024's 68-type DPAF taxonomy against the
    13 CCPA categories this project targets. A fake inflated "original"
    price makes a real (or non-existent) discount look larger than it is.

    Provable slice only: an implausibly large claimed discount (>70%) is
    flagged for human cross-reference against the item's actual price
    history -- this tool cannot verify the "was" price was ever real
    without historical data, so it flags for review rather than asserting
    fraud outright. That distinction is stated in the evidence, not hidden.
    """
    violations = []
    for state in trace.states:
        # look for a strikethrough/"was" price and a "now" price on the same page
        # Whole words, and the figure must be written as money: "canvas: 2000"
        # or "was 2000 employees" are not reference prices.
        text = state.full_text or ""
        was_matches = list(re.finditer(
            # \b only after the word-ending labels: after "M.R.P." the dot is
            # already a non-word character, so a \b there never matched and
            # the standard Indian "M.R.P. ₹2,499" was never read.
            r"(?:\b(?:was|mrp|original price|list price)\b|\bm\.r\.p\.?)[:\s]*"
            r"(?:[₹$€£]|\brs\.?|\binr\b)\s?([\d,]+(?:\.\d+)?)",
            text, re.IGNORECASE))
        now_price = state.price
        if was_matches and now_price:
            # The reference price that belongs to THIS price: the one written
            # nearest to it. On a page with a recommendations shelf the first
            # "MRP" is often another product's, and comparing it with the
            # main price invented (or hid) a 70%+ discount.
            now_at = [m.start() for m in _MONEY_RE.finditer(text) if parse_money(m.group(0)) == now_price]
            nearest = (min(was_matches, key=lambda w: min(abs(w.start() - p) for p in now_at))
                       if now_at else was_matches[0])
            try:
                was_price = float(nearest.group(1).replace(",", ""))
            except ValueError:
                continue
            if was_price > now_price * 1.0:
                discount_pct = (was_price - now_price) / was_price * 100
                if discount_pct > 70:
                    violations.append(Violation(
                        pattern_code="DPAF-SN-RP", pattern_name="Reference Pricing (beyond CCPA-13)",
                        step_name=state.step_name,
                        confidence=clamp_confidence(INDICATIVE, 0.5),
                        evidence={"evidence_tier": INDICATIVE, "claimed_was_price": was_price, "claimed_now_price": now_price,
                                  "claimed_discount_pct": round(discount_pct, 1)},
                        layer=1,
                        explanation=(f"Claimed discount of {discount_pct:.0f}% "
                                     f"({format_money(was_price, state.price_currency)} -> "
                                     f"{format_money(now_price, state.price_currency)}) is "
                                     f"implausibly large -- flagged for human "
                                     f"cross-reference against real price history, not asserted as fraud."),
                    ))
    return violations


def detect_immortal_account(trace: FunnelTrace) -> List[Violation]:
    """
    DPAF OB-IA (Immortal Accounts) -- no CCPA-13 equivalent. A site that
    offers account creation/settings but no visible account-deletion path
    on the same page is a documented dark pattern: easy to opt in,
    deliberately hard or impossible to opt out.

    This is an ABSENCE check, not a presence check -- only fires on pages
    that look like an account/settings page in the first place (contains
    "account" or "settings" in the page text), so it doesn't fire on every
    unrelated page that simply lacks a delete-account link.
    """
    violations = []
    delete_terms = ["delete account", "close account", "delete my account", "remove account"]
    settings_indicators = ["account settings", "my account", "profile settings"]
    for state in trace.states:
        low = state.full_text.lower()
        looks_like_account_page = any(term in low for term in settings_indicators)
        has_delete_option = any(term in low for term in delete_terms)
        if looks_like_account_page and not has_delete_option:
            violations.append(Violation(
                pattern_code="DPAF-OB-IA", pattern_name="Immortal Accounts (beyond CCPA-13)",
                step_name=state.step_name,
                confidence=clamp_confidence(INDICATIVE, 0.4),
                evidence={"evidence_tier": INDICATIVE,
                          "page_type": "account/settings", "delete_option_found": False},
                layer=1,
                explanation=("Page presents as an account/settings page but no account-deletion "
                              "link was found in the visible text -- possible Immortal Account "
                              "pattern (easy to opt in, no visible way to opt out)."),
            ))
    return violations


def detect_price_comparison_prevention(trace: FunnelTrace) -> List[Violation]:
    """
    DPAF OB-PC (Price Comparison Prevention) -- no CCPA-13 equivalent.
    Some sites disable text selection (CSS user-select:none, or a
    contextmenu-blocking script) specifically over the price/product-name
    element, making it harder for a shopper to copy the name into a
    search engine to compare prices elsewhere.
    """
    violations = []
    for state in trace.states:
        html = (state.raw_html or "").lower()
        # The old test was "user-select: none" anywhere AND "user-select"
        # anywhere -- always true together, so every page that styles a
        # button or a toggle as unselectable (very common) was reported. Only
        # a block that targets the PRICE or PRODUCT NAME, or a page-wide
        # right-click block, is what this pattern describes.
        targets_price = re.search(
            r"(?:class|id)\s*=\s*[\"'][^\"']*(?:price|product[-_ ]?(?:name|title))[^\"']*[\"'][^>]*"
            r"style\s*=\s*[\"'][^\"']*user-select\s*:\s*none"
            r"|\.(?:[\w-]*price[\w-]*|product[-_]?(?:name|title))[^{]*\{[^}]*user-select\s*:\s*none", html)
        blocks_context_menu = re.search(
            r"<body[^>]*oncontextmenu\s*=\s*[\"']\s*return\s+false"
            r"|document\.oncontextmenu\s*=|window\.oncontextmenu\s*=|addeventlistener\(\s*[\"']contextmenu[\"']"
            # function(e){ e.preventDefault(); } and e => e.preventDefault():
            # the handler's own "(e)" ended the old [^)]* before the call.
            # Lower case throughout: `html` is lowered, so the old
            # "addEventListener" here could never match anything.
            r"[\s\S]{0,160}?(?:preventdefault\s*\(|return\s+false)", html)
        if targets_price or blocks_context_menu:
            violations.append(Violation(
                pattern_code="DPAF-OB-PC", pattern_name="Price Comparison Prevention (beyond CCPA-13)",
                step_name=state.step_name,
                confidence=clamp_confidence(INDICATIVE, 0.35),
                evidence={"evidence_tier": INDICATIVE, "css_or_js_blocking_selection": True},
                layer=1,
                explanation=("Page CSS/JS disables text selection or right-click, which can "
                              "prevent a shopper from copying the product name/price to "
                              "compare prices on another site."),
            ))
    return violations


def price_promises(current) -> list:
    """[(control, claimed price)] -- the buttons and links on this page that
    promise ONE checkable price for the next page. Shared with the coverage
    table, so "DP-07 was checked" means exactly what the detector checked."""
    controls = list(getattr(current, "buttons", None) or []) + [
        SimpleNamespace(text=getattr(link, "text", "") or "") for link in (getattr(current, "links", None) or [])]
    promises = []
    for btn in controls:
        text = getattr(btn, "text", "") or ""
        # "Save ₹500 on orders above ₹4,999" promises a discount on a
        # condition, not a price; comparing ₹500 with the next page's
        # price was a false accusation.
        if re.search(r"\b(save|off|cashback|discount|above|over|min(imum)?|upto|up to|from)\b",
                     text, re.IGNORECASE):
            continue
        # An add-on's own price ("Add 2-year warranty ₹49"), an EMI or a
        # price lock is not a promise about the NEXT page's price: the
        # crawler followed "Add to cart", not the warranty button.
        # ...nor is a coupon, wallet or reward amount ("Apply ₹50 coupon").
        if BENEFIT_RE.search(text) or re.search(r"\b(voucher|redeem|earn|bonus|gift\s*card)\b", text, re.IGNORECASE):
            continue
        if PAID_ADDON_RE.search(text) or EMI_RE.search(text) or re.search(
                r"\b(lock|freeze|hold)\s+(the\s+|this\s+)?(price|fare)\b", text, re.IGNORECASE):
            continue
        claimed_prices = re.findall(
            r"(?:[₹$€£]|\brs\.?|\binr\b)\s?([\d,]+(?:\.\d+)?)", text, re.IGNORECASE)
        if len(claimed_prices) != 1:
            continue      # no price, or several: not one checkable promise
        try:
            claimed = float(claimed_prices[0].replace(",", ""))
        except ValueError:
            continue
        # ₹0 promises nothing, and a header mini-cart readout ("0 item(s)
        # - $0.00", "Cart ₹299") states what is in the basket, not what the
        # next page will charge -- unless it is itself a buy button.
        if claimed <= 0:
            continue
        if (re.search(r"\b\d+\s*items?(?:\(s\))?\b|\b(?:my\s+|view\s+|shopping\s+)?(?:cart|bag|basket)\b", text, re.IGNORECASE)
                and not re.search(r"\b(book|buy|pay|order)\b", text, re.IGNORECASE)):
            continue
        promises.append((btn, claimed))
    return promises


def bait_and_switch_checkable(trace) -> bool:
    """Could detect_bait_and_switch test anything here: a step with ONE
    distinct promised price, followed by a page that states a price?"""
    states = list(getattr(trace, "states", []) or [])
    for current, nxt in zip(states, states[1:]):
        promises = price_promises(current)
        if len({c for _, c in promises}) == 1 and getattr(nxt, "price", None) is not None:
            return True
    return False


def detect_bait_and_switch(trace: FunnelTrace) -> List[Violation]:
    """
    DP-07 Bait and Switch -- the first working detector for this category
    (see TAXONOMY_CROSSWALK.md: this was previously defined in taxonomy.py
    but had zero implementation). Built directly from the CCI's own
    description of its MakeMyTrip/Goibibo inquiry: "false discounting and
    misleading price representations" -- a specific price/product promised
    by a step's own link/button text that does not match what the next
    page actually shows.

    Provable slice only: this requires the button/link text to make a
    SPECIFIC, checkable claim (a price or a named product), not a vague
    promise. A generic "Continue" link making no specific claim cannot be
    bait-and-switched by this definition, and isn't flagged.
    """
    violations = []
    for i in range(len(trace.states) - 1):
        current, nxt = trace.states[i], trace.states[i + 1]
        promises = price_promises(current)
        # The crawler does not record WHICH control it followed. On a results
        # page with three fares ("Book ₹4,199", "Book ₹4,599", "Book ₹5,050"),
        # following the ₹4,599 one and landing on ₹4,599 reported the OTHER
        # two as bait and switch. Only a step with a single priced promise
        # says which promise the next page must keep.
        if len({claimed for _, claimed in promises}) != 1:
            continue
        for btn, claimed in promises[:1]:
            # A "$49" button and a ₹ page price are not the same promise.
            if not _same_currency(money_symbol(btn.text or ""), nxt.price_currency):
                continue
            if nxt.price is not None and abs(nxt.price - claimed) > max(claimed * 0.02, 1):
                violations.append(Violation(
                    pattern_code="DP-07", pattern_name=BY_CODE["DP-07"].name,
                    step_name=f"{current.step_name} -> {nxt.step_name}",
                    confidence=clamp_confidence(CORROBORATED, 0.7),
                    evidence={
                        "evidence_tier": CORROBORATED,
                        "button_text": btn.text, "claimed_price": claimed,
                        "actual_price_on_next_page": nxt.price,
                    },
                    layer=1,
                    explanation=(f"Link/button '{btn.text}' specifically promised "
                                 f"{format_money(claimed, nxt.price_currency)}, but the resulting "
                                 f"page '{nxt.step_name}' shows "
                                 f"{format_money(nxt.price, nxt.price_currency)} -- "
                                 f"the promised outcome does not match what was delivered."),
                ))
    return violations


def run_layer1(trace: FunnelTrace) -> List[Violation]:
    violations = []
    violations += detect_drip_pricing(trace)
    violations += detect_basket_sneaking_and_prechecked(trace)
    violations += detect_fake_urgency(trace)
    # "Beyond CCPA-13" additions from cross-referencing Li et al. 2024's
    # 68-type DPAF taxonomy (arXiv:2412.09147). Tagged DPAF-* rather than
    # DP-* so they're clearly distinguished from the core 13 legally-defined
    # categories in any report -- informative extras, not CCPA compliance flags.
    violations += detect_reference_pricing(trace)
    violations += detect_immortal_account(trace)
    violations += detect_price_comparison_prevention(trace)
    violations += detect_bait_and_switch(trace)
    from .dedupe import dedupe_across_steps
    return dedupe_across_steps(violations)
