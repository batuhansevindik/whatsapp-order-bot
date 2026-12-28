"""
Allergens of the products: codes, names (TR/DE/EN), and what the customer reads.

The restaurant enters them per product in the menu document ("allergens").
Missing (or null) means nobody entered them: customers are told so, never
that there are none. An empty list means "checked, none of the 14".

The model never answers an allergen question. It only says which products the
customer asks about; every answer here comes from the stored data. No text
says that a product is safe: traces are only known in the kitchen.

EU law lists 14 groups. For cereals and nuts the kind must be named ("wheat",
not "gluten"), so those two groups are stored as their kinds.
"""

import re
import unicodedata
from typing import Optional

GLUTEN = ("wheat", "spelt", "khorasan", "rye", "barley", "oats")
NUTS = ("almonds", "hazelnuts", "walnuts", "cashews", "pecans", "brazil_nuts", "pistachios", "macadamias")

NAMES = {
    "wheat": {"de": "Weizen (Gluten)", "tr": "buğday (gluten)", "en": "wheat (gluten)"},
    "spelt": {"de": "Dinkel (Gluten)", "tr": "kavuzlu buğday (gluten)", "en": "spelt (gluten)"},
    "khorasan": {"de": "Khorasan-Weizen (Gluten)", "tr": "horasan buğdayı (gluten)", "en": "khorasan wheat (gluten)"},
    "rye": {"de": "Roggen (Gluten)", "tr": "çavdar (gluten)", "en": "rye (gluten)"},
    "barley": {"de": "Gerste (Gluten)", "tr": "arpa (gluten)", "en": "barley (gluten)"},
    "oats": {"de": "Hafer (Gluten)", "tr": "yulaf (gluten)", "en": "oats (gluten)"},
    "crustaceans": {"de": "Krebstiere", "tr": "kabuklu deniz ürünleri", "en": "crustaceans"},
    "eggs": {"de": "Eier", "tr": "yumurta", "en": "eggs"},
    "fish": {"de": "Fisch", "tr": "balık", "en": "fish"},
    "peanuts": {"de": "Erdnüsse", "tr": "yer fıstığı", "en": "peanuts"},
    "soy": {"de": "Soja", "tr": "soya", "en": "soy"},
    "milk": {"de": "Milch", "tr": "süt", "en": "milk"},
    "almonds": {"de": "Mandeln", "tr": "badem", "en": "almonds"},
    "hazelnuts": {"de": "Haselnüsse", "tr": "fındık", "en": "hazelnuts"},
    "walnuts": {"de": "Walnüsse", "tr": "ceviz", "en": "walnuts"},
    "cashews": {"de": "Cashewnüsse", "tr": "kaju", "en": "cashews"},
    "pecans": {"de": "Pekannüsse", "tr": "pekan cevizi", "en": "pecans"},
    "brazil_nuts": {"de": "Paranüsse", "tr": "Brezilya cevizi", "en": "Brazil nuts"},
    "pistachios": {"de": "Pistazien", "tr": "Antep fıstığı", "en": "pistachios"},
    "macadamias": {"de": "Macadamianüsse", "tr": "makademya fıstığı", "en": "macadamia nuts"},
    "celery": {"de": "Sellerie", "tr": "kereviz", "en": "celery"},
    "mustard": {"de": "Senf", "tr": "hardal", "en": "mustard"},
    "sesame": {"de": "Sesam", "tr": "susam", "en": "sesame"},
    "sulphites": {"de": "Schwefeldioxid/Sulfite", "tr": "kükürt dioksit/sülfit", "en": "sulphur dioxide/sulphites"},
    "lupin": {"de": "Lupinen", "tr": "acı bakla (lupin)", "en": "lupin"},
    "molluscs": {"de": "Weichtiere", "tr": "yumuşakçalar", "en": "molluscs"},
}

TEXTS = {
    "list_header": {"de": "Allergene (Angaben des Restaurants):", "tr": "Alerjenler (restoranın verdiği bilgi):",
                    "en": "Allergens (as stated by the restaurant):"},
    "none": {"de": "keine der 14 kennzeichnungspflichtigen Allergene",
             "tr": "bildirilmesi zorunlu 14 alerjenden hiçbiri", "en": "none of the 14 allergens that must be declared"},
    "missing": {"de": "Keine Allergen-Angaben: {items}. Bitte fragen Sie im Restaurant nach.",
                "tr": "Alerjen bilgisi girilmemiş: {items}. Lütfen restorana sorun.",
                "en": "No allergen information: {items}. Please ask the restaurant."},
    "all_missing": {"de": "Das Restaurant hat noch keine Allergen-Angaben hinterlegt. Bitte fragen Sie direkt dort nach.",
                    "tr": "Restoran alerjen bilgilerini henüz girmedi. Lütfen doğrudan restorana sorun.",
                    "en": "The restaurant has not entered any allergen information yet. Please ask there directly."},
    "traces": {"de": "Spuren anderer Allergene sind möglich. Bei einer Allergie fragen Sie bitte direkt im Restaurant nach.",
               "tr": "Başka alerjenlerin izleri bulunabilir. Alerjiniz varsa lütfen doğrudan restorana sorun.",
               "en": "Traces of other allergens are possible. If you have an allergy, please ask the restaurant directly."},
    "warning": {"de": "⚠️ Zu Ihrer Allergie:", "tr": "⚠️ Alerjiniz hakkında:", "en": "⚠️ About your allergy:"},
    "contains": {"de": "{item} enthält: {names}", "tr": "{item} içeriği: {names}", "en": "{item} contains: {names}"},
    "checked": {"de": "Geprüft nur auf: {names}. Anderes habe ich nicht geprüft.",
                "tr": "Yalnızca şunlar kontrol edildi: {names}. Başka bir şeye bakmadım.",
                "en": "Checked only for: {names}. I did not check anything else."},
    "unchecked": {"de": "Diese Angabe kann ich nicht automatisch prüfen: {notes}",
                  "tr": "Bunu otomatik kontrol edemiyorum: {notes}", "en": "I cannot check this automatically: {notes}"},
    # Appended to the greeting: customers are told once, the list comes on request.
    "keyword_hint": {"de": "Für Allergene schreiben Sie „Allergene“.", "tr": "Alerjenler için \"alerjen\" yazın.",
                     "en": "For allergens, type \"allergens\"."},
}

_KEYWORDS = {"allergene": "de", "allergen": "de", "allergenen": "de", "alerjen": "tr", "alerjenler": "tr",
             "alerjenleri": "tr", "allergens": "en"}

_GROUPS = [(GLUTEN, {"de": "Gluten", "tr": "gluten", "en": "gluten"}),
           (NUTS, {"de": "Schalenfrüchte", "tr": "sert kabuklu yemişler", "en": "tree nuts"})]

# A note that may be about an allergy or intolerance (DE/TR/EN), on folded text.
# Rather too wide than too narrow: a needless hint costs nothing.
_ALLERGY_RE = re.compile(
    r"al+er[gj]|intoleran|vertrag|zoliak|colyak|coliac|celiac|gluten|la[ck]to[sz]|ana(?:ph|f)[yi]l|"
    r"nuss|nuts?\b|fisti[kg]|findi[kg]|kuruyemis|sesam|susam|soja|soya|\bsoy|shellfish|schalentier|"
    r"\bmilch|\bmilk\b|sutsuz|yiyem[ei]|icem[ei]|dokunu|hassas|empfindlich|"
    r"(?:can.?t|cannot|can not) (?:eat|have|drink)|darf (?:kein|nicht)|kann (?:\w+ )?(?:kein|nicht).*(?:essen|trinken)")

# What a customer writes -> the codes to look for, on folded text (see _fold).
# In order: a match is taken out, so "Haselnuss" does not also count as "Nuss".
# Where a word is unclear ("Nuss", "fıstık") every possible kind is meant.
_WHEAT = ("wheat", "spelt", "khorasan")
_TERMS = [(re.compile(pattern), codes) for pattern, codes in (
    (r"kokosnuss\w*|coconuts?|muskatnuss\w*|nutmeg|do(?:ugh)?nuts?|hindistan ?cevizi\w*", ()),
    (r"erdnuss\w*|peanuts?|yer ?fisti[kg]\w*", ("peanuts",)),
    (r"haselnuss\w*|hazelnuts?|findi[kg]\w*", ("hazelnuts",)),
    (r"walnuss\w*|walnuts?", ("walnuts",)),
    (r"paranuss\w*|brazil ?nuts?|brezilya ?cevizi\w*", ("brazil_nuts",)),
    (r"pekannuss\w*|pecans?|pekan\w*", ("pecans",)),
    (r"cashew\w*|kaju\w*", ("cashews",)),
    (r"macadamia\w*|makadem\w*|makadamya\w*", ("macadamias",)),
    (r"pistazi\w*|pistachios?|antep ?fisti[kg]\w*|sam ?fisti[kg]\w*", ("pistachios",)),
    (r"mandel\w*|almonds?|badem\w*", ("almonds",)),
    (r"ceviz\w*", ("walnuts", "pecans", "brazil_nuts")),
    (r"schalenfru\w*|kuruyemis\w*|kabuklu ?(?:yemis|meyve)\w*|\w*nuss\w*|\w*nuts?\b|\w*fisti[kg]\w*", NUTS + ("peanuts",)),
    (r"buchweizen\w*|buckwheat|karabugday\w*", ()),
    (r"gluten\w*|zoliak\w*|colyak\w*|coliac|celiac|getreide\w*|tahil\w*", GLUTEN),
    (r"weizen\w*|wheat|bugday\w*", _WHEAT),
    (r"dinkel\w*|spelt", ("spelt",)),
    (r"roggen\w*|\brye\b|cavdar\w*", ("rye",)),
    (r"gerste\w*|barley|\barpa\w*", ("barley",)),
    (r"hafer\w*|\boats?\b|yulaf\w*", ("oats",)),
    (r"soja\w*|soya\w*|\bsoy\w*", ("soy",)),
    (r"la[ck]to[sz]\w*|\w*milch\w*|milk|dairy|\bsut\w*|kasein\w*|casein|\bkase\b|cheese|peynir\w*", ("milk",)),
    (r"\bei(er|allergi\w*|erallergi\w*|weiss\w*)?\b|huhnerei\w*|\beggs?\b|yumurta\w*", ("eggs",)),
    (r"shellfish|schalentier\w*|kabuklu ?deniz\w*|meeresfru\w*|seafood|deniz ?urun\w*", ("crustaceans", "molluscs")),
    (r"\bkabuklu\w*", NUTS + ("crustaceans", "molluscs")),
    (r"krebs\w*|krabbe\w*|garnele\w*|scampi|shrimps?|prawns?|crabs?|crayfish|lobsters?|hummer\w*|langust\w*|karides\w*|crustacean\w*", ("crustaceans",)),
    (r"weichtier\w*|muschel\w*|mussels?|oysters?|squid|cuttlefish|octopus|tintenfisch\w*|midye\w*|kalamar\w*|mollus\w*", ("molluscs",)),
    (r"\w*fisch\w*|fish|balik\w*|balig\w*", ("fish",)),
    (r"sellerie\w*|celery|kereviz\w*", ("celery",)),
    (r"senf\w*|mustard|hardal\w*", ("mustard",)),
    (r"sesam\w*|susam\w*", ("sesame",)),
    (r"sulfit\w*|sulphit\w*|schwefel\w*|kukurt\w*|sulphur|sulfur", ("sulphites",)),
    (r"lupin\w*|aci ?bakla\w*", ("lupin",)),
)]


def _t(key: str, lang: str, **fmt) -> str:
    return TEXTS[key].get(lang, TEXTS[key]["de"]).format(**fmt)


def _fold(text: str) -> str:
    """Lower case without accents and umlauts: "FISTIK" is "fistik", "Nüsse" and "Nuesse" are "nusse"."""
    text = (text or "").replace("ı", "i").replace("İ", "i").replace("ß", "ss").lower()
    text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return re.sub(r"([aou])e", r"\1", text)


def is_allergy(note: str) -> bool:
    return bool(_ALLERGY_RE.search(_fold(note)))


# Words that say it is an allergy, not only an ingredient ("extra Sesam").
_STATED_RE = re.compile(
    r"al+er[gj]|intoleran|vertrag|zoliak|colyak|coliac|celiac|ana(?:ph|f)[yi]l|dokunu|hassas|empfindlich|"
    r"yiyem[ei]|icem[ei]|(?:can.?t|cannot|can not) (?:eat|have|drink)|darf (?:kein|nicht)|"
    r"kann (?:\w+ )?(?:kein|nicht).*(?:essen|trinken)")
_DENIED_RE = re.compile(r"\bkeine?r?n? (?:\w+ )?\w*al+ergi|\bno (?:\w+ )?al+erg|al+er[gj]\w* (?:yok|degil)|"
                        r"\bnicht al+ergisch|\bnot al+ergic")


def states_allergy(note: str) -> bool:
    """
    Does a note say that somebody has an allergy? False for a mere ingredient
    and for a denial. Such a note may still matter: whoever uses this must not
    hide the others that is_allergy() finds.
    """
    folded = _fold(note)
    return bool(_STATED_RE.search(_DENIED_RE.sub(" ", folded)))


def parse_keyword(message: str) -> Optional[str]:
    """The language of a bare "Allergene" / "alerjen" / "allergens", else None ("Nussallergie" is a note)."""
    words = re.findall(r"\w+", _fold(message))
    return _KEYWORDS.get(words[0]) if len(words) == 1 else None


def keyword_hint(lang: str) -> str:
    return _t("keyword_hint", lang)


def problems(item: dict) -> list:
    """What is wrong with a menu item's "allergens" (empty = fine, also when missing)."""
    values = item.get("allergens")
    if values is None:
        return []
    if not isinstance(values, list):
        return ["allergens must be a list of codes, or null if not known"]
    found = []
    for value in values:
        if value in ("gluten", "nuts"):
            kinds = GLUTEN if value == "gluten" else NUTS
            found.append(f"allergen {value!r} is not enough, name the kind: {', '.join(kinds)}")
        elif not isinstance(value, str) or value not in NAMES:
            found.append(f"unknown allergen {value!r}, use: {', '.join(NAMES)}")
    return found


def names(codes, lang: str) -> str:
    return ", ".join(NAMES[c].get(lang, NAMES[c]["de"]) for c in NAMES if c in codes)


def short_names(codes, lang: str) -> str:
    """Like names(), with "Gluten" and "Schalenfrüchte" where the whole group is meant."""
    codes, groups = set(codes), []
    for kinds, label in _GROUPS:
        if codes.issuperset(kinds):
            codes -= set(kinds)
            groups.append(label[lang])
    return ", ".join(groups + ([names(codes, lang)] if codes else []))


def product_lines(items: list, lang: str) -> list:
    """One line per product whose allergens are known."""
    return [f"• {item['name']}: {names(item['allergens'], lang) or _t('none', lang)}"
            for item in items if item.get("allergens") is not None]


def missing_line(items: list, lang: str) -> str:
    """The products nobody entered allergens for ("" = all known)."""
    missing = [item["name"] for item in items if item.get("allergens") is None]
    return _t("missing", lang, items=", ".join(missing)) if missing else ""


def mentioned(note: str) -> set:
    """The allergen codes a note is about. Empty = not recognised."""
    # "Erd- und Haselnüsse" names two kinds of nuts.
    rest, codes = re.sub(r"\b(erd|hasel|wal|para|pekan|cashew|macadamia)-", r"\1nuss ", _fold(note)), set()
    for pattern, meant in _TERMS:
        rest, count = pattern.subn(" ", rest)
        if count:
            codes.update(meant)
    return codes


def traces_line(lang: str, phone: str = "") -> str:
    """The advice to ask the restaurant, with its number if there is one."""
    return _t("traces", lang) + (f" 📞 {phone}" if phone else "")


def warning(items: list, notes: list, lang: str, phone: str = "") -> str:
    """
    What the customer must read before ordering `items` with these allergy
    notes ("" without notes). Always ends with the advice to ask: finding
    nothing here does not mean that a product is safe.
    """
    if not notes:
        return ""
    codes = set().union(*(mentioned(n) for n in notes))
    lines, silent = [_t("warning", lang)], []
    for item in items:
        found = codes & set(item.get("allergens") or item.get("once_entered") or [])
        if found:
            lines.append("• " + _t("contains", lang, item=item["name"], names=names(found, lang)))
        if not found or "once_entered" not in item:
            silent.append(item)
    lines.append(missing_line(silent, lang))
    if codes:  # the note may name more than was understood ("Milch und Erdbeeren")
        lines.append(_t("checked", lang, names=short_names(codes, lang)))
    unchecked = [n for n in notes if not mentioned(n)]
    if unchecked:
        lines.append(_t("unchecked", lang, notes="; ".join(unchecked)))
    lines.append(traces_line(lang, phone))
    return "\n".join(line for line in lines if line)
