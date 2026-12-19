"""Decide whether something is worth a push, and how loudly.

Tiers map straight onto ntfy priorities.

For a deal post (a channel message or feed entry) the priority follows the discount, and each
rung also needs real money saved, because percent-off alone is cheap talk: on real channels a
₹79 cleaning kit with a ₹999 "MRP" is posted as "92% off" every day.

* URGENT (5) - 95% off or more saving ₹2,000 or more; 90% off or more saving ₹20,000 or more;
               a keyword trap; "price error" wording.
* HIGH (4)   - 90% off or more saving ₹1,000 or more, or at a give-away price (₹10 or less).
* NORMAL (3) - 80% off or more saving ₹2,000 or more; also any deal whose link could not be
               tied to a known store.

A verdict is held at HIGH when the reading itself is unsure: the prices are not labelled, a
second amount stands beside the MRP, the price needs a qualifying purchase, or the post hints
that the deal may be over.

For a product read from a store page the signals are stronger: it appeared under its category
page's price floor, it hit your target, it tripped a trap, it fell far below the price this
monitor has been seeing for it, or it is new on a floor page at a huge discount to its list price.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from itertools import islice
from typing import List, Optional, Sequence

from .config import Settings, Trap
from .db import PriceInfo
from .textparse import (SOFT, ParsedText, _line_bounds, fmt_inr, naming_list, naming_words, parse_text, price_near,
                        states_condition)

TIER_URGENT, TIER_HIGH, TIER_NORMAL = 5, 4, 3
TIER_NAMES = {TIER_URGENT: "urgent", TIER_HIGH: "high", TIER_NORMAL: "normal"}
# A list price of at least this many times a page's floor, and at least this many rupees, is not
# what an ordinary accessory carries: at such a price the word test for accessories is set aside.
STRONG_MRP_RATIO = 5
STRONG_MRP_MIN = 10_000.0

# A trap for "nothing phone" must not fire on "Back cover for Nothing Phone" or "Nothing Phone 3a case".
_ACCESSORY_WORDS = (
    r"(?:cases?|covers?|tempered|screen\s*(?:guard|glass|protector)|protectors?|guard|skins?|cables?|chargers?"
    r"|adapters?|adaptors?|straps?|holders?|stands?|pouch(?:es)?|sleeves?|bumpers?|stickers?|lens|back\s*panel"
    r"|controllers?|dualsense|remote|docks?|hubs?|keyboards?|mouse|pencil|stylus|games?|spares?|replacement|parts?"
    r"|power\s*banks?|magsafe|folio|tripods?|airtags?|wallets?|lanyards?|dummy|toys?)"
)
_ACCESSORY = re.compile(r"\b" + _ACCESSORY_WORDS + r"\b", re.I)
_ACCESSORY_FOR = re.compile(r"\b" + _ACCESSORY_WORDS + r"\b[^,|()]{0,30}\bfor\b", re.I)  # "Back Cover Case for iPhone"
# "Spigen case iPhone 16": the accessory noun stands right before the name, nothing in between.
_ACCESSORY_ADJACENT = re.compile(r"\b" + _ACCESSORY_WORDS + r"\s+(?:(?:apple|samsung|oneplus|nothing|cmf)\s+)?$", re.I)
# "... for iPhone 16", "compatible with iPhone, iPad & AirPods", "(works with iPhone)": the keyword
# is what the thing fits. The names may be a list; a price mark or a sentence end closes it.
_LINKED = re.compile(
    r"\b(?P<link>for|compatible(?:\s+(?:with|for))?|works?\s+with|made\s+for|designed\s+for|fits|suitable\s+for"
    r"|supports?)\b[^@₹:;!?\n]{0,110}$",
    re.I,
)
_FOR_WHAT = re.compile(r"\b(?:for|compatible|works?\s+with|fits|suitable)\b", re.I)
# A line about getting hold of the product some other way than buying it at that price.
_NOT_ITS_PRICE = re.compile(
    r"\bpre[\s\-]?(?:reserve|book(?:ing)?)\b|\bwin\b|\blucky\s+draw\b|\bgiveaway\b|\bcontest\b"
    r"|\bspin\s+(?:and|&|to)\s+win\b|\bchance\s+to\s+win\b",
    re.I,
)
# Makers of cases, chargers and cables name their products after the device: "OtterBox React Apple
# iPhone 14 PRO Stardust Clear" has no accessory noun in it at all.
_ACCESSORY_MAKERS = re.compile(
    r"\b(?:otterbox|spigen|esr|ringke|caseology|uag|urban\s+armor|nillkin|supcase|zagg|belkin|anker|baseus|ugreen"
    r"|portronics|ambrane|stuffcool|dbrand|pitaka|torras|benks|raegr|kapaver|tarkan|incipio|speck|casetify|urbn"
    r"|wecool|dailyobjects|macmerise)\b",
    re.I,
)
_DEVICE_BRAND = re.compile(
    r"\b(?:apple|samsung|oneplus|nothing|cmf(?:\s+by\s+nothing)?|google|xiaomi|redmi|realme|vivo|oppo|motorola|sony"
    r"|microsoft|nintendo|asus|hp|dell|lenovo|acer)\s*$",
    re.I,
)
_PHRASE_END = re.compile(r"[^\w\s+'&.]|\.\s")  # punctuation, symbols and emoji end a phrase; "v2.0" does not
# "... with free case", "charger not included": the accessory word is a side note, the product is the real thing.
# "iPhone 16 plus a free case": what comes with it. Not the "Plus" of a model's name ("iPhone 15
# Plus Case", "Galaxy S24 Plus Cover", "Note 13 Pro Plus"), which only names the phone the case fits.
_SIDE_NOTE = re.compile(
    r"\b(?:with|without|free|includes?|including|in\s*box|inbox)\b|(?<!\d)(?<!\d\s)(?<!pro\s)\bplus\b|[+&]", re.I)
_NOT_PART = re.compile(r"^[^,|]{0,12}\b(?:not\s+included|sold\s+separately|not\s+in\s*(?:the\s+)?box|excluded)\b", re.I)
_NOT_NEW = re.compile(
    r"\b(?:refurbished|renewed|pre-?owned|second\s*hand|open\s*box|unboxed|rental|rent)\b|\(\s*used\s*\)", re.I
)
_USED_BEFORE = re.compile(r"\bused\s+(?:(?:apple|samsung|oneplus|nothing)\s+)?$", re.I)  # "Used iPhone 13"
_PRICE_MARK = re.compile(r"@|₹|\brs\b|\bmrp\b|\b(?:at|for)\s+(?:just|only)\b", re.I)
# For whole product titles on a store listing (long, spec-heavy: "... Backlit Keyboard, 1.7 kg"):
# only the first words name the product, so only they are checked for accessory nouns.
_REFURB = re.compile(r"\b(?:refurbished|renewed|pre-?owned|second\s*hand|open\s*box|unboxed)\b|\(used\)", re.I)
_MADE_FOR = re.compile(
    r"\b(?:(?<!sync )compatible\s+(?:with|for)|designed\s+for|suitable\s+for|replacement\s+for)\b", re.I
)


@dataclass
class Verdict:
    tier: int
    reason: str
    price: Optional[float] = None
    mrp: Optional[float] = None
    discount: float = 0.0
    needs_trusted_link: bool = False  # only valid if the post links to a known store
    label: str = ""  # shown first in the notification title: "Price error?", "Trap hit", ...
    flags: List[str] = field(default_factory=list)  # warnings about where the link goes
    notes: List[str] = field(default_factory=list)  # other things worth knowing before acting
    max_tier: int = TIER_URGENT  # no later upgrade (a deal trending across channels) may pass this
    was: Optional[float] = None  # the price this monitor saw before, when that is what it is compared with
    key: str = ""  # what makes this deal the same deal elsewhere, when its link does not (a coupon code)
    needs_store_link: bool = False  # only worth a push when a link really leads into a shop
    stock_checked: bool = False  # already looked at on the store's own page (sold out? still at that price?)
    product_name: str = ""  # what the store's own page calls the product, when it was looked at

    @property
    def headline(self) -> str:
        bits: List[str] = []
        if self.discount >= 1:
            shown = self.discount if self.discount >= 100 else min(self.discount, 99.0)  # 99.7% is not "100% off"
            bits.append(f"{shown:.0f}% off")
        if self.price is not None:
            compared = f" (MRP {fmt_inr(self.mrp)})" if self.mrp else f" (was {fmt_inr(self.was)})" if self.was else ""
            bits.append(fmt_inr(self.price) + compared)
        numbers = " · ".join(bits)
        if self.label:
            return f"{self.label}: {numbers}" if numbers else self.label
        return numbers or "Deal alert"


def is_accessory(text: str, keyword_start: int, keyword_end: Optional[int] = None) -> bool:
    """True when the keyword is not the thing on sale: an accessory for it, something that merely
    works with it, or a used / refurbished unit. ``text`` is one post or one product title."""
    keyword_end = keyword_start if keyword_end is None else keyword_end
    seg_start = text.rfind("\n", 0, keyword_start) + 1
    seg_end = text.find("\n", keyword_start)
    seg_end = len(text) if seg_end == -1 else seg_end
    before = text[seg_start:keyword_start]
    if _NOT_NEW.search(text[seg_start:seg_end]) or _USED_BEFORE.search(before):
        return True
    if _ACCESSORY_ADJACENT.search(before) or _ACCESSORY_MAKERS.search(before):
        return True
    # "Stylus Pen For Ipad ..., Compatible With Apple Ipad 6Th-9Th Gen/Ipad Pro/Ipad Air" rang as an iPad
    # at ₹699 on 28 Nov 2026: once the line has named an accessory for the device, every later mention
    # of the device is that accessory's list of what it fits.
    if _ACCESSORY_FOR.search(before):
        return True
    # "Charger for iPhone, iPad & AirPods", "Stand compatible with iPhone, iPad": everything the
    # link word introduces, up to the next price or sentence end, is what the thing fits.
    # "Lowest price ever for iPhone 16" is still the phone: nothing is named before its "for".
    linked = _LINKED.search(before)
    if linked:
        lead = before[:linked.start()]
        if linked.group("link").lower() != "for" or naming_words(lead) >= 1 or _ACCESSORY.search(lead):
            return True
    # "<Maker> <Model> Apple iPhone 14 PRO <colour>": two capitalised names run straight into the
    # device's own brand. (Only then: "Haldiram's Nagpur Gulab Jamun" is the sweet itself.)
    phrase = _PHRASE_END.split(before)[-1]
    brand = _DEVICE_BRAND.search(phrase)
    if brand and sum(1 for word in naming_list(phrase[:brand.start()]) if word[0].isupper()) >= 2:
        return True
    # "Mobile Tripod Stand | iPhone & Android | ...": named in a later part of a line whose opening
    # part names another product, with no price of its own, it only says what that product fits.
    if text[seg_start:seg_start + 1] == SOFT and not _PRICE_MARK.search(text[seg_start:seg_end]):
        line_start = seg_start
        while line_start > 0 and text[line_start:line_start + 1] == SOFT:
            line_start = text.rfind("\n", 0, line_start - 1) + 1
        opening = text[line_start:text.find("\n", line_start)]
        if naming_words(opening) >= 2 and (_ACCESSORY.search(opening) or len(text[seg_start:seg_end].split()) <= 4):
            return True
    # "iPhone 15 case @ ₹99": an accessory word right after the name, before any price. What comes
    # after a "for" is what the product itself is for ("Cleaning Kit for Keyboard, AirPods").
    after = _PRICE_MARK.split(text[keyword_end:seg_end][:60], 1)[0]
    after = _FOR_WHAT.split(after, 1)[0]
    hit = _ACCESSORY.search(after)
    if not hit:
        return False
    # The name itself is kept in front, so that "Plus" right after its model number reads as the name.
    name = text[keyword_start:keyword_end]
    between = name + after[:hit.start()]
    side_note = any(match.start() >= len(name) for match in _SIDE_NOTE.finditer(between))
    return not side_note and not _NOT_PART.match(after[hit.end():])


def _mentions(parsed: ParsedText, traps: Sequence[Trap], in_post: bool):
    """Every place a trap's product is named as the thing on sale: (trap, position)."""
    for trap in traps:
        for match in islice(trap.pattern.finditer(parsed.text), 200):  # a wall of repeats is not worth more time
            # A trap set on a power bank or a charger is about that thing itself: the accessory
            # tests are for traps on the devices such things are named after.
            if not _ACCESSORY.fullmatch(match.group(0).strip()) and is_accessory(parsed.text, match.start(), match.end()):
                continue
            start, end = _line_bounds(parsed.text, match.start())
            if is_cable(parsed.text[start:end]):
                continue  # "Type C to Type C cable ... iPhone" was a trap hit at max priority on 25 Nov 2026
            if in_post and _NOT_ITS_PRICE.search(parsed.text[start:end]):
                continue
            yield trap, match.start()


def match_trap(parsed: ParsedText, traps: Sequence[Trap], price: Optional[float] = None):
    """First trap whose keyword appears (not as an accessory) at or under its price limit.

    For a post, the price must be the one written for that product: see ``price_near``. A price
    somewhere else in the post is never borrowed, and a line that is about reserving, winning or
    being gifted the product does not state its price.
    """
    for trap, position in _mentions(parsed, traps, in_post=price is None):
        found = price if price is not None else price_near(parsed, position)
        if found is not None and found <= trap.max_price:
            return trap, found
    return None


# Phone cases, covers and screen guards: never wanted, however deep the drop (the owner, 20 Nov
# 2026, after "Samsung Galaxy S23 FE Clear Gadget Phone Case" at 81% under its usual price). A
# phone sold with a free case, or earbuds in their charging case, are not one.
_PHONES = (r"(?:iphone|galaxy|redmi|oneplus|one\s+plus|pixel|vivo|oppo|realme|poco|motorola|moto|iqoo|nord|nothing\s+phone"
           r"|cmf\s+phone|infinix|tecno|lava|honor|xiaomi|mi\s+\d|samsung\s+[ams]\d)")
_PHONE_CASE = re.compile(
    r"\b(?:phone|mobile|back|flip|bumper|silicone|silicon|clear|transparent|protective|rugged|armou?r|shockproof|hybrid"
    r"|leather\s+wallet|wallet)\s+(?:case|cover)s?\b"
    r"|\b(?:case|cover|pouch|sleeve|skin)s?\s+(?:(?:for|compatible\s+with)\s+)?(?:the\s+)?(?:apple\s+|samsung\s+)?" + _PHONES +
    r"|\b" + _PHONES + r"\b[^\n|,]{0,40}?(?<!free\s)(?<!with\s)(?<!charging\s)(?<!\+\s)\b(?:case|cover|bumper|pouch)s?\b"
    r"|\bscreen\s*(?:guard|protector)s?\b|\btempered\s+glass\b|\bcamera\s+lens\s+protector\b"
    # Smartwatch cases: "Fire-Boltt Phoenix Pro SNAP3D Case" at ₹41 rang at high priority on 27 Nov 2026.
    r"|\b(?:fire-?boltt|noise|colorfit|amazfit|apple\s+watch|galaxy\s+watch|smart\s?watch|watch)\b[^\n|,]{0,40}?"
    r"(?<!free\s)(?<!with\s)(?<!charging\s)\b(?:case|cover|bumper)s?\b",
    re.I)


def is_phone_case(text: str) -> bool:
    return bool(_PHONE_CASE.search(text))


# Printer ink and toner: the owner wants none of it ("HP 36A Black Original Laserjet Toner Cartridge",
# 82% below its "usual" price, rang at max priority on 23 Nov 2026). A printer is still a printer,
# even one named for its ink tank ("HP Smart Tank 580 ... Ink Tank Printer").
_INK = re.compile(
    r"\b(?:ink|toner)\s*(?:cartridges?|bottles?|refills?|kits?|powder|carts?)\b|\btoners?\b|\bdrum\s+units?\b"
    r"|\bcartridges?\b[^\n]{0,40}\b(?:ink|laserjet|deskjet|inkjet|officejet|pixma|ecotank|black|tri-?colou?r)\b"
    r"|\b(?:ink|inkjet|laserjet)\b[^\n]{0,40}\bcartridges?\b", re.I)
_A_PRINTER = re.compile(r"\bprinters?\b(?![^\n]{0,3}\b(?:ink|toner|cartridge))", re.I)
_FOR_PRINTERS = re.compile(r"\b(?:for|compatible\s+(?:with|for)|fits?|works?\s+with)\b[^\n]{0,40}\bprinters?\b", re.I)


def is_printer_ink(text: str) -> bool:
    if not _INK.search(text):
        return False
    printer = _A_PRINTER.search(text) and not _FOR_PRINTERS.search(text)
    return not (printer and not re.search(r"\bcartridges?\b|\btoners?\b|\bbottles?\b|\brefills?\b", text, re.I))


# Cables of any kind, and the things made for them (protectors, organisers): the owner wants none
# unless free ("Type C to Type C" cables at 71% and 95% off rang at max priority on 24-25 Nov 2026).
# A charger, an extension board or earphones that come with a cable are not cables.
# The same for the gear that goes with cables: USB hubs, adapters and converters, card readers,
# dongles and chargers ("boAt Type C Swift Lynk 3 in 1 USB Hub" at ₹299, 28 Nov 2026: "a USB cable,
# again", said the owner).
_CABLE = re.compile(r"\b(?:cables?|cords?|(?:usb|usb[- ]?c|type[- ]?c|multiport|\d[- ]in[- ]1)\s+hubs?|otg"
                    r"|card\s+readers?|dongles?|converters?|adapt[eo]rs?|chargers?|charging\s+(?:bricks?|blocks?|heads?))\b",
                    re.I)
_CABLE_OF_ANOTHER = re.compile(r"\b(?:with|without|w/o|includes?|including|built[- ]in|detachable)\b[^\n,|]{0,30}$",
                               re.I)
_CABLE_NOT_IN = re.compile(r"^\s*[()]?\s*(?:not\s+included|sold\s+separately|free\b|included|in\s+(?:the\s+)?box"
                           r"|length|knit|cross[- ]?over|machine|pulley)", re.I)
_CORD_SET = re.compile(r"^\s*sets?\b", re.I)  # "Cotton Cord Set": a co-ord set, clothing
# What lists a cable among its parts or features ("Wired Gaming Mouse | ... | 1.5M Paracord Cable",
# "Earphones with in-Line Mic for Clear Calling,1.2M Cable", "Laptop Backpack - Navy | ... | USB Cable
# holder Pocket"): the product named first, then a break, then the cable. "Laptop Charging Cable" or
# "Printer 1.5M Cable" has no break: a cable.
_COMES_WITH_A_CABLE = re.compile(
    r"\b(?:ear(?:phones?|buds?|pods)|head(?:phones?|sets?)|neckbands?|airdopes|rockerz|bassheads|mouse|mice"
    r"|keyboards?|speakers?|soundbars?|chargers?|adapt[eo]rs?|power\s*banks?|hubs?|docks?|docking\s+stations?"
    r"|webcams?|microphones?|controllers?|gamepads?|backpacks?|bags?|stands?|holders?|lamps?|lights?|fans?"
    r"|routers?|cameras?|printers?|scanners?|monitors?|laptops?|tablets?|i?phones?|smartphones?|mobiles?|ipads?"
    r"|macbooks?|smart\s?watch(?:es)?|watch(?:es)?|trimmers?|shavers?|dryers?|irons?|kettles?|boards?|strips?"
    r"|drives?|consoles?|projectors?|desks?|cabinets?|massagers?)\b"
    r"[^\n]*?(?:[,|;(•–—+&]|\s-\s|\b(?:with|and|plus)\b)", re.I)
CABLE_FREE_PRICE = 1.0  # a cable at this price or less ("free") still counts


def is_cable(text: str) -> bool:
    """A cable (or a cable protector or organiser) is what is on sale, not a part of something else."""
    text = text.replace("\n" + SOFT, " | ")  # the parser's line break for a " | " separator
    for match in _CABLE.finditer(text):
        before = text[text.rfind("\n", 0, match.start()) + 1:match.start()]
        if _CABLE_OF_ANOTHER.search(before[-40:]) or _COMES_WITH_A_CABLE.search(before):
            continue
        after = text[match.end():match.end() + 25]
        if _CABLE_NOT_IN.match(after) or (match.group().lower().startswith("cord") and _CORD_SET.match(after)):
            continue
        return True
    return False


def _cable_unless_free(verdict: Optional[Verdict], text: str, parsed: Optional[ParsedText] = None) -> Optional[Verdict]:
    if verdict is None or verdict.label == "Trap hit":  # a trap's product is never read off a cable's line
        return verdict
    if verdict.price is not None and verdict.price <= CABLE_FREE_PRICE:
        return verdict
    return None if is_cable(_deal_part(parsed, verdict.price) if parsed else text) else verdict


def _deal_part(parsed: ParsedText, price: Optional[float]) -> str:
    """What names the product ``price`` is for. In a post that lists several deals ("1. Type C cable
    ₹49 / 2. boAt Airdopes ₹399"), the lines from just after the previous price to this one's; in a
    post about one deal, all of it."""
    prices = [amount for amount in parsed.amounts if amount.kind in ("sell", "plain")]
    if price is None or len({amount.seg for amount in prices}) < 2:
        return parsed.text
    mine = next((amount for amount in prices if abs(amount.value - price) < 0.5), None)
    if mine is None:
        return parsed.text
    earlier = [amount.end for amount in prices if amount.seg < mine.seg]
    start = parsed.text.find("\n", max(earlier)) + 1 if earlier else 0
    end = parsed.text.find("\n", mine.end)
    return parsed.text[start:end if end >= 0 else len(parsed.text)]


# LEGO: the owner wants none ("LEGO Speed Champions Dodge Challenger SRT Hellcat", ₹319 on the price
# tracker, rang at max priority day after day, 21-25 Nov 2026).
_LEGO = re.compile(r"\blego\b", re.I)


def is_unwanted(text: str) -> bool:
    """Things the owner never wants pushed, whatever their price: phone cases, printer ink, LEGO."""
    return is_phone_case(text) or is_printer_ink(text) or bool(_LEGO.search(text))


# Memberships, subscriptions, TV packs and restaurant deals are services, not loots on something to
# buy. Pushed at high priority on 21 Nov 2026: "Free Loot : Get Free 1 Month Amazon Prime Membership"
# as "₹2" (the owner wants none of these), "TataPlay Jingalala Saturdays: Hindi TV shows" at ₹1
# twice, and "Swiggy Dineout Deals for ₹1" (a table at a restaurant).
_SERVICE = re.compile(
    r"\bprime\s+(?:membership|subscription|lite|trial)s?\b"
    r"|\b(?:membership|subscription)s?\b[^\n]{0,40}?(?:\b\d+\s*(?:months?|days?|years?|yrs?)\b|\bfree\b|\btrial\b|@|₹|\brs\b)"
    r"|(?:\b\d+\s*(?:months?|days?|years?)\b|\bfree\b|\btrial\b)[^\n]{0,40}?\b(?:membership|subscription)s?\b"
    r"|\b(?:netflix|jio\s?hotstar|hotstar|spotify|youtube\s+premium|zee5|sony\s?liv|times\s+prime|gaana|wynk"
    r"|apple\s+(?:music|tv\+?)|prime\s+video)\b[^\n]{0,40}?\b(?:premium|plan|membership|subscription|free|months?)\b"
    r"|\b(?:tata\s?play|tata\s?sky|dish\s?tv|d2h|sun\s+direct|airtel\s+(?:dth|digital\s+tv|xstream))\b"
    r"|\bdine\s?out\b|\btable\s+booking\b"
    r"|\bstay\s?cations?\b|\bholiday\s+packages?\b|\b(?:hotel|resort)\s+stays?\b"  # "Dinner & Staycation", 22 Nov 2026
    # "MediBuddy Maha Loot : Flat ... ₹749 (MRP ₹5,900)", three channels on 28 Nov 2026: a health checkup.
    r"|\bmedibuddy\b|\b(?:full\s+)?body\s+check-?ups?\b|\bhealth\s+check-?ups?\b|\blab\s+tests?\b"
    r"|\bdoctor\s+consultations?\b",
    re.I)
# "Echo Dot @ ₹2,499 with free 6 months of Amazon Music subscription": a product that comes with a
# service is still a product.
_BUNDLED = re.compile(r"(?:\bwith\b|\+|\bplus\b|\bincludes?\b|\bincluding\b|\bbundled?\b|\balong\b|\bcomes\b)"
                      r"[^\n]{0,25}$", re.I)


def is_service_offer(text: str) -> bool:
    """A membership, subscription, TV pack or restaurant deal offered on its own (see _SERVICE)."""
    return any(not _BUNDLED.search(text[max(0, match.start() - 30):match.start()])
               for match in _SERVICE.finditer(text))


# Payment apps sell vouchers, tickets, recharges and memberships, never a product at a loot price
# ("Paytm offer Exclusive : Get ...", ₹10 against "₹999", rang at high priority on 21 Nov 2026).
PAYMENT_APPS = ("paytm.com", "paytm.me", "phonepe.com", "mobikwik.com", "pay.google.com")


def is_payment_app(host: str) -> bool:
    return any(host == app or host.endswith("." + app) for app in PAYMENT_APPS)


def _payment_only(hosts: Sequence[str]) -> bool:
    """Every link that could lead into a shop goes to a payment app."""
    shops = set(_shop_hosts(hosts)) | {host for host in hosts if is_payment_app(host)}
    return bool(shops) and all(is_payment_app(host) for host in shops)


# Muted by the owner: DigiHaat (21 Nov 2026), an ONDC shopping app whose "loots" are ₹18 snack bars,
# ₹39 choconuts and ₹50 makhana packs, several a day from several channels; and sarees (asked on 20 Nov
# 2026; "Kanjivaram silk sarees" still came on 23 Nov). A post about them counts only with a huge
# discount on a stated list price (HIGH_DISCOUNT or more off, saving MIN_SAVING or more), or a trap hit,
# from whichever channel, the owner's own included.
_MUTED = re.compile(r"\bdigi\s?-?h+aa?t\b|\bsarees?\b|\bsaris?\b", re.I)


def _unmuted(verdict: Optional[Verdict], text: str, settings: Settings) -> Optional[Verdict]:
    if verdict is None or not _MUTED.search(text) or verdict.label == "Trap hit":
        return verdict
    discount, price, mrp = verdict.discount, verdict.price, verdict.mrp
    if price is None or discount < settings.high_discount:
        return None
    saving = mrp - price if mrp else price * min(discount, 99.5) / (100.0 - min(discount, 99.5))
    return verdict if saving >= settings.min_saving else None


def evaluate_text(text: str, settings: Settings, links: Sequence[str] = (),
                  loot_channel: bool = False) -> Optional[Verdict]:
    """Judge a free-text deal post (Telegram message, feed entry). ``links`` are the post's links.

    ``loot_channel``: the post comes from a channel marked "!" in channels.txt, whose own word
    for a deal is believed (see loot_channel_verdict).
    """
    parsed = parse_text(text)
    if not parsed.text.strip() or parsed.expired == "over":
        return None
    deny = settings.deny_pattern
    if deny and deny.search(parsed.text):
        return None
    hosts = _hosts(links)
    if is_finance_promo(parsed.text, hosts) or is_unwanted(parsed.text):
        return None
    if _payment_only(hosts) and not loot_channel:
        return None  # the channels the owner marked are believed on their own word (see loot_channel_verdict)
    if is_service_offer(parsed.text) and not is_favourite(parsed.text, settings):
        return None  # a gym membership, for one who asked for gym deals, is judged as any deal
    verdict = _judge(parsed, settings) or _quick_commerce(parsed, settings, hosts)
    if loot_channel:
        verdict = loot_channel_verdict(parsed, verdict, hosts, text=text, links=links)
    return _cable_unless_free(_unmuted(_hedge(_favoured(verdict, parsed.text, settings), parsed), parsed.text, settings),
                              parsed.text, parsed)


# What a missed loot would look like: logged when such a post is not pushed, so that a day's log
# shows what was left out and why (the owner checks the misses of each day).
_LOOKS_LIKE_LOOT = re.compile(
    r"\bloot\b|price\s*error|glitch|\b(?:8[0-9]|9[0-9])\s*%\s*off|[@₹]\s?[1-9](?![\d,])|\b(?:instamart|zepto|blinkit"
    r"|big\s?basket|swiggy|jio\s?mart|flipkart\s+minutes)\b", re.I)


def looks_like_loot(text: str) -> bool:
    return bool(_LOOKS_LIKE_LOOT.search(text))


def tracker_near_miss(price: float, usual: Optional[float], low: Optional[float], new_low: bool,
                      mrp: Optional[float], title: str = "") -> str:
    """For the log: a tracker drop at its lowest price, 45% or more under its usual price, that was
    not pushed (""  when it is no such drop, or a phone case, which is never pushed)."""
    if not usual or not price or usual <= price or is_unwanted(title) or is_cable(title):
        return ""
    drop = (usual - price) / usual * 100
    lowest = new_low or (low is not None and price <= low * 1.03)
    if drop < LOWEST_YET_DROP_PCT or not lowest:
        return ""
    off_list = f", {(mrp - price) / mrp * 100:.0f}% off list" if mrp and mrp > price else ""
    return f"{drop:.0f}% below its usual {fmt_inr(usual)}{off_list}, its lowest price"


def why_skipped(text: str, links: Sequence[str] = ()) -> str:
    """In a few words, why a post was not taken for a deal (for the log of the marked channels)."""
    parsed = parse_text(text)
    hosts = _hosts(links)
    if parsed.expired == "over":
        return "the post says it is over"
    if is_finance_promo(parsed.text, hosts):
        return "a card, loan or referral offer"
    if links and not _shop_hosts(hosts):
        return "its links lead to other channels or sites, not to a shop"
    if not links:
        return "no link and no price to go by"
    return "nothing in it reads as a deal"


# ---- channels marked "!" in channels.txt ------------------------------------------------------
# Some channels are worth everything they post (the owner named the two big Offerzone ones). There
# a post is believed on the channel's own word: every deal that links into a shop is pushed loudly,
# and a "big loot" that links into a shop rings at max priority. Card, loan and referral promotions have been dropped before this, and a
# post that only links to other Telegram channels is an advert and is not pushed at all.
_BIG_LOOT = re.compile(
    r"\b(?:big+|mega|biggest|massive|huge|super|crazy|bumper|insane)\s*loot\b|\bloot\s*(?:alert|loot)\b", re.I)
_FROM_PRICE = re.compile(r"\b(?:start(?:s|ing)?|from|under|below|up\s?to)\s*(?:@|at|₹|rs\.?)\s*\d", re.I)
_SOCIAL = ("instagram.com", "youtube.com", "youtu.be", "facebook.com", "fb.com", "x.com", "twitter.com",
           "whatsapp.com", "wa.me", "play.google.com", "apps.apple.com", "telegram.org")


# Sites that are no shop whatever a loot channel says of them: courses, forms, the app stores.
_NOT_SHOPS = ("udemy.com", "coursera.org", "forms.gle", "docs.google.com", "google.com", "linktr.ee")
# A link to sign up, join or install something is no shop either ("91 CLUB BIGGEST LOOT", a betting
# app's /register?invitationCode=..., or Offerzone.in/telegram, a folder of channels).
_SIGNUP_URL = re.compile(r"register|invit|refer|sign[-_]?up|/join|telegram|whatsapp|download|\.apk\b|install", re.I)
_NOT_A_BRAND = {"loot", "loots", "deal", "deals", "offer", "offers", "free", "shopping", "biggest", "mega", "super",
                "product", "products", "worth", "sale", "flat", "upto", "grab", "fast", "hurry", "link", "check",
                "open", "below", "price", "prices", "items", "store", "shop", "online", "official", "brand", "coupon",
                "code", "apply", "black", "friday", "alert", "huge", "bumper", "massive", "crazy", "insane", "join"}


# Address endings that real brand shops hardly use and "claim your cash" pages do: "Claim Booster :
# https://claimbooster.buzz/... Loot With All Paytm Numbers".
_ODD_TLDS = ("buzz", "xyz", "top", "click", "icu", "site", "online", "live", "win", "bet", "vip", "loan", "work",
             "rest", "fun", "monster", "cfd", "sbs", "lol", "cyou")
_CLAIM_SCAM = re.compile(r"\bpaytm\s+numbers?\b|\ball\s+paytm\b|\bclaim\s+(?:booster|cash|now)\b"
                         r"|\bearn\s+(?:money|cash|daily)\b|\bregistered\b", re.I)


def _brand_sites(text: str, links: Sequence[str]) -> List[str]:
    """Links to a website the monitor does not know, named in the post's opening line next to the word
    loot: a brand's own shop ("RARE RABBIT Loot : Free Shopping" and thehouseofrare.com). Never a page
    to sign up, join or install something, an odd address ending, a "claim your cash" post, or a
    Telegram, social, payment, bank or course site."""
    from .links import classify_host, host_of

    def listed(host: str, names: Sequence[str]) -> bool:
        return any(host == name or host.endswith("." + name) for name in names)

    if _CLAIM_SCAM.search(text):
        return []
    opening = next((line for line in re.sub(r"https?://\S+", " ", text).splitlines() if re.search(r"[A-Za-z]", line)), "")
    if not (_LOOT_WORD.search(opening) or _BIG_LOOT.search(opening)):
        return []
    words = {word for word in re.findall(r"[a-z]{4,}", opening.lower()) if word not in _NOT_A_BRAND}
    found: List[str] = []
    for link in links:
        host = host_of(link)
        if (not host or classify_host(host) != "unknown" or listed(host, _SOCIAL + _NOT_SHOPS)
                or listed(host, FINANCE_DOMAINS) or is_payment_app(host) or _SIGNUP_URL.search(link)
                or host.rsplit(".", 1)[-1] in _ODD_TLDS):
            continue
        name = re.sub(r"^(?:www\d?|m|shop|store)\.", "", host).split(".")[0]
        if any(word in name for word in words) and host not in found:
            found.append(host)
    return found


def brand_site(text: str, host: str) -> bool:
    """Is ``host`` the own site of the brand a post's opening line names next to the word loot? (A short
    link is only known to lead there once it has been followed: see Monitor._announce.)"""
    return bool(_brand_sites(text, [f"https://{host}/"]))


def _shop_hosts(hosts: Sequence[str]) -> List[str]:
    """Hosts that are, or may lead to, a shop: stores, their short links, and generic short links."""
    from .links import classify_host

    return [host for host in hosts if classify_host(host) in ("store", "affiliate", "generic")
            and not any(host == social or host.endswith("." + social) for social in _SOCIAL)]


def loot_channel_verdict(parsed: ParsedText, verdict: Optional[Verdict], hosts: Sequence[str], text: str = "",
                         links: Sequence[str] = ()) -> Optional[Verdict]:
    if verdict is not None and verdict.label == "App loot":
        verdict.tier = verdict.max_tier = TIER_HIGH  # "search this in Instamart": from such a channel, a strong hint
        return verdict
    shops = _shop_hosts(hosts)
    # "RARE RABBIT Loot : Free Shopping" from DV Offers was dropped on 27 Nov 2026 because its link led to
    # the brand's own site, which is no store the monitor knows. From a channel you marked, a loot that
    # leads to the site of the brand the post names is pushed loudly, never at max priority, and the push
    # says where it leads.
    elsewhere = [] if shops else _brand_sites(text or parsed.text, links)
    if not shops and not (elsewhere and (_LOOT_WORD.search(parsed.text) or _BIG_LOOT.search(parsed.text))):
        return verdict  # nothing to buy through this post; the ordinary rules have had their say
    text = parsed.text
    big = bool(_BIG_LOOT.search(text))
    app = _app_named(text, hosts, quick_only=False)
    priced = [a.value for a in parsed.amounts if a.kind in ("sell", "plain")]
    # "Accessories start @29", "under ₹499": a sale, not one product.
    banner = (bool(parsed.amounts) and not priced) or bool(_FROM_PRICE.search(text))
    if big and not banner:
        tier, why = TIER_URGENT, "the channel calls it a big loot"
    elif app and (_LOOT_WORD.search(text) or big):
        tier, why = TIER_HIGH, f"{app} loot from a channel you marked"
    else:
        # The owner marked these channels for their loots: whatever else they post that leads into
        # a shop is worth a loud push too (card promotions and adverts never get this far).
        tier, why = TIER_HIGH, "a deal from a channel you marked"
    if parsed.conditional and tier > TIER_HIGH:
        tier, why = TIER_HIGH, why + " (needs a qualifying purchase)"
    if elsewhere:
        tier, why = min(tier, TIER_HIGH), why + f" (it leads to {elsewhere[0]}, a site the monitor does not know)"
    if verdict is not None:
        if tier > verdict.tier:
            verdict.tier = tier
            if verdict.label in ("Quick loot", "Loot"):  # the same claim, now believed: say it once
                verdict.reason = why + (f", at {fmt_inr(verdict.price)}" if verdict.price is not None else "")
            else:
                verdict.reason = f"{why} · {verdict.reason}"
        verdict.max_tier = max(verdict.max_tier, tier)
        if big and verdict.label in ("", "Loot"):
            verdict.label = "Big loot"
        return verdict
    price = priced[0] if priced else None
    return Verdict(tier, why + (f", at {fmt_inr(price)}" if price is not None else ""), price, None, 0.0,
                   label="Big loot" if tier == TIER_URGENT else "Loot", max_tier=tier, needs_store_link=not elsewhere)


def _hosts(links: Sequence[str]) -> List[str]:
    from .links import host_of

    return [host for host in (host_of(link) for link in links) if host]


# ---- credit cards, loans and referral schemes ---------------------------------------------------
# Loot channels mix in card and loan promotions, often headed "Big Loot" ("Apply lifetime free
# Scapia card & get a ₹25,000 voucher"). They are never a deal on something to buy. A bank offer
# that comes with a product deal ("₹1,245 off with SBI credit card") is not one of them: what
# marks a promotion is applying for the card or loan itself, its fees and limits, or a referral
# scheme, or a link that leads to a bank.
_FINANCE_TEXT = re.compile(
    r"\blife\s?-?time\s+free\b|\bltf\b|\b(?:zero|nil|no)\s+(?:joining|annual)\s+fees?\b|\b(?:joining|annual)\s+fees?\b"
    r"|\bpre-?approved\b|\bcredit\s+limits?\b|\b(?:good|high|huge|very\s+good)\s+limits?\b|\bcard\s+(?:approv\w*|applications?)\b"
    r"|\bgot\s+approved\b|\bapproved\s+(?:with|instantly|in\s+\d)|\bv-?kyc\b|\bcibil\b|\bcredit\s+score\b"
    r"|\brefer\s+\d+\b|\breferral\s+(?:loot|bonus|code|link|program\w*|offer)\b|\binvite\s+\d+\s+friends\b"
    r"|\bref\s*code\b|\breferral\s*code\b"  # "Link :) http://tinyurl.com/... refCode LTEY13", 28 Nov 2026
    r"|\b(?:personal|instant|gold|business|home)\s+loans?\b|\bloan\s+(?:app|approval|up\s?to|offer)\b"
    r"|\b(?:scapia|onecard|one\s+card|uni\s+cards?|super\.money|jupiter\s+(?:card|money)|slice\s+(?:card|upi)"
    r"|kiwi\s+(?:card|upi)|fi\s+money|niyo\s+(?:card|global))\b",
    re.I,
)
_NOT_APPLY = (r"(?!\s+(?:the\s+)?(?:₹|rs\.?)?\s*[\d,]*\s*(?:%\s*)?(?:off\s+)?"
              r"(?:coupon|code|promo|voucher|offer|bank\s+offer|cashback|discount))")
# What stands between "apply" and "card" must not be the terms of a bank offer on a product.
_NO_OFFER_WORDS = r"(?:(?!\b(?:off|discount|cashback|with|on|coupon)\b)[^.\n|]){0,40}"
_APPLY_CARD = re.compile(
    r"\bapply(?:ing)?\b" + _NOT_APPLY + _NO_OFFER_WORDS + r"\b(?:credit\s+|debit\s+)?cards?\b"
    r"|\b(?:credit|debit)\s+cards?\b[^.\n|]{0,40}\bapply\b" + _NOT_APPLY +
    r"|\bget\s+(?:your|a|an|the)\s+(?:\w+\s+){0,3}credit\s+card\b",
    re.I,
)
FINANCE_DOMAINS = (
    "sbicard.com", "hdfcbank.com", "icicibank.com", "axisbank.com", "idfcfirstbank.com", "aubank.in", "kotak.com",
    "yesbank.in", "indusind.com", "rblbank.com", "federalbank.co.in", "bobcard.co.in", "americanexpress.com",
    "bankbazaar.com", "paisabazaar.com", "getonecard.app", "uni.club", "jupiter.money", "sliceit.com", "gokiwi.in",
    "poonawallafincorp.com", "creditmantri.com", "cred.club", "kreditbee.in", "moneyview.in", "navi.com",
)


def is_finance_promo(text: str, hosts: Sequence[str] = ()) -> bool:
    """A credit-card, loan or referral promotion, not a deal on something to buy."""
    if _FINANCE_TEXT.search(text) or _APPLY_CARD.search(text):
        return True
    return any(host.endswith(".cards") or host.startswith("apply.")
               or any(host == domain or host.endswith("." + domain) for domain in FINANCE_DOMAINS) for host in hosts)


# ---- quick commerce and food apps ------------------------------------------------------------
# Their prices cannot be read (they depend on the delivery address and live inside the apps), and
# their deals are coupons and one-off loots that the ladder above ignores on purpose: "80% off up
# to ₹160" is ordinary noise for a shopping site. For these apps it is the whole game, so the big
# ones get a rule of their own, always quiet or high, never max. The fashion apps (Ajio, Myntra,
# Nykaa) only take part in the "search for this in the app" hints.
_QUICK_BRANDS = tuple((re.compile(r"(?<![a-z])(?:" + pattern + r")(?![a-z])", re.I), name, hosts, quick)
                      for pattern, name, hosts, quick in (
    # the more particular name first: "Swiggy Instamart" is Instamart
    (r"instamart", "Instamart", ("instamart.in",), True),
    (r"flipkart\s+minutes", "Flipkart Minutes", (), True),
    (r"zepto", "Zepto", ("zepto.com", "zeptonow.com"), True),
    (r"blinkit", "Blinkit", ("blinkit.com",), True),
    (r"big\s?basket|bb\s?now", "BigBasket", ("bigbasket.com",), True),
    (r"jio\s?mart", "JioMart", ("jiomart.com",), True),
    (r"swiggy", "Swiggy", ("swiggy.com",), True),
    (r"zomato", "Zomato", ("zomato.com",), True),
    (r"domino'?s", "Domino's", (), True),
    (r"eatsure", "EatSure", (), True),
    (r"magicpin", "magicpin", (), True),
    (r"ajio", "Ajio", ("ajio.com", "ajiio.in", "ajiio.co"), False),
    (r"myntra", "Myntra", ("myntra.com", "myntr.it", "myntr.in"), False),
    (r"nykaa", "Nykaa", ("nykaa.com", "nykaafashion.com"), False),
))
_RUPEES = r"(?:₹|rs\.?)\s?(\d[\d,]*)"
_COUPON_PCT = re.compile(r"(\d{2,3})\s*%\s*(?:off|discount|cashback)", re.I)
_UPTO_BEFORE = re.compile(r"\bup\s?to\s*$", re.I)
_COUPON_CAP = re.compile(r"(?:\bup\s?to|\bmax(?:imum)?\.?(?:\s+discount)?(?:\s+is)?(?:\s+of)?)\s*:?\s*" + _RUPEES, re.I)
_MIN_ORDER = re.compile(
    r"(?:\borders?|\bcart|\bpurchase|\bbill|\bshopping|\bmin(?:imum)?\.?)(?:\s+(?:order|cart|value|amount))*\s*"
    r"(?:above|over|of|worth|from|:|-)?\s*" + _RUPEES, re.I)
_AMOUNT_OFF = re.compile(
    _RUPEES + r"\s*(?:off|discount|cashback)\s*(?:on|for)\s*(?:a\s+)?(?:min(?:imum)?\.?\s*)?(?:(?:orders?|cart|purchase|bill|shopping)\s*)?"
    r"(?:value\s*)?(?:above|over|of|worth|from)?\s*" + _RUPEES, re.I)
_COUPON_CODE = re.compile(r"(?i:\bcode\b)[\s:)\-–👉]*([A-Z][A-Z0-9]{3,19})\b")
_FLAT_BEFORE = re.compile(r"\bflat\s*$", re.I)
_LOOT_WORD = re.compile(r"\bloot\b", re.I)
# "Search : Shampoo / Sort by discount high to low": a hint to look inside the app.
_SEARCH = re.compile(r"\bsearch\b(?:\s+(?:for|in\s+(?:the\s+)?app|on\s+\w+))?\s*(?P<mark>[:\-–=]|👉|➡️)?\s*[\"'“]?(?P<term>[^\n\"'”]{2,40})", re.I)
_SORT_HINT = re.compile(r"\bsort\b[^\n]{0,40}\b(?:discount|price)\b|\b(?:discount|price)\s+(?:high|low)\s+to\s+(?:low|high)\b", re.I)
_SEARCH_END = re.compile(r"\s*(?:[*•|,]|\bsort\b|\band\s+(?:then\s+)?(?:sort|apply|filter|check|use)\b|\bthen\b|\bin\s+(?:the\s+)?app\b|\bon\s+(?:instamart|zepto|blinkit|bigbasket|ajio|myntra)\b).*$", re.I)


def _app_named(text: str, hosts: Sequence[str], quick_only: bool) -> Optional[str]:
    for pattern, name, domains, quick in _QUICK_BRANDS:
        if quick_only and not quick:
            continue
        if pattern.search(text) or any(host == d or host.endswith("." + d) for host in hosts for d in domains):
            return name
    return None


def _quick_commerce(parsed: ParsedText, settings: Settings, hosts: Sequence[str] = ()) -> Optional[Verdict]:
    text = parsed.text
    brand = _app_named(text, hosts, quick_only=True)
    if brand is not None:
        verdict = _coupon(parsed, settings, brand)
        if verdict:
            return verdict
    return _instant_discount(parsed, hosts) or _price_loot(parsed, settings, hosts) or _app_hint(parsed, settings, hosts)


# A quick-delivery app's product at 80% or more off ("84% off on - Zepto - Oziva Apple Cider Vinegar
# with Moringa Tablets", left out on 21 Nov 2026 for costing over ₹99): what these apps sell carries
# a printed MRP, so a discount this deep there is a loot, if it is worth GIVEAWAY_MIN_SAVING.
_INSTANT_LOOT_DISCOUNT = 80.0


def _instant_discount(parsed: ParsedText, hosts: Sequence[str]) -> Optional[Verdict]:
    app = _app_named(parsed.text, hosts, quick_only=False)
    if app not in _INSTANT_APPS or _BULLION.search(parsed.text):
        return None
    if parsed.pair_conf in ("labelled", "arrow") and parsed.price and parsed.calc_discount >= _INSTANT_LOOT_DISCOUNT:
        price, mrp, discount, saving = parsed.price, parsed.mrp, parsed.calc_discount, parsed.saving
    elif parsed.pct_claim is not None and parsed.claim_price and parsed.pct_claim >= _INSTANT_LOOT_DISCOUNT:
        price, mrp, discount = parsed.claim_price, None, min(parsed.pct_claim, 99.5)
        saving = price * discount / (100.0 - discount)
    else:
        return None
    if saving < GIVEAWAY_MIN_SAVING:
        return None
    return Verdict(TIER_HIGH, f"{app} at {fmt_inr(price)}, {discount:.0f}% off", price, mrp, discount,
                   label="Quick loot", max_tier=TIER_HIGH)


# A loot at a few rupees is one wherever it leads.
_TINY_PRICE = 10.0
# The quick-delivery apps: their loots ("Zepto loot ₹49", "Instamart: search NOICE, sort by
# discount") last minutes and are what the owner wants to see first, so they ring loudly.
_INSTANT_APPS = frozenset({"Instamart", "Flipkart Minutes", "Zepto", "Blinkit", "BigBasket", "JioMart", "Swiggy"})
# Under this, a deal channel's post of a quick-delivery app's product is a loot even when nobody
# writes the word ("Flipkart Minutes: Cat & Dog Food @ 1/-", "JioMart: 26kg Rice @ 98/-").
_INSTANT_LOOT_PRICE = 99.0
# "Loot : Apply ₹8500 Off Coupon": a coupon this large, on a loot, is worth a look without a price.
_BIG_COUPON = re.compile(r"₹\s?(\d[\d,]*)\s*(?:off\s+)?(?:coupon|voucher)", re.I)
_BIG_COUPON_MIN = 1000.0
# Gold, silver and jewellery sell at the day's metal price: a "loot" on them without a list price is
# a card offer, never a loot (seen on 20 Nov 2026: a 24KT gold coin at ₹10,901, a 4 g gold ring at
# ₹51,105, both pushed).
_METAL = r"(?:gold|silver|platinum)"
_JEWEL = r"(?:coins?|bars?|biscuits?|rings?|chains?|bangles?|earrings?|pendants?|necklaces?|bracelets?|jewell?e?ry|jewels?)"
_BULLION = re.compile(
    rf"\b{_METAL}\b[^\n]{{0,30}}\b{_JEWEL}\b|\b{_JEWEL}\b[^\n]{{0,30}}\b{_METAL}\b"
    r"|\b(?:24|22|18|14)\s*(?:k|kt|karat|carat)\b", re.I)


def _price_loot(parsed: ParsedText, settings: Settings, hosts: Sequence[str]) -> Optional[Verdict]:
    """Loots posted without a list price: "Blinkit loot ₹1", "Ajio loot @199", "Loot @ ₹100
    https://amzn.to/...", "BIG LOOT 😱 https://fkrt.cc/...".

    The channel's own word is all there is, so the price decides how loud: a few rupees is a loot
    on any store and rings loudly; any other price, or a "big loot" with no price, comes at the
    ordinary priority, since nobody can tell how good it is without the list price. Either way
    the post must lead into a shop: named, linked or reached through its link (adverts for other
    channels and card promotions call themselves "big loot" too).
    """
    if not settings.quick_loots:
        return None
    if any(amount.kind == "mrp" for amount in parsed.amounts):
        return None  # it states its list price: the ordinary rules have judged it by that
    if _FROM_PRICE.search(parsed.text):
        return None  # "Polo T-shirts start @199": a sale, not one loot
    price = next((amount.value for amount in parsed.amounts if amount.kind in ("sell", "plain")), None)
    app = _app_named(parsed.text, hosts, quick_only=False)
    big = bool(_BIG_LOOT.search(parsed.text))
    if not _LOOT_WORD.search(parsed.text):
        # Nobody called it a loot: only a quick-delivery app's product at a give-away price counts.
        if app in _INSTANT_APPS and price is not None and 0 < price <= _INSTANT_LOOT_PRICE \
                and not _BULLION.search(parsed.text):
            return Verdict(TIER_HIGH, f"{app} at {fmt_inr(price)}, no list price to check it against", price, None, 0.0,
                           label="Quick loot", max_tier=TIER_HIGH)
        if app in _INSTANT_APPS and price is not None and price > 0 and is_favourite(parsed.text, settings):
            # "Blinkit: HEALTHFARM 1KG WHEY" was left out on 24 Nov 2026 for want of the word "loot".
            return Verdict(TIER_NORMAL, f"{app} at {fmt_inr(price)}", price, None, 0.0, label="Quick loot",
                           max_tier=TIER_HIGH)
        return None
    if app is None and not _shop_hosts(hosts):
        return None  # a link to another channel, a folder of channels, a betting site: an advert
    if price is not None and 0 < price <= _TINY_PRICE:
        return Verdict(TIER_HIGH, f"{app + ' ' if app else ''}loot at {fmt_inr(price)}", price, None, 0.0,
                       label="Loot", max_tier=TIER_HIGH, needs_store_link=app is None)
    if _BULLION.search(parsed.text):
        return None
    if price is not None:
        if (app == "Nykaa" and price > _INSTANT_LOOT_PRICE
                and (re.match(r"\W*nykaa", parsed.text, re.I) or any("nykaa" in host for host in hosts))):
            # "Nykaa Loot: Cetaphil Gentle Skin Cleanser (118ml)" at ₹344, and thirteen more like it in three
            # hours on 27 Nov 2026: a fashion or beauty app's "loot" at an ordinary price, nothing to go by.
            return None
        if app is not None:
            tier = TIER_HIGH if app in _INSTANT_APPS else TIER_NORMAL
            return Verdict(tier, f"{app} loot post, no list price to check it against", price, None, 0.0,
                           label="Quick loot", max_tier=tier)
        return Verdict(TIER_NORMAL, f"{'big loot' if big else 'loot'} at {fmt_inr(price)}, no list price to check "
                       "it against", price, None, 0.0, label="Loot", max_tier=TIER_NORMAL, needs_store_link=True)
    if big and (app is None or _app_named("", hosts, quick_only=False)):
        tier = TIER_HIGH if app in _INSTANT_APPS else TIER_NORMAL
        return Verdict(tier, f"{app + ' ' if app else ''}big loot, no price given", None, None, 0.0,
                       label="Loot", max_tier=tier, needs_store_link=True)
    if app in _INSTANT_APPS and (_app_named("", hosts, quick_only=False) or _shop_hosts(hosts)):
        # "Jiomart Loot :" and a link: the app's loots last minutes, the price is in the app.
        return Verdict(TIER_HIGH, f"{app} loot, no price given", None, None, 0.0, label="Quick loot",
                       max_tier=TIER_HIGH, needs_store_link=True)
    coupon = _BIG_COUPON.search(parsed.text)
    if coupon and float(coupon.group(1).replace(",", "")) >= _BIG_COUPON_MIN and _shop_hosts(hosts):
        amount = float(coupon.group(1).replace(",", ""))
        return Verdict(TIER_NORMAL, f"loot with a {fmt_inr(amount)} coupon, no price given", None, None, 0.0,
                       label="Loot", max_tier=TIER_NORMAL, needs_store_link=True)
    return None


def _coupon(parsed: ParsedText, settings: Settings, brand: str) -> Optional[Verdict]:
    text = parsed.text
    lines = text.split("\n")
    best = None  # (effective percent, wording)
    for index, line in enumerate(lines):
        around = " ".join(lines[max(0, index - 1):index + 2])
        flat = _AMOUNT_OFF.search(line)
        if flat:
            off, order = (float(group.replace(",", "")) for group in flat.groups())
            if 0 < off <= order and order >= 49:
                found = (off / order * 100, f"{fmt_inr(off)} off on a {fmt_inr(order)} order")
                best = found if best is None or found[0] > best[0] else best
        for percent in _COUPON_PCT.finditer(line):
            rate = float(percent.group(1))
            if rate > 100 or _UPTO_BEFORE.search(line[:percent.start()]):
                continue  # "up to 80% off" is a banner, not a coupon
            cap = _COUPON_CAP.search(line, percent.end()) or (
                _COUPON_CAP.search(lines[index + 1]) if index + 1 < len(lines) else None)
            least = _MIN_ORDER.search(around)
            if not (cap or least or _FLAT_BEFORE.search(line[:percent.start()])):
                continue  # "restaurants giving 70% off" describes a sale; a coupon states its terms
            wording = f"{rate:.0f}% off"
            effective = rate
            if cap:
                wording += f" up to {fmt_inr(float(cap.group(1).replace(',', '')))}"
            if least:
                wording += f" on orders from {fmt_inr(float(least.group(1).replace(',', '')))}"
            if cap and least and float(least.group(1).replace(",", "")) > 0:
                effective = min(rate, float(cap.group(1).replace(",", "")) / float(least.group(1).replace(",", "")) * 100)
            best = (effective, wording) if best is None or effective > best[0] else best
    if best and settings.quick_coupon_pct > 0 and best[0] >= settings.quick_coupon_pct:
        code = _COUPON_CODE.search(text)
        tier = TIER_HIGH if best[0] >= settings.min_discount else TIER_NORMAL
        return Verdict(tier, f"{brand} coupon: {best[1]}" + (f", code {code.group(1)}" if code else ""), None, None,
                       best[0], label="Coupon", max_tier=tier,
                       key=f"coupon:{brand.lower()}:{code.group(1) if code else int(best[0])}")
    return None


def _app_hint(parsed: ParsedText, settings: Settings, hosts: Sequence[str]) -> Optional[Verdict]:
    """Loots inside an app, posted without a price: "Instamart: search Shampoo, sort by discount
    high to low". Quiet: they need a look in the app, and are usually tied to a city."""
    if not settings.quick_loots:
        return None
    text = parsed.text
    app = _app_named(text, hosts, quick_only=False)
    search = _SEARCH.search(text)
    if app and search:
        term = _SEARCH_END.sub("", search.group("term")).strip(" .:-–")
        hinted = bool(search.group("mark")) or _SORT_HINT.search(text) or _LOOT_WORD.search(text)
        if hinted and 2 <= len(term) <= 40 and re.search(r"[a-z]{2}", term, re.I):
            hint = _SORT_HINT.search(text)
            sort = "" if not hint else " and sort by price" if "discount" not in hint.group(0).lower() else " and sort by discount"
            tier = TIER_HIGH if app in _INSTANT_APPS else TIER_NORMAL
            return Verdict(tier, f"{app}: search “{term}”{sort} in the app", None, None, 0.0,
                           label="App loot", max_tier=tier, key=f"apploot:{app.lower()}:{term.lower()}")
    return None


def _hedge(verdict: Optional[Verdict], parsed: ParsedText) -> Optional[Verdict]:
    if verdict and parsed.expired:
        # Stock wording inside a sentence ("blue is out of stock now, black available") is not a
        # clear announcement, so the post is not thrown away: it goes out one step quieter.
        if verdict.tier <= TIER_NORMAL:
            return None
        verdict.tier -= 1
        verdict.max_tier = min(verdict.max_tier, TIER_HIGH)
        verdict.notes.append("the post hints that this may already be over")
    return verdict


def evaluate_stated(title: str, body: str, price: Optional[float], mrp: Optional[float],
                    settings: Settings, links: Sequence[str] = ()) -> Optional[Verdict]:
    """Judge a deal-site card: a title, free text, and a price and list price the site gives in
    fields of their own. Those two need no reading out of the wording; everything else about
    the card (trap names, "price error" wording, sold-out notes, conditions) is read as in a post.
    """
    text = title + ("\n" + body if body else "")
    return _cable_unless_free(_unmuted(_evaluate_stated(title, body, text, price, mrp, settings, links), text, settings),
                              text)


def _evaluate_stated(title: str, body: str, text: str, price: Optional[float], mrp: Optional[float],
                     settings: Settings, links: Sequence[str]) -> Optional[Verdict]:
    if is_finance_promo(text, _hosts(links)) or is_unwanted(text) or _payment_only(_hosts(links)):
        return None
    if is_service_offer(text) and not is_favourite(text, settings):
        return None
    if price is None:
        # The member left the price fields empty: this is an offer or a coupon ("Flat Rs 25 on
        # sending Rs 5000"), not a priced product. Whatever the wording states outright still
        # counts; two bare numbers guessed to be a price and a list price do not.
        verdict = evaluate_text(text, settings)
        return None if verdict is not None and verdict.needs_trusted_link else verdict
    parsed = parse_text(text)
    if not parsed.text.strip() or parsed.expired == "over":
        return None
    deny = settings.deny_pattern
    if deny and deny.search(parsed.text):
        return None
    mrp = mrp if mrp and mrp > price else None
    discount = _pct(mrp, price)
    hit = match_trap(parse_text(title), settings.traps, price=price)
    if hit:
        trap = hit[0]
        # The same doubt as on a store listing: a spare part is named after the phone too. A
        # list price of at least twice the trap price says it is the device.
        if mrp and mrp >= trap.max_price * 2:
            verdict = Verdict(TIER_URGENT, f"trap '{trap.name}' at or under {fmt_inr(trap.max_price)}", price, mrp,
                              discount, label="Trap hit")
        else:
            verdict = Verdict(TIER_NORMAL, f"named like trap '{trap.name}' at {fmt_inr(price)}, but no list price "
                              "shows it is the device itself", price, mrp, discount, label="Trap match?",
                              max_tier=TIER_NORMAL)
        return _hedge(verdict, parsed)
    if parsed.error_phrase and not _belied(parsed, discount if mrp else None):
        return _hedge(Verdict(TIER_URGENT, f"says '{parsed.error_phrase}'", price, mrp, discount,
                              label="Price error?"), parsed)
    if mrp is None:
        # The list price field was left empty (or repeats the price). The wording may still state
        # it, or a percentage: read the card as a post whose price is known and labelled. As with
        # an empty price field, two bare numbers guessed into a pair do not count.
        verdict = evaluate_text(f"{title}\nDeal price: {fmt_inr(price)}" + ("\n" + body if body else ""), settings)
        return None if verdict is not None and verdict.needs_trusted_link else verdict
    saving = mrp - price
    tier = _ladder(discount, saving, price, settings, is_favourite(text, settings))
    if not tier:
        return None
    reason = f"{discount:.0f}% off, saves {fmt_inr(saving)}"
    cap = TIER_URGENT
    if tenfold_mrp(price, mrp):
        cap, reason = TIER_NORMAL, reason + " (the list price looks ten times too high: check it)"
    # The price stands in a field, not on a line of the text, so a condition can be anywhere in it.
    elif parsed.conditional or states_condition(parsed.text):
        cap, reason = TIER_HIGH, reason + " (needs a qualifying purchase)"
    if cap > TIER_NORMAL and is_clothing(text):
        cap, reason = TIER_NORMAL, reason + " (clothing list prices are often inflated)"
    return _hedge(_favoured(Verdict(min(tier, cap), reason, price, mrp, discount, max_tier=cap), text, settings), parsed)


def evaluate_tracked(title: str, price: float, usual: Optional[float], settings: Settings,
                     low: Optional[float] = None, new_low: bool = False, mrp: Optional[float] = None,
                     in_stock: bool = True) -> Optional[Verdict]:
    """Judge a product from a price tracker's list of fresh price drops.

    Nothing here is a claim: ``usual`` is the average price the tracker measured for this very
    product and ``low`` the lowest it ever saw. So the bar is how far the price stands below its
    own average, and it sits lower than for a "% off MRP" claim. A price the product has already
    been under before is one step less remarkable.

    On marketplace listings a reseller's passing fantasy price can pull the average above the
    product's list price; the price is then measured against the list price (``mrp``) instead.
    A product the tracker shows as out of stock is not announced at all.
    """
    if not in_stock or is_unwanted(title) or (is_cable(title) and price > CABLE_FREE_PRICE):
        return None
    reference, called = usual, "it usually costs"
    # A "list price" barely above the price and under a third of the usual one is no list price (a
    # Titan Neo watch at ₹274, usually ₹2,739, "list price ₹304", missed on 21 Nov 2026).
    implausible_list = bool(mrp and usual and mrp <= price * 1.25 and usual >= 3 * mrp and usual < 20 * price)
    if usual and mrp and mrp < usual and not implausible_list:
        reference, called = mrp, "list price"
    if implausible_list:
        mrp = None
    hit = match_trap(parse_text(title), settings.traps, price=price)
    if hit:
        trap = hit[0]
        if reference and reference >= trap.max_price * 2:
            return Verdict(TIER_URGENT, f"trap '{trap.name}' at or under {fmt_inr(trap.max_price)}", price, None,
                           _pct(reference, price), label="Trap hit", was=reference)
        if not reference:
            return Verdict(TIER_NORMAL, f"named like trap '{trap.name}' at {fmt_inr(price)}, with no usual price to "
                           "show it is the device itself", price, None, 0.0, label="Trap match?", max_tier=TIER_NORMAL)
        # Its usual price is measured, and far under the device's: something named after it (a
        # "Spigen ... iPhone 15 Plus Case" that usually costs ₹1,344). Judged as any other drop.
    if not reference or reference <= price:
        return None
    drop = (reference - price) / reference * 100
    saving = reference - price
    at_low = new_low or low is None or price <= low * 1.03
    if not at_low and reference >= 20 * price:
        # It has sold for less than this before, yet "usually" costs twenty times as much: the
        # average holds a seller's placeholder price (diapers at ₹255 that "usually cost" ₹21 lakh).
        return None
    # "Parachute Advanced Jasmine Coconut Hair Oil (45ml)" at ₹20 "usually ₹3,469" rang at max priority on
    # 27 Nov 2026: an average a hundred times the price of a cheap thing, with no list price to back it, is
    # a placeholder in the tracker's records. Ordinary priority at most; a laptop or a phone at a few
    # hundred rupees is still the price error the monitor is for.
    unreal_usual = (called == "it usually costs" and price < UNREAL_USUAL_PRICE and reference >= UNREAL_USUAL_RATIO * price
                    and not (mrp and mrp >= reference / 4) and not _BIG_TICKET_THING.search(title))
    if at_low and price <= settings.loot_price and drop >= settings.high_discount and saving >= GIVEAWAY_MIN_SAVING:
        # A few rupees for what usually costs far more: a give-away price or a price error, whatever
        # it saves ("Parachute Advansed Ayurvedic Hair Oil (300 ml)", 99% below its usual ₹190, was
        # left out on 21 Nov 2026 for saving under ₹500).
        where = (f"the {fmt_inr(reference)} it usually costs" if called == "it usually costs"
                 else f"its list price of about {fmt_inr(reference)}")
        return _favoured(Verdict(TIER_HIGH, f"{drop:.0f}% below {where}, its lowest price so far: a give-away price",
                                 price, None, drop, label="Price drop", was=reference, max_tier=TIER_HIGH),
                         title, settings)
    if saving < TRACKED_MIN_SAVING:
        return None
    off_list = (mrp - price) / mrp * 100 if mrp and mrp > price else 0.0
    # The lowest price the tracker has seen, about half the usual price, and far under the list
    # price, all at once: none of 108 drops on its list one morning, and the loot the owner
    # missed on 20 Nov 2026 (a gas stove at ₹609 that usually costs ₹1,229, list price ₹8,000).
    record_low = bool(new_low) or (low is not None and price <= low * 1.03)
    # Clothing and footwear: their "usual" prices and list prices are the least real, and on the night
    # of 21-22 Nov 2026 nine of fifteen pushes were jeans, shirts and sandals at 64-68% below "usual".
    fashion = is_clothing(title) or is_footwear(title)
    lowest_yet = not fashion and record_low and drop >= LOWEST_YET_DROP_PCT and off_list >= settings.min_discount
    big_ticket = (not fashion and record_low and drop >= BIG_TICKET_DROP_PCT and off_list >= BIG_TICKET_OFF_LIST
                  and saving >= BIG_TICKET_SAVING)
    if drop < (FASHION_DROP_PCT if fashion else settings.tracker_drop_pct) and not lowest_yet and not big_ticket:
        return None
    middle = settings.urgent_drop_pct if fashion else (settings.tracker_drop_pct + settings.urgent_drop_pct) / 2
    tier = TIER_URGENT if drop >= settings.urgent_drop_pct else TIER_HIGH if drop >= middle else TIER_NORMAL
    if tier == TIER_URGENT and saving < settings.urgent_min_saving:
        tier = TIER_HIGH  # a big share of a small price: loud, but not max priority
    # RED TAPE shoes "80-83% below their usual price", at the ₹1,400-2,300 they sell for most days, and
    # Wrangler jeans were 9 of the 52 max-priority pushes of 28 Nov-18 Dec 2026: a fashion label's "usual"
    # price is its list price. Loud, never max.
    fashion_capped = fashion and tier == TIER_URGENT
    if fashion_capped:
        tier = TIER_HIGH
    if lowest_yet:
        # Ordinary priority: on 20-21 Nov it also fired for fashion at half its usual price (Red
        # Tape, Marks & Spencer), seven loud pushes in a night. Favourites still ring louder.
        tier = max(tier, TIER_NORMAL)
    reason = (f"{drop:.0f}% below the {fmt_inr(reference)} it usually costs" if called == "it usually costs"
              else f"{drop:.0f}% below its list price of about {fmt_inr(reference)}")
    if (lowest_yet or big_ticket) and called == "it usually costs":
        reason += f" and {off_list:.0f}% off its list price of about {fmt_inr(mrp)}"
    if big_ticket and drop < settings.tracker_drop_pct and not lowest_yet:
        reason += f", saving {fmt_inr(saving)}"
    if at_low:
        reason += ", its lowest price so far"
    else:
        tier -= 1
        reason += f" (it has been as low as {fmt_inr(low)})"
        if tier < TIER_NORMAL:
            return None
    if fashion_capped:
        reason += " (clothing and shoes: their usual prices are list prices)"
    if tier > TIER_NORMAL and unreal_usual:
        tier, reason = TIER_NORMAL, reason + " (its usual price looks unreal for what it is)"
    if tier > TIER_NORMAL and (is_side_product(title) or is_spare(title)):
        # A filter, a brush roll, a pouch: worth knowing, never at high or max priority ("Electrolux
        # Washable Allergy Plus Hygiene S-Filter" rang at max priority on 24 Nov 2026).
        tier, reason = TIER_NORMAL, reason + " (a spare part or accessory)"
    return _favoured(Verdict(tier, reason, price, None, drop, label="Price drop", was=reference, max_tier=tier),
                     title, settings)


_SPARE = re.compile(r"\b(?:filters?|replacement|spare|refills?|brush\s+rolls?|roller\s+brush|extension\s+rod|mounts?"
                    r"|adapters?\s+for|strap\s+for|cable\s+for|bezels?)\b", re.I)  # "The Frame TV 65 inch Bezel", 27 Nov
# A price drop to under this, from a "usual" price this many times as high, with no list price near the
# usual one: the usual price is taken for a placeholder (see evaluate_tracked).
UNREAL_USUAL_PRICE = 500.0
UNREAL_USUAL_RATIO = 25.0


def is_spare(title: str) -> bool:
    """A spare part or an add-on rather than the product ("... S-Filter for", "Roller Brush"); a feature
    named after "with" is no spare ("RO water purifier with UV filter")."""
    match = _SPARE.search(title)
    return bool(match) and not re.search(r"\bwith\b", title[:match.start()], re.I)

# Price tracker drops: the least a drop must save to be pushed at all (max priority still takes
# URGENT_MIN_SAVING), and how far below its usual price a product at its lowest price yet, and far
# under its list price, must stand.
TRACKED_MIN_SAVING = 500.0
LOWEST_YET_DROP_PCT = 45.0

# A big-ticket drop: half its usual price or less, the lowest the tracker has seen, 60% or more under
# its list price and ₹5,000 or more saved. The 60% bar is for everyday prices: an LG 27" 4K monitor
# at about ₹12,800 that usually costs ₹30,426 (58% below it, ₹17,600 saved) was left out on 21 Nov
# 2026. Clothing and footwear keep the ordinary bar: their list prices are fiction, and a shoe comes
# in a dozen sizes, each listed as a drop of its own.
BIG_TICKET_DROP_PCT = 50.0
BIG_TICKET_OFF_LIST = 60.0
BIG_TICKET_SAVING = 3000.0  # from ₹5,000 on 22 Nov 2026: three Preethi glass gas stoves at half price saved ₹3,300-4,600
# Clothing and footwear on the price tracker count from this far below their usual price (60% for the rest),
# and at high priority only from URGENT_DROP_PCT.
FASHION_DROP_PCT = 70.0
_FOOTWEAR = re.compile(
    r"\b(?:shoes?|sneakers?|sandals?|slippers?|flip[- ]?flops?|slides?|heels|boots?|loafers?|floaters?|clogs?"
    r"|crocs|footwear|flats|moccasins?|derby|slip[- ]?ons?|mojaris?|juttis?|kolhapuris?)\b"
    r"|\b(?:casuals?|outdoors?)\s+for\s+(?:men|women|boys|girls|kids)\b", re.I)
# "REEBOK CLASSIC LEATHER For Men (White, 10)": a shoe size after a colour, for men or women.
_SHOE_SIZE = re.compile(r"\bfor\s+(?:men|women|boys|girls|kids|unisex)\b.*\((?:[^()]*,\s*)?(?:uk|ind?)?\s*"
                        r"(?:[1-9]|1[0-4])(?:\.5)?\s*\)\s*$", re.I)


def is_footwear(title: str) -> bool:
    return bool(_FOOTWEAR.search(title) or _SHOE_SIZE.search(title))

# A loot posted without a list price, found again on the price tracker's list: how far below the
# product's own usual price it must stand to count as a big loot, and the least it must save.
CONFIRM_MIN_SAVING = 300.0


def confirm_loot(title: str, price: float, usual: Optional[float], settings: Settings, low: Optional[float] = None,
                 new_low: bool = False, mrp: Optional[float] = None, where: str = "on the price tracker"
                 ) -> Optional[Verdict]:
    """A channel's loot (posted without a list price) checked against the price tracker's record of
    the same product: a big loot when the price stands far below what the product usually costs.

    The bar is TRACKER_DROP_PCT below the usual price; from URGENT_DROP_PCT and a saving of
    URGENT_MIN_SAVING it rings at max priority. An average held up by a seller's placeholder price,
    or above the list price, is not believed (see evaluate_tracked).
    """
    reference, called = usual, "usual price"
    if usual and mrp and mrp < usual:
        reference, called = mrp, "list price"
    if not reference or not price or reference <= price:
        return None
    if low and price > low * 1.03 and not new_low and reference >= 20 * price:
        return None  # it has sold for less, yet "usually" costs twenty times as much: a placeholder average
    drop = (reference - price) / reference * 100
    saving = reference - price
    if drop < settings.tracker_drop_pct or saving < CONFIRM_MIN_SAVING:
        return None
    tier = TIER_URGENT if drop >= settings.urgent_drop_pct and saving >= settings.urgent_min_saving else TIER_HIGH
    return Verdict(tier, f"checked {where}: {drop:.0f}% below its {called} of {fmt_inr(reference)}",
                   price, None, drop, label="Checked loot", was=reference, max_tier=tier)


def _judge(parsed: ParsedText, settings: Settings) -> Optional[Verdict]:
    favourite = is_favourite(parsed.text, settings)
    hit = match_trap(parsed, settings.traps)
    if hit:
        trap, price = hit
        mrp = parsed.mrp if parsed.pair_conf and parsed.price == price else None
        return Verdict(TIER_URGENT, f"trap '{trap.name}' at or under {fmt_inr(trap.max_price)}", price, mrp,
                       _pct(mrp, price), label="Trap hit")

    if parsed.error_phrase and not _belied(parsed):
        price = parsed.price
        mrp = parsed.mrp if parsed.pair_conf else None
        return Verdict(TIER_URGENT, f"says '{parsed.error_phrase}'", price, mrp,
                       parsed.calc_discount if parsed.pair_conf else 0.0, label="Price error?")

    claim, lone = parsed.pct_claim, parsed.claim_price
    stated = claim is not None and lone is not None

    # 1. A stated price and MRP. A pair that was only inferred from two bare numbers gives way to
    #    a percentage written beside a price: that is the post's own word on the discount.
    if parsed.pair_conf and (parsed.pair_conf != "inferred" or not stated):
        confident = parsed.pair_conf in ("labelled", "arrow")
        discount = parsed.calc_discount
        tier = _ladder(discount, parsed.saving, parsed.price, settings, favourite)
        if not tier:
            return None
        reason = f"{discount:.0f}% off, saves {fmt_inr(parsed.saving)}"
        cap = TIER_URGENT
        if tenfold_mrp(parsed.price, parsed.mrp):
            cap, reason = TIER_NORMAL, reason + " (the list price looks ten times too high: check it)"
        elif not confident:
            cap, reason = TIER_HIGH, reason + " (prices not labelled)"
        elif parsed.ambiguous:
            cap, reason = TIER_HIGH, reason + " (another amount stands beside the MRP)"
        if parsed.conditional and cap > TIER_HIGH:
            cap, reason = TIER_HIGH, reason + " (needs a qualifying purchase)"
        if claim is not None and discount > claim + 10 and cap > TIER_NORMAL:
            # "85% Off - Little Rides Baby Stroller", read as ₹1 against ₹2,640 (its price written
            # "₹1 399"), rang at max priority on 24 Nov 2026: the post's own word on the discount wins.
            cap, reason = TIER_NORMAL, reason + f" (the post itself says {claim:.0f}% off)"
        if cap > TIER_NORMAL and is_clothing(parsed.text):
            cap, reason = TIER_NORMAL, reason + " (clothing list prices are often inflated)"
        return Verdict(min(tier, cap), reason, parsed.price, parsed.mrp, discount,
                       needs_trusted_link=not confident, max_tier=cap)

    # 2. A stated price and a stated percentage ("₹6,294 / 80% off"): the saving follows from the two.
    if stated:
        rate = min(claim, 99.5)  # "100% off" beside a price is a rounded 99.5% or more
        saving = lone * rate / (100.0 - rate)
        tier = _ladder(rate, saving, lone, settings, favourite)
        if not tier:
            return None
        cap = TIER_HIGH if parsed.conditional else TIER_URGENT
        reason = f"stated as {claim:.0f}% off, about {fmt_inr(saving)} saved"
        low, high = (lone / (1 - (claim - 0.5) / 100), lone / (1 - min(claim + 0.5, 99.9) / 100))
        backed = any(low * 0.9 <= amount.value <= high * 1.1 for amount in parsed.amounts if amount.kind != "excluded")
        if (claim >= settings.urgent_discount and settings.loot_price < lone < STATED_DOUBT_PRICE and not backed
                and not _BIG_TICKET_THING.search(parsed.text)):
            # "Organza Scrunchies for Women - 99% off - Rs. 199" rang at max priority on 25 Nov 2026: a
            # list price of ₹19,900 for hair bands. Of the deals posted that way none was a loot. A laptop
            # or a phone at "100% off", ₹400, is the price error the monitor is for: still believed.
            cap, reason = TIER_NORMAL, reason + " (no list price to show a discount that deep)"
        if is_clothing(parsed.text):
            cap, reason = TIER_NORMAL, reason + " (clothing list prices are often inflated)"
        return Verdict(min(tier, cap), reason, lone, None, claim, max_tier=cap)

    # 3. Only a percentage, with no price it can be tied to: worth a look only when it is extreme,
    #    or when what it is claimed for is a product you set a trap on ("91% Off - Apple MacBook Air").
    if claim is not None and claim >= settings.urgent_discount:
        return Verdict(TIER_HIGH, f"claims {claim:.0f}% off", None, None, claim)
    if claim is not None and claim >= settings.high_discount and not parsed.amounts:
        trap = next((trap for trap, _ in _mentions(parsed, settings.traps, in_post=True)), None)
        if trap:
            return Verdict(TIER_HIGH, f"claims {claim:.0f}% off '{trap.name}', no price given", None, None, claim,
                           label="Trap product")
    return None


def _ladder(discount: float, saving: float, price: Optional[float], settings: Settings,
            favourite: bool = False) -> Optional[int]:
    """Priority for a stated discount. Percent-off alone is cheap talk in India (a ₹79 gadget with a
    ₹999 "MRP" is "92% off" every day), so each rung also needs real rupees saved, or a give-away price.

    The lowest rung starts at MRP_MIN_DISCOUNT (or MIN_DISCOUNT, if higher): at 80% off a list
    price, desk lamps and flower pots with inflated ones came every day. Things on the owner's
    favourites list start at FAVOURITE_MIN_DISCOUNT and need MIN_SAVING saved.
    """
    loot = price is not None and price <= settings.loot_price and saving >= GIVEAWAY_MIN_SAVING
    if discount >= settings.urgent_discount:
        if saving >= settings.urgent_min_saving:
            return TIER_URGENT
        return TIER_HIGH if (saving >= settings.min_saving or loot) else None
    if discount >= settings.high_discount:
        if saving >= settings.big_saving:
            return TIER_URGENT  # an iPhone at ₹6,999: "only" 91% off, but ₹72,000 is not a rounding error
        return TIER_HIGH if (saving >= settings.min_saving or loot) else None
    if favourite and discount >= settings.favourite_min_discount:
        return TIER_NORMAL if saving >= settings.min_saving else None
    if discount >= max(settings.min_discount, settings.mrp_min_discount):
        return TIER_NORMAL if saving >= settings.urgent_min_saving else None
    return None


# A stated percentage of URGENT_DISCOUNT or more, on a price over LOOT_PRICE and under this, with no list
# price to show it and nothing in the post that would make such a list price likely: ordinary priority.
STATED_DOUBT_PRICE = 1000.0
# Things whose list price really runs into tens of thousands, where "99% off" at a few hundred rupees is
# the price error the monitor is for. Earbuds, smartwatches, soundbars and projectors are left out: their
# list prices are the ones most often inflated.
_BIG_TICKET_THING = re.compile(
    r"\b(?:laptops?|macbook|chromebook|smartphones?|mobile\s+phones?|iphone|ipad|galaxy\s+(?:s|z|tab)\w*"
    r"|pixel\s*\d+|smart\s*tv|led\s+tv|oled|qled|televisions?|dslr|mirrorless|playstation|ps5|xbox"
    r"|air\s+conditioners?|(?:split|window|inverter)\s+ac|refrigerators?|washing\s+machines?|dishwashers?"
    r"|vivobook|zenbook|ideapad|thinkpad|thinkbook|inspiron|vostro|victus"
    r"|\d+\s*gb\s*(?:ram\s*)?[/+|,]\s*\d+\s*(?:gb|tb))\b", re.I)

# A give-away price (LOOT_PRICE or less) rings whatever it saves, if the thing is worth this much:
# "100% off on - Sunfeast Marie Light", ₹0 against a list price of ₹10, rang at high priority on
# 21 Nov 2026.
GIVEAWAY_MIN_SAVING = 50.0

# "Price Error Deal: 50% Off" rang at max priority on 21 Nov 2026: a post whose own numbers show less
# than this off is no price error, whatever it calls itself, and the ordinary rules judge it.
ERROR_MIN_DISCOUNT = 70.0


def _belied(parsed: ParsedText, discount: Optional[float] = None) -> bool:
    """The post says "price error" but its own numbers show an ordinary discount."""
    if discount is not None:
        return discount < ERROR_MIN_DISCOUNT
    if parsed.pair_conf:
        return parsed.calc_discount < ERROR_MIN_DISCOUNT
    return parsed.pct_claim is not None and parsed.pct_claim < ERROR_MIN_DISCOUNT


# Clothing list prices are mostly fiction ("Vbuyz Blue Printed Hand Embroidery A-Line Cotton Stitched
# Kurta", ₹100 against a list price of ₹2,499, rang at max priority on 21 Nov 2026): judged by its list
# price alone, clothing comes at the ordinary priority. On the price tracker it is measured, not claimed.
_CLOTHING = re.compile(
    r"\b(?:kurtas?|kurtis?|sarees?|saris?|lehengas?|salwars?|dupattas?|t-?shirts?|tees|shirts?|jeans?|trousers?|pants?"
    r"|joggers|shorts|dress(?:es)?|gowns?|leggings?|j[ae]ggings?|treggings?|tights|skirts?|palazzos?|capris?"
    r"|jumpsuits?|blouses?|track\s?suits?|swim\s?suits?|jackets?|hoodies?|sweatshirts?|sweaters?|blazers?|nighty"
    r"|night\s?wear|night\s?suits?|pyjamas?|briefs|boxers|bras?|socks|co-?ord\s+sets?"
    r"|(?:inner|ethnic|swim|sports?|active|lounge|sleep|outer|winter|top|bottom)\s?wear)\b"
    r"(?!\s*(?:hangers?|racks?|stands?|organi[sz]ers?|storage|covers?|clips?|bags?|box(?:es)?|press|iron|printing"
    r"|printers?|stickers?|buttons?|stretchers?|dryers?))", re.I)  # "Shirt Hanger set" is no shirt


def is_clothing(text: str) -> bool:
    return bool(_CLOTHING.search(text))


def tenfold_mrp(price: Optional[float], mrp: Optional[float]) -> bool:
    """A list price that looks ten times too high, an extra zero: "₹11,740 (MRP ₹1,69,990)" for
    headphones whose list price is ₹16,990 rang at max priority twice on 20 Nov 2026. The price is
    then an ordinary one for a product a tenth that dear. (A real price error is far under the
    tenth: a ₹79,990 TV at ₹2,499. Watched devices such as an iPhone are judged by traps.txt.)"""
    return bool(price and mrp and price >= 3000 and mrp >= 10 * price and price >= 0.5 * mrp / 10)


# "Parachute Advansed Protein Shampoo, 1.2L" is no protein: it rang at high priority as a favourite
# on 21 Nov 2026. A favourite's name followed by a hair or skin care product does not count.
_CARE_PRODUCT = re.compile(
    r"^[^\n,|()]{0,20}?\b(?:shampoos?|conditioners?|hair|serums?|masks?|face\s?wash|lotions?|creams?|soaps?"
    r"|body\s?wash|scrubs?|sprays?|treatments?)\b", re.I)


def is_favourite(text: str, settings: Settings) -> bool:
    pattern = settings.favourite_pattern
    return bool(pattern) and any(not _CARE_PRODUCT.match(text[match.end():match.end() + 40])
                                 for match in pattern.finditer(text))


def _favoured(verdict: Optional[Verdict], text: str, settings: Settings) -> Optional[Verdict]:
    """A deal on something on the owner's favourites list (favourites.txt) rings one step louder."""
    if verdict is None or verdict.label == "Trap match?" or verdict.tier >= TIER_HIGH or not is_favourite(text, settings):
        return verdict
    verdict.tier = TIER_HIGH
    verdict.max_tier = max(verdict.max_tier, TIER_HIGH)
    verdict.notes.append("on your favourites list")
    return verdict


def is_side_product(title: str, strong_mrp: bool = False) -> bool:
    """A store listing entry that is an accessory, a spare or a used unit, not the product itself.

    Store titles are long and full of features ("..., Backlit Keyboard, Fast Charge"), so an
    accessory noun only counts where accessory titles actually put it: in the first few words
    ("Laptop Skin ...", "Wireless Mouse ...") or as "<accessory> for <device>" near the start.
    ``strong_mrp`` says the card's list price is several times the page's floor. Accessories do
    not carry such list prices, so it overrules the word test ("Motorola Edge 60 Stylus" is a
    phone), but never the used / made-for wording.
    """
    if _REFURB.search(title) or _MADE_FOR.search(title):
        return True
    if strong_mrp:
        return False
    words = title.split()
    return bool(_ACCESSORY.search(" ".join(words[:4])) or _ACCESSORY_FOR.search(" ".join(words[:9])))


def _entered(price: float, limit: float, info: PriceInfo, settings: Settings) -> bool:
    """True when this reading is news: the product is at or under ``limit`` and that has not
    already been reported, or accepted as the normal state of its page.

    Without this, the permanently cheap items on a page would alert for ever. The door reopens
    when a product that was reported comes back after a long absence (the stored price is then
    the old error price, not what it costs today) and when a price falls clearly further.
    """
    if price > limit:
        return False
    if info.last_price is None or info.last_price > limit:
        return True  # first sighting, or it has just crossed the line
    if info.quiet_price is None:
        return True  # it was this cheap before, but nothing was sent and it was not part of a baseline
    if not info.quiet_alerted:
        # Part of its page's normal picture (a phone that always costs a little under a trap
        # price): a small dip is not news, a real fall from that normal price is.
        return price <= info.quiet_price * (1 - settings.watch_drop_pct / 100.0)
    if info.last_age is not None and info.last_age > settings.absence_hours * 3600:
        return True  # reported once, then gone for a long time: the same mistake made again
    return price <= info.quiet_price * 0.9  # reported already: only a clearly deeper fall is news


def evaluate_offer(title: str, price: float, mrp: Optional[float], info: PriceInfo, settings: Settings,
                   target: Optional[float] = None, listing: bool = False, baseline: bool = False) -> Optional[Verdict]:
    """Judge a product read straight from a store page on the watchlist.

    ``target`` is the price you set for the page: a target for a product page, a floor for a
    search/category page ("nothing here should cost this little"). ``baseline`` marks the very
    first read of a listing, which only records what is normal there.
    """
    if (listing and baseline) or is_unwanted(title) or (is_cable(title) and price > CABLE_FREE_PRICE):
        return None

    if target is not None and _entered(price, target, info, settings):
        if not listing:
            return Verdict(TIER_URGENT, f"at or under your target {fmt_inr(target)}", price, mrp,
                           _pct(mrp, price), label="Target hit")
        # Store listings are noisy: cheap odds and ends sit in every category and the same search
        # returns a different mix each time. So being under the floor is not enough. There must
        # also be a reason to believe the thing should cost far more: we watched it cost at least
        # twice the floor ourselves, or its list price is several times the floor.
        watched_higher = max(info.baseline or 0.0, info.last_price or 0.0)
        if not is_side_product(title, strong_mrp=_strong_mrp(mrp, target)):
            if watched_higher >= target * 2:
                return Verdict(TIER_URGENT, f"fell from {fmt_inr(watched_higher)} to under this page's "
                               f"{fmt_inr(target)} floor", price, mrp, _pct(mrp or watched_higher, price),
                               label="Under the floor", was=watched_higher)
            if mrp and mrp >= target * settings.floor_mrp_ratio:
                return Verdict(TIER_URGENT, f"new under this page's {fmt_inr(target)} floor, list price {fmt_inr(mrp)}",
                               price, mrp, _pct(mrp, price), label="Under the floor")

    hit = match_trap(parse_text(title), settings.traps, price=price)
    if hit and _entered(price, hit[0].max_price, info, settings):
        trap = hit[0]
        # On a listing the title alone is weak proof: spare parts are named after the phone too
        # ("Nothing Phone (2a) Display Combo"). A list price, or a price we watched ourselves, of
        # at least twice the trap price says it is the device.
        proof = max(mrp or 0.0, info.baseline or 0.0, info.last_price or 0.0)
        if not listing or proof >= trap.max_price * 2:
            return Verdict(TIER_URGENT, f"trap '{trap.name}' at or under {fmt_inr(trap.max_price)}", price, mrp,
                           _pct(mrp, price), label="Trap hit")
        return Verdict(TIER_NORMAL, f"named like trap '{trap.name}' at {fmt_inr(price)}, but no list price shows it "
                       "is the device itself", price, mrp, _pct(mrp, price), label="Trap match?", max_tier=TIER_NORMAL)

    if info.baseline and info.observations >= 1 and price < info.baseline:
        drop = (info.baseline - price) / info.baseline * 100
        line = info.baseline * (1 - settings.watch_drop_pct / 100.0)
        if drop >= settings.watch_drop_pct and _entered(price, line, info, settings):
            saving = info.baseline - price
            tier = TIER_URGENT if saving >= settings.urgent_min_saving else TIER_HIGH
            if listing:
                # On a category page nobody chose this product, and "its usual price" may rest on
                # a few readings of a seller's passing high price. So the size of the fall sets
                # the volume: only a fall to a fraction of the price is treated as an error.
                # (A fall to under the page's floor has already rung above.)
                # And with thousands of products followed, a no-name gadget going from ₹449 to
                # ₹199 is not worth anyone's attention: the fall has to save real money, or be so
                # deep that it is news at any price (earbuds from ₹999 to ₹9), and then quietly.
                if saving < settings.min_saving:
                    if drop < settings.urgent_drop_pct:
                        return None
                    return Verdict(TIER_NORMAL, f"dropped {drop:.0f}% from the {fmt_inr(info.baseline)} it was seen at",
                                   price, None, drop, label="Price drop", was=info.baseline, max_tier=TIER_NORMAL)
                middle = (settings.watch_drop_pct + settings.urgent_drop_pct) / 2
                tier = min(tier, TIER_URGENT if drop >= settings.urgent_drop_pct else TIER_HIGH if drop >= middle
                           else TIER_NORMAL)
                if mrp and info.baseline >= mrp * 0.98 and drop < settings.urgent_drop_pct:
                    # It was seen at its full list price and is back at the discount its card
                    # always shows: the odd reading was the earlier one. Not news.
                    return None
            return Verdict(tier, f"dropped {drop:.0f}% from the {fmt_inr(info.baseline)} it was seen at", price,
                           None, drop, label="Price drop", was=info.baseline)

    # A product this monitor has never met, standing on a cheapest-first page at a huge discount
    # to its list price: a dropped digit (₹74,990 laptop at ₹7,499) lands here, above the floor
    # and with no history to compare against. Ordinary no-name listings on these pages show
    # 50-70% off inflated list prices, so the bar is set well above that.
    returning = (info.quiet_alerted and info.last_age is not None
                 and info.last_age > settings.absence_hours * 3600)  # reported before, then long gone
    if listing and target is not None and (info.first_seen or returning) and mrp and price > target:
        discount = _pct(mrp, price)
        if (discount >= settings.new_listing_discount and mrp >= target * settings.floor_mrp_ratio
                and mrp - price >= settings.urgent_min_saving
                and not is_side_product(title, strong_mrp=_strong_mrp(mrp, target) if target else False)):
            # A floor of 0 marks a page sorted by discount. The top of such a page is always at
            # 95% off and more (clearance stock), so a newcomer there is worth a look, not a siren.
            tier = TIER_URGENT if discount >= settings.urgent_discount and target > 0 else TIER_HIGH
            return Verdict(tier, f"new on this page at {discount:.0f}% off its list price {fmt_inr(mrp)}", price, mrp,
                           discount, label="Far below list price", max_tier=tier)

    if not listing and info.first_seen:
        discount = _pct(mrp, price)
        if discount >= settings.min_discount:
            return Verdict(TIER_HIGH, f"{discount:.0f}% off MRP on first check", price, mrp, discount)
    return None


def _strong_mrp(mrp: Optional[float], floor: float) -> bool:
    return bool(mrp and mrp >= max(floor * STRONG_MRP_RATIO, STRONG_MRP_MIN))


def _pct(mrp: Optional[float], price: float) -> float:
    return (mrp - price) / mrp * 100 if mrp and mrp > price >= 0 else 0.0
