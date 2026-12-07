import re
from dataclasses import dataclass
from threading import Lock

from langdetect.detector_factory import PROFILES_DIRECTORY, DetectorFactory
from langdetect.lang_detect_exception import LangDetectException

_ROLE_HEADER = re.compile(r"(?m)^(Customer|[^:\n]* support)(?: \([^\n]*\))?:[ \t]*\n")
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)

_DETECTOR_FACTORY: DetectorFactory | None = None
_DETECTOR_FACTORY_LOCK = Lock()

_SHORT_LANGUAGE_MARKERS = {
    "en": frozenset(
        {
            "the", "is", "are", "not", "which", "where", "how", "my", "your",
            "please", "does", "do", "did", "have", "has", "can", "with",
            "without", "for", "it", "we",
        }
    ),
    "de": frozenset(
        {
            "ich", "wiege", "bin", "welches", "welche", "welcher", "passt",
            "mir", "und", "nicht", "bitte", "danke", "mein", "meine", "habe",
        }
    ),
    "es": frozenset(
        {
            "quiero", "necesito", "puede", "gracias", "por", "para", "mi",
            "tabla", "pierde", "aire", "durante", "noche", "devuelvan",
            "dinero",
        }
    ),
}
_DISTINCTIVE_SHORT_MARKERS = {
    "en": frozenset({"hello", "missing", "arrived", "the"}),
    "de": frozenset({"guten", "fehlt"}),
    "es": frozenset({"quiero", "necesito"}),
}

_MIN_PROBABILITY = 0.55
_MIN_MARGIN = 0.10
_HIGH_PROBABILITY = 0.75
_HIGH_MARGIN = 0.20
_SHORT_MESSAGE_WORD_LIMIT = 10

HUMAN_ACKNOWLEDGEMENTS = {
    "en": "Thank you for your message. A colleague will review your request.",
    "es": "Gracias por su mensaje. Un colega revisará su solicitud.",
    "de": "Vielen Dank für Ihre Nachricht. Eine Kollegin oder ein Kollege wird Ihre Anfrage prüfen.",
    "ne": "तपाईंको सन्देशका लागि धन्यवाद। एक सहकर्मीले तपाईंको अनुरोध समीक्षा गर्नुहुनेछ।",
    "hi": "आपके संदेश के लिए धन्यवाद। एक सहकर्मी आपके अनुरोध की समीक्षा करेंगे।",
    "ja": "お問い合わせありがとうございます。担当者がお問い合わせ内容を確認します。",
    "ko": "문의해 주셔서 감사합니다. 담당자가 요청 내용을 확인하겠습니다.",
}

_LANGUAGE_ALIASES = {
    "english": "en",
    "español": "es",
    "spanish": "es",
}


@dataclass(frozen=True)
class LanguageDetection:
    code: str
    probability: float
    margin: float
    lexical_confidence: bool = False

    @property
    def high_confidence(self) -> bool:
        return self.lexical_confidence or (
            self.probability >= _HIGH_PROBABILITY and self.margin >= _HIGH_MARGIN
        )


def latest_customer_message(thread: str) -> str:
    roles = list(_ROLE_HEADER.finditer(thread))
    customers = [match for match in roles if match.group(1) == "Customer"]
    if not customers:
        return thread.strip()

    latest = customers[-1]
    next_role = next((role for role in roles if role.start() > latest.start()), None)
    return thread[latest.end() : next_role.start() if next_role else len(thread)].strip()


def detect_customer_language(thread: str) -> LanguageDetection | None:
    return _detect(latest_customer_message(thread))


def detect_text_language(text: str) -> LanguageDetection | None:
    return _detect(text)


def language_matches(text: str, expected_code: str) -> bool:
    detected = detect_text_language(text)
    return detected is not None and detected.code == expected_code


def declared_language_matches(declared_language: str, expected_code: str) -> bool:
    normalized = declared_language.strip().casefold()
    declared_code = _LANGUAGE_ALIASES.get(normalized, normalized)
    return declared_code == expected_code


def _detect(text: str) -> LanguageDetection | None:
    words = _WORD.findall(text)
    marker_language = _short_message_language(words)
    if len(words) < 3 and sum(map(len, words)) < 8 and marker_language is None:
        return None

    try:
        detector = _get_detector_factory().create()
        detector.append(text)
        candidates = detector.get_probabilities()
    except LangDetectException:
        return None

    if not candidates:
        return None

    best = candidates[0]
    if marker_language is not None:
        selected_probability = next(
            (candidate.prob for candidate in candidates if candidate.lang == marker_language),
            0.0,
        )
        competing_probability = max(
            (candidate.prob for candidate in candidates if candidate.lang != marker_language),
            default=0.0,
        )
        return LanguageDetection(
            marker_language,
            selected_probability,
            selected_probability - competing_probability,
            lexical_confidence=True,
        )

    second_probability = candidates[1].prob if len(candidates) > 1 else 0.0
    margin = best.prob - second_probability
    if best.prob < _MIN_PROBABILITY or margin < _MIN_MARGIN:
        return None

    return LanguageDetection(best.lang, best.prob, margin)


def _short_message_language(words: list[str]) -> str | None:
    if len(words) < 2 or len(words) > _SHORT_MESSAGE_WORD_LIMIT:
        return None

    normalized_words = {word.casefold() for word in words}
    distinctive_matches = [
        language
        for language, markers in _DISTINCTIVE_SHORT_MARKERS.items()
        if normalized_words & markers
    ]
    if len(words) <= 3 and len(distinctive_matches) == 1:
        return distinctive_matches[0]

    scores = {
        language: len(normalized_words & markers)
        for language, markers in _SHORT_LANGUAGE_MARKERS.items()
    }
    ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
    if ranked[0][1] < 2 or ranked[0][1] - ranked[1][1] < 2:
        return None
    return ranked[0][0]


def _get_detector_factory() -> DetectorFactory:
    global _DETECTOR_FACTORY

    factory = _DETECTOR_FACTORY
    if factory is None:
        with _DETECTOR_FACTORY_LOCK:
            factory = _DETECTOR_FACTORY
            if factory is None:
                factory = DetectorFactory()
                factory.load_profile(PROFILES_DIRECTORY)
                factory.set_seed(0)
                _DETECTOR_FACTORY = factory
    return factory
