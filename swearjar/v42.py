import re
from functools import lru_cache
from typing import Dict, List, Sequence, Tuple

from .v41 import SwearJar as BaseSwearJar


EXTRA_PROFANITIES = (
    "porcaccio",
    "porcaccia",
    "porcacci",
    "porcacce",
    "porcone",
    "porcona",
    "porconi",
    "porcazzo",
    "porcazza",
    "porcazzi",
    "porcazze",
    "cagnaccio",
    "cagnaccia",
    "cagnacci",
    "cagnacce",
    "cagnone",
    "cagnona",
    "mannaggia",
    "maledizione",
    "merdoso",
    "merdosa",
    "zozzo",
    "zozza",
)


# Divinita' e parolaccia devono stare in fila. Tutto cio' che separa davvero due pezzi di
# frase divide il messaggio: menzioni, emoji personalizzate, link, a capo e fine frase.
SEGMENT_RE = re.compile(
    r"<(?:@[!&]?|#)\d+>"
    r"|<a?:\w+:\d+>"
    r"|</[^>\n]+:\d+>"
    r"|@(?:everyone|here)\b"
    r"|https?://\S+|www\.\S+"
    r"|[\r\n]+"
    r"|(?<=\w\w)(?<!\.)[.!?](?=\s+\w\w)",
    re.IGNORECASE,
)
# Uniche parole ammesse in mezzo: "porca la madonna", "mannaggia alla madonna".
ARTICLES = {"il", "lo", "la", "l", "i", "gli", "le"}
PREPOSITIONS = {"a", "al", "allo", "alla", "ai", "agli", "alle", "di", "del", "della", "d"}
MALEDICTIONS = {"mannaggia", "maledizione", "maledetto", "maledetta", "fanculo", "vaffanculo", "affanculo"}
# "Il mio cane Zeus" o "il cane, dio che ansia" parlano di un animale vero.
ANIMALS = {"cane", "cagna", "capra", "serpente", "verme", "bestia", "maiale", "maiala", "vacca"}
DETERMINERS = {
    "il", "lo", "la", "l", "un", "uno", "una", "mio", "mia", "tuo", "tua", "suo", "sua",
    "nostro", "nostra", "vostro", "vostra", "loro", "questo", "questa", "quel", "quello", "quella",
    "del", "dello", "della", "al", "allo", "alla", "dal", "dalla", "col", "sul", "nel",
    "bel", "bella", "povero", "povera", "piccolo", "piccola", "altro", "altra",
}
# Nomi per cui si accettano anche lettere staccate a gruppi ("ma donna"), come prima.
CORE_DEITIES = {"dio", "gesu", "cristo", "madonna", "allah"}


class SwearJar(BaseSwearJar):
    """SwearJar 4.3: divinita' di tutte le religioni, nei due ordini, solo se in fila."""

    __version__ = "4.3.0"

    @classmethod
    def _expanded_profanities(cls, values: Sequence[str]):
        result = []
        seen = set()
        for value in (*values, *EXTRA_PROFANITIES):
            key = cls._normalize(value)
            if not key or key in seen:
                continue
            seen.add(key)
            result.append(value)
        return result

    @classmethod
    @lru_cache(maxsize=32)
    def _compact_pairs(
        cls, deities: Tuple[str, ...], profanities: Tuple[str, ...]
    ) -> Dict[str, Tuple[str, str]]:
        """Tutte le forme attaccate possibili, calcolate una volta sola per dizionario."""
        safe_deities = cls._safe_deities(deities)
        expanded_profanities = cls._expanded_profanities(profanities)

        deity_keys = []
        for deity in safe_deities:
            key = cls._collapse_runs(cls._normalize(deity).replace(" ", ""))
            if key:
                deity_keys.append((deity, key))

        profanity_keys = []
        for profanity in expanded_profanities:
            key = cls._collapse_runs(cls._normalize(profanity).replace(" ", ""))
            if key:
                profanity_keys.append((profanity, key))

        pairs: Dict[str, Tuple[str, str]] = {}
        for deity, deity_key in deity_keys:
            for profanity, profanity_key in profanity_keys:
                for token in (deity_key + profanity_key, profanity_key + deity_key):
                    if len(token) >= 5:
                        pairs.setdefault(token, (deity, profanity))
        return pairs

    @staticmethod
    def _adjacent(text: str, deity, profanity) -> bool:
        """Vero se i due termini sono consecutivi, in qualunque ordine."""
        word, start, end = profanity
        _, deity_start, deity_end = deity
        if deity_end <= start:
            return not text[deity_end:start].strip()
        if end > deity_start:
            return False  # Sovrapposti: e' la stessa parola.

        between = text[end:deity_start].split()
        allowed = ARTICLES | PREPOSITIONS if word in MALEDICTIONS else ARTICLES
        if len(between) > 1 or any(item not in allowed for item in between):
            return False
        if word in ANIMALS:
            before = text[:start].split()
            return not before or before[-1] not in DETERMINERS
        return True

    @classmethod
    def _deity_spans(cls, text: str, deities: Sequence[str]) -> List[Tuple[str, int, int]]:
        result = []
        for deity in deities:
            key = cls._normalize(deity)
            for start, end in cls._term_spans(text, deity):
                pieces = text[start:end].split()
                # "di ana" non e' Diana: le lettere staccate valgono solo una per una.
                if (
                    key in CORE_DEITIES
                    or len(pieces) == len(key.split())
                    or all(len(piece) == 1 for piece in pieces)
                ):
                    result.append((deity, start, end))
        return result

    @classmethod
    def _find_in_text(cls, text: str, deities, profanities, *, allow_fuzzy: bool):
        found = cls._deity_spans(text, deities)
        if found:
            swears = [
                (cls._normalize(word), start, end, word)
                for word, start, end in cls._collect_matches(text, profanities, allow_fuzzy=allow_fuzzy)
            ]
            for deity in found:
                for *profanity, original in swears:
                    if cls._adjacent(text, deity, profanity):
                        return deity[0], original

        # Forme tutte attaccate: porcodio, diocane, porcozeus.
        pairs = cls._compact_pairs(tuple(deities), tuple(profanities))
        for match in re.finditer(r"[a-z]+", text):
            pair = pairs.get(cls._collapse_runs(match.group(0)))
            if pair is not None:
                return pair
        return None

    @classmethod
    def _find_composed_violation(
        cls,
        content: str,
        deities: Sequence[str],
        profanities: Sequence[str],
    ):
        expanded = cls._expanded_profanities(profanities)
        safe_deities = cls._safe_deities(deities)
        for segment in SEGMENT_RE.split(content):
            if not segment.strip():
                continue
            for text in cls._normalization_variants(segment):
                pair = cls._find_in_text(text, safe_deities, expanded, allow_fuzzy=True)
                # Scritte al contrario: "oid ocrop".
                pair = pair or cls._find_in_text(text[::-1], safe_deities, expanded, allow_fuzzy=False)
                if pair is not None:
                    return pair
        return None
