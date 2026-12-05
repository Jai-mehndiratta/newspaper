"""Publication / edition detection from the first two pages of a PDF."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from .config import settings, today_ist

# canonical name -> aliases as they appear in mastheads and filenames
ALIASES: dict[str, list[str]] = {
    "The Hindu": ["the hindu", "hindu", "th"],
    "Indian Express": ["the indian express", "indian express", "indianexpress", "ie"],
    "Economic Times": ["the economic times", "economic times", "economictimes", "et"],
    "Times of India": ["the times of india", "times of india", "timesofindia", "toi"],
    "Financial Express": ["the financial express", "financial express", "financialexpress", "fe"],
    "Business Line": ["the hindu business line", "the business line", "business line", "businessline", "bl"],
    "Mint": ["the mint", "mint", "livemint", "live mint"],
    "Business Standard": ["business standard", "businessstandard", "bs", "बिजनेस स्टैंडर्ड"],
    "Hindustan Times": ["hindustan times", "hindustantimes", "ht"],
    "Dainik Jagran": [
        "rashtriya dainik jagran", "dainik jagran", "jagran",
        "दैनिक जागरण", "राष्ट्रीय जागरण", "जागरण", "dj",
    ],
    "Dainik Bhaskar": ["dainik bhaskar", "bhaskar", "दैनिक भास्कर", "db"],
    "English Editorial": ["editorial", "editorials", "opinion", "op-ed", "op ed", "edit page"],
}

# alias -> weight (short abbreviations are weaker evidence)
_ABBREVS = {"th", "ie", "et", "toi", "fe", "bl", "bs", "ht", "dj", "db"}
_WEIGHTS = {a: 0.5 for a in _ABBREVS}
_WEIGHTS.update({"toi": 0.7, "mint": 0.8})

_MONTH_NAMES = (
    "january february march april may june july august september october november december"
).split()
_MONTHS = {m: i for i, m in enumerate(_MONTH_NAMES, 1)}
_MONTH_ALT = "|".join(_MONTH_NAMES)

_DATE_PATTERNS = [
    (re.compile(r"(?<!\d)(\d{1,2})[./~-](\d{1,2})[./~-](\d{4})(?!\d)"), "dmy"),
    (re.compile(rf"(?<!\d)(\d{{1,2}})\s+({_MONTH_ALT})\.?,?\s+(\d{{4}})(?!\d)", re.I), "dMy"),
    (re.compile(rf"\b({_MONTH_ALT})\.?\s+(\d{{1,2}}),?\s+(\d{{4}})(?!\d)", re.I), "Mdy"),
    (re.compile(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)"), "ymd"),
    (re.compile(r"(?<!\d)(\d{2})(\d{2})(20\d{2})(?!\d)"), "dmy"),
    (re.compile(r"(?<!\d)(\d{1})(\d{2})(20\d{2})(?!\d)"), "dmy"),
    (re.compile(r"(?<!\d)(\d{2})(\d{1})(20\d{2})(?!\d)"), "dmy"),
]
_SHORT_DM_PATTERN = re.compile(r"(?<![\d./~-])(\d{1,2})[./~-](\d{1,2})(?!(?:[./~-]?\d))")


@dataclass
class Match:
    publication: str | None = None
    score: float = 0.0
    editions: list[str] = field(default_factory=list)
    editorial: bool = False
    issue_date: str | None = None
    hits: list[str] = field(default_factory=list)

    @property
    def matched(self) -> bool:
        return self.publication is not None

    def to_dict(self) -> dict:
        return {
            "publication": self.publication,
            "score": round(self.score, 2),
            "editions": self.editions,
            "editorial": self.editorial,
            "issue_date": self.issue_date,
            "hits": self.hits,
            "matched": self.matched,
        }


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    text = "".join(ch for ch in text if not (0x0300 <= ord(ch) <= 0x036F))
    text = text.replace("\u2019", "'").replace("\u00ad", "").replace("_", " ")
    text = re.sub(r"[^\w\u0900-\u097F\s@&.'-]", " ", text)
    return re.sub(r"\s+", " ", text).lower().strip()


def _count(alias: str, haystack: str, *, allow_digits: bool = False) -> int:
    # Allow letters adjacent to digits in filenames or non-abbreviation aliases (e.g. 'जागरण04-12')
    if allow_digits or alias not in _ABBREVS:
        bound_l = r"(?<![a-zA-Z\u0900-\u097F])"
        bound_r = r"(?![a-zA-Z\u0900-\u097F])"
    else:
        bound_l = r"(?<![\w\u0900-\u097F])"
        bound_r = r"(?![\w\u0900-\u097F])"
    pattern = bound_l + re.escape(alias) + bound_r
    return len(re.findall(pattern, haystack))


def wanted_aliases() -> dict[str, list[str]]:
    """Restrict the built-in aliases to the publications the user asked for."""
    wanted = {w.lower() for w in settings.wanted}
    if not wanted:
        return ALIASES
    selected: dict[str, list[str]] = {}
    for canonical, aliases in ALIASES.items():
        if canonical.lower() in wanted or any(a in wanted for a in aliases):
            selected[canonical] = aliases
        else:
            # keep the entry but only if the user wrote a custom label we can map
            for w in wanted:
                if w in canonical.lower() or canonical.lower() in w:
                    selected[canonical] = aliases
                    break
    return selected or ALIASES


def detect_issue_date(text: str, *, allow_short: bool = False) -> str | None:
    clean = unicodedata.normalize("NFKD", text or "")
    for pattern, order in _DATE_PATTERNS:
        m = pattern.search(clean)
        if not m:
            continue
        try:
            if order == "dmy":
                d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
            elif order == "ymd":
                y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            elif order == "dMy":
                d, mo, y = int(m.group(1)), _MONTHS[m.group(2).lower()], int(m.group(3))
            else:
                mo, d, y = _MONTHS[m.group(1).lower()], int(m.group(2)), int(m.group(3))
            if 1 <= d <= 31 and 1 <= mo <= 12 and 1990 <= y <= 2100:
                return f"{y:04d}-{mo:02d}-{d:02d}"
        except Exception:
            continue
    if allow_short:
        m = _SHORT_DM_PATTERN.search(clean)
        if m:
            try:
                d, mo = int(m.group(1)), int(m.group(2))
                y = today_ist().year
                if 1 <= d <= 31 and 1 <= mo <= 12:
                    return f"{y:04d}-{mo:02d}-{d:02d}"
            except Exception:
                pass
    return None


def classify(text: str, filename: str = "") -> Match:
    """Score every wanted publication against masthead text (and filename as a bonus)."""
    body = normalise(text[:20000])
    name = normalise(filename)
    aliases = wanted_aliases()

    scores: dict[str, float] = {}
    hits: dict[str, list[str]] = {}
    for canonical, alias_list in aliases.items():
        if canonical == "English Editorial" and _count("hindi", name, allow_digits=True) and not _count("english", name, allow_digits=True):
            continue
        score = 0.0
        found: list[str] = []
        for alias in alias_list:
            weight = _WEIGHTS.get(alias, 1.0)
            in_name = _count(alias, name, allow_digits=True)
            in_body = _count(alias, body, allow_digits=False)
            if in_name:
                fn_weight = 1.0 if alias in _ABBREVS else 1.2
                fn_boost = 10.0 if canonical == "English Editorial" else 8.0
                score += fn_boost * fn_weight * min(in_name, 2)
                found.append(f"filename:{alias}")
            if in_body:
                body_weight = 0.15 if alias in _ABBREVS else weight
                score += body_weight * min(in_body, 6)
                found.append(f"text:{alias}x{in_body}")
        if score:
            scores[canonical] = score
            hits[canonical] = found

    result = Match()
    if scores:
        best = max(scores, key=scores.get)
        # a single weak abbreviation mention is not enough
        if scores[best] >= 1.0:
            result.publication = best
            result.score = scores[best]
            result.hits = hits[best]

    # Edition classification: filename is authoritative; only inspect front-page header if filename omits edition
    fn_editions = [ed for ed in settings.editions if _count(normalise(ed), name)]
    if fn_editions:
        result.editions = fn_editions
    else:
        head_body = normalise(text[:1500])
        body_counts = [(ed, _count(normalise(ed), head_body)) for ed in settings.editions]
        body_counts = [(ed, c) for ed, c in body_counts if c > 0]
        if body_counts:
            best_ed = max(body_counts, key=lambda x: x[1])[0]
            result.editions = [best_ed]
        else:
            result.editions = []

    combined = f"{name} {body}"
    result.editorial = bool(
        re.search(r"(?<![\w])(editorial|edit page|opinion|op-ed)(?![\w])", combined)
    )
    result.issue_date = (
        detect_issue_date(filename, allow_short=True)
        or detect_issue_date(text[:1500])
        or detect_issue_date(text)
        or None
    )
    return result
