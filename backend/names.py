"""Comparing place names written by different sources: OSM, Wikivoyage, an LLM's itinerary.

Used to match Wikivoyage listings to places, and by the evaluation checker to find the place a
plan names. Works in any script: accents are folded ("Café" -> "cafe"), other letters are kept
as they are ("東京タワー" stays comparable to itself). The English-specific touches ("&" -> "and",
a leading "the", "'s") are harmless elsewhere.
"""

import re
import unicodedata

from rapidfuzz import fuzz

# Latin letters that Unicode doesn't decompose into a base letter plus an accent.
_FOLD = str.maketrans(
    {"đ": "d", "ð": "d", "ø": "o", "ł": "l", "\u0131": "i", "þ": "th", "æ": "ae", "œ": "oe"}
)


def normalize_name(name: str) -> str:
    decomposed = unicodedata.normalize("NFKD", name)
    text = "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()
    text = text.translate(_FOLD)  # after casefold, which already turns "ß" into "ss"
    text = text.replace("&", " and ").replace("#", " number ").replace("'s", "s")
    text = re.sub(r"[\W_]+", " ", text)
    text = re.sub(r"^the ", "", text.strip())
    return re.sub(r"\s+", " ", text).strip()


def spelling_score(a: str, b: str) -> float:
    """0-100: the same number of words, spelled about the same, in any order ("Orpheum Theatre" /
    "Orpheum Theater"). No shortened or longer forms: "Slice Pizzeria" is not "U-Slice Pizzeria".
    """
    na, nb = normalize_name(a), normalize_name(b)
    if len(na.split()) != len(nb.split()) or not _words_agree(na, nb):
        return 0.0
    return float(fuzz.token_sort_ratio(na, nb))


def name_score(a: str, b: str, adjacent: bool = False) -> float:
    """0-100: like spelling_score, but one name may also be a shorter form of the other.

    A shorter form must have 2+ words and appear word for word inside the longer name: "Napoleon
    House" matches "Napoleon House Bar", while "Bar" never matches "Bar Tonique" and "French Quarter
    Landmark Hotel" never matches "Best Western French Quarter Courtyard Hotel". Places that are
    `adjacent` (a few doors apart) may share any words at all: "The Roosevelt" / "Roosevelt Hotel".
    """
    na, nb = normalize_name(a), normalize_name(b)
    if not na or not nb:
        return 0.0
    if not adjacent and not _words_agree(na, nb):
        return 0.0
    score = float(fuzz.token_sort_ratio(na, nb))
    short, long = sorted((na, nb), key=len)
    if adjacent or (len(short.split()) >= 2 and f" {short} " in f" {long} "):
        score = max(score, float(fuzz.token_set_ratio(na, nb)))
    return score


# A word counts as present in the other name when it is at least this alike to one of its words:
# "theatre"/"theater" (86), "vaughans"/"vaughns" (93) pass; "mint"/"inn" (57), "1"/"2" (0) don't.
WORD_MIN_SCORE = 80


def _words_agree(na: str, nb: str) -> bool:
    """Every word of the name with fewer words has a close match among the other's words.

    The whole-name score alone lets a shared prefix carry a different name: "New Orleans Mint"
    scores 90 against "New Orleans Inn", "Lafayette Cemetery 1" ~95 against "... 2", and "W New
    Orleans French Quarter" 90 against "Wyndham New Orleans French Quarter". Names that differ
    only in spacing ("SukhoThai" / "Sukho Thai") agree."""
    if na.replace(" ", "") == nb.replace(" ", ""):
        return True
    fewer, more = sorted((na.split(), nb.split()), key=len)
    return all(any(fuzz.ratio(w, other) >= WORD_MIN_SCORE for other in more) for w in fewer)
