import json
import logging
import os.path
from collections import defaultdict
from enum import Enum
from json import JSONDecodeError
from pathlib import Path

from pydantic import BaseModel, Field

from consts import GameMode

logger = logging.getLogger(__name__)


def build_regex(start_group: str, middle_group: str, end_group: str) -> str:
    return rf'^({start_group})({middle_group})*({end_group})$'


ASCII_REGEX: str = build_regex('[a-z]', '[-]|[a-z]', '[a-z]')
FR_REGEX: str = build_regex('[a-zàâæçéèêîôœ]', '[-]|[a-zàâæçéèêëîïôœùûüÿ]', '[a-zàâæçéèêëîïôœùûüÿ]')
DE_REGEX: str = build_regex('[a-zäöü]', '[-]|[a-zäöüß]', '[a-zäöüß]')
NL_REGEX: str = build_regex('[a-záéíóú]', '[-]|[a-záéíóúèëïöüç]', '[a-záéíóúèëïöü]')
ES_REGEX: str = build_regex('[a-záéíóúñ]', '[-]|[a-záéíóúüñ]', '[a-záéíóú]')
PT_REGEX: str = build_regex('[a-záâãàçéêíóôõú]', '[-]|[a-záâãàçéêíóôõú]', '[a-záâãàçéêíóôõú]')
IT_REGEX: str = build_regex('[a-zàèéìíîòóùú]', '[-]|[a-zàèéìíîòóùú]', '[a-zàèéìíîòóùú]')
NN_REGEX: str = build_regex('[a-zæøåé]', '[-]|[a-zæøåé]', '[a-zæøåé]')  # north germanic (danish, norwegian)
SV_REGEX: str = build_regex('[a-zåäö]', '[-]|[a-zåäöé]', '[a-zåäöé]')
IS_REGEX: str = build_regex('[a-záéíóúýþæö]', '[-]|[a-záéíóúýþæöð]', '[a-záéíóúýþæöð]')  # icelandic
FI_REGEX: str = build_regex('[a-zäö]', '[-]|[a-zäö]', '[a-zäö]')  # finnish
PL_REGEX: str = build_regex('[a-ząćęłńóśźż]', '[-]|[a-ząćęłńóśźż]', '[a-ząćęłńóśźż]')
CS_REGEX: str = build_regex('[a-záčďéíňóřšťúýž]', '[-]|[a-záčďéěíňóřšťúůýž]', '[a-záčďéěíňóřšťůýž]')  # czech
SK_REGEX: str = build_regex('[a-záčďéíľňóôšťúýž]', '[-]|[a-záäčďéíĺľňóôŕšťúýž]', '[a-záäčďéíľňóšťúýž]')  # slovak
SL_REGEX: str = build_regex('[a-zčšž]', '[-]|[a-zčšž]', '[a-zčšž]')  # slovene
SS_REGEX: str = build_regex('[a-zčćđšž]', '[-]|[a-zčćđšž]','[a-zčćđšž]')  # croatian, bosnian, serbian
HU_REGEX: str = build_regex('[a-záéíóöőúüű]', '[-]|[a-záéíóöőúüű]', '[a-záéíóöőúüű]')
RO_REGEX: str = build_regex('[a-zăâîșț]', '[-]|[a-zăâîșț]', '[a-zăâîșț]')
TR_REGEX: str = build_regex('[a-zâçğıîöşûü]', '[-]|[a-zâçğıîöşûü]', '[a-zâçğıîöşûü]')

LANGUAGES_DIRECTORY = Path('languages')
DEFAULT_THRESHOLD_NORMAL = 0.005
DEFAULT_THRESHOLD_HARD = 0.05
REJECTED_TOKEN_SCORE = 0.0
AVERAGE_TOKEN_SCORE = 1.0

DEFAULT_FIRST_TOKEN_SCORES: dict[GameMode, defaultdict[str, float]] = {
    GameMode.NORMAL: defaultdict(lambda: AVERAGE_TOKEN_SCORE),
    GameMode.HARD: defaultdict(lambda: AVERAGE_TOKEN_SCORE),
}

class LanguageInfo(BaseModel):
    code: str = Field(max_length=2, min_length=2) # set 1 ISO-639-1
    code_long: str = Field(max_length=3, min_length=3) # set 3 ISO-639-3
    allowed_word_regex: str
    has_capitalized_common_nouns: bool = Field(default=False)
    alternative_lookup_codes: list[str] = Field(default_factory=list)
    first_token_scores: dict[GameMode, defaultdict[str, float]] = Field(
        default_factory=lambda data: load_token_scores_from_json(data['code'])
    )
    score_threshold: dict[GameMode, float] = Field(default={
        GameMode.NORMAL: DEFAULT_THRESHOLD_NORMAL,
        GameMode.HARD: DEFAULT_THRESHOLD_HARD
    })


def load_token_scores_from_json(language_code: str) -> dict[GameMode, defaultdict[str, float]]:
    file_path = LANGUAGES_DIRECTORY / f'scores_{language_code}.json'
    try:
        if os.path.exists(file_path):
            with open(file_path, 'r', encoding='utf-8') as f:
                content: dict = json.load(f)
                assert isinstance(content, dict)

                return {
                    game_mode: defaultdict(lambda: REJECTED_TOKEN_SCORE, content[str(game_mode.value)]) for game_mode in GameMode
                }
        else:
            logger.warning(f'token score file {file_path} not found, using default scores as fallback')
            return {
                game_mode: DEFAULT_FIRST_TOKEN_SCORES[game_mode] for game_mode in GameMode
            }
    except (KeyError, AttributeError, ValueError, AssertionError, JSONDecodeError):
        logger.warning(f'there was an error loading data from {file_path}, using default scores as fallback')
        return {
            game_mode: DEFAULT_FIRST_TOKEN_SCORES[game_mode] for game_mode in GameMode
        }


class Language(Enum):
    """
    An enumeration of the languages supported by the bot.
    """
    # Latin script
    ENGLISH = LanguageInfo(code='en', code_long='eng', allowed_word_regex=ASCII_REGEX)
    FRENCH = LanguageInfo(code='fr', code_long='fra', allowed_word_regex=FR_REGEX)
    GERMAN = LanguageInfo(code='de', code_long='deu', allowed_word_regex=DE_REGEX, has_capitalized_common_nouns=True)
    DUTCH = LanguageInfo(code='nl', code_long='nld', allowed_word_regex=NL_REGEX)
    SPANISH = LanguageInfo(code='es', code_long='spa', allowed_word_regex=ES_REGEX)
    PORTUGUESE = LanguageInfo(code='pt', code_long='por', allowed_word_regex=PT_REGEX)
    ITALIAN = LanguageInfo(code='it', code_long='ita', allowed_word_regex=IT_REGEX)
    DANISH = LanguageInfo(code='da', code_long='dan', allowed_word_regex=NN_REGEX)
    NORWEGIAN = LanguageInfo(code='no', code_long='nor', allowed_word_regex=NN_REGEX)
    SWEDISH = LanguageInfo(code='sv', code_long='swe', allowed_word_regex=SV_REGEX)
    ICELANDIC = LanguageInfo(code='is', code_long='isl', allowed_word_regex=IS_REGEX)
    FINNISH = LanguageInfo(code='fi', code_long='fin', allowed_word_regex=FI_REGEX, alternative_lookup_codes=['en'])
    POLISH = LanguageInfo(code='pl', code_long='pol', allowed_word_regex=PL_REGEX)
    CZECH = LanguageInfo(code='cs', code_long='ces', allowed_word_regex=CS_REGEX)
    SLOVAK = LanguageInfo(code='sk', code_long='slk', allowed_word_regex=SK_REGEX)
    SLOVENE = LanguageInfo(code='sl', code_long='slv', allowed_word_regex=SL_REGEX)
    CROATIAN = LanguageInfo(code='hr', code_long='hrv', allowed_word_regex=SS_REGEX)
    BOSNIAN = LanguageInfo(code='bs', code_long='bos', allowed_word_regex=SS_REGEX)
    SERBO_CROATIAN = LanguageInfo(code='sh', code_long='hbs', allowed_word_regex=SS_REGEX)
    HUNGARIAN = LanguageInfo(code='hu', code_long='hun', allowed_word_regex=HU_REGEX)
    ROMANIAN = LanguageInfo(code='ro', code_long='ron', allowed_word_regex=RO_REGEX)
    TURKISH = LanguageInfo(code='tr', code_long='tur', allowed_word_regex=TR_REGEX)
    INDONESIAN = LanguageInfo(code='id', code_long='ind', allowed_word_regex=ASCII_REGEX)

    @classmethod
    def from_language_code(cls, code: str):
        matches = [e for e in cls if e.value.code == code]
        if matches:
            return matches[0]
        else:
            raise ValueError(f'no language found for code "{code}"')

    @classmethod
    def from_name(cls, name: str):
        matches = [e for e in cls if e.display_name.lower() == name.lower()]
        if matches:
            return matches[0]
        else:
            raise ValueError(f'no language found for name "{name}"')

    @classmethod
    def from_language_code_or_name(cls, code_or_name: str):
        try:
            return cls.from_language_code(code_or_name.lower())
        except ValueError:
            pass

        try:
            return cls.from_name(code_or_name.lower())
        except ValueError:
            pass

        raise ValueError(f'no language found for code or name "{code_or_name}"')

    @property
    def display_name(self):
        """
        Converts the enum name (expected to be SCREAMING_SNAKE_CASE) to Pascal-Kebab-Case.
        :return: display name of enum member
        """
        return '-'.join([p.capitalize() for p in self.name.split('_')])

    @property
    def alternative_lookup_languages(self):
        """
        Some languages have a limited corpus, but some missing words might appear in foreign language corpora. Those are
        usually composite words, that are constructed from words that already exist in the corpus, but the composite is
        not. In some cases, such composite words might exist in a different corpus, e.g. in the English one, because the
        English Wiktionary also contains many foreign words, that do not even appear in the actual languages Wiktionary
        itself.
        :return: collection of languages for an alternative validity lookup
        """
        return [Language.from_language_code(code) for code in self.value.alternative_lookup_codes]
