"""Which language a place's own name is in, going by its country.

Google has no "the local name" field: Place Details answers in the language it
is asked for (English unless told otherwise). So to store a place under its
native name we ask a second time, in the main language of the country it is
in. Google falls back to the closest language it has when a place has no name
in that one, and says which language it answered in, so a wrong guess here
costs a call but never mislabels a name.

One language per country is a simplification. Where a country has several
(Switzerland, Belgium, Canada's Quebec) the commonest is used, and a place in
another part of it keeps whatever Google returns for that language.

Countries left out are ones where English is the language places are named in
(or the one Google has them in): the English answer is already the native one,
and no second call is made.
"""

from typing import Any

ENGLISH = "en"

# ISO 3166-1 alpha-2 country code -> the language code to ask Google in. All
# values are languages the Places API supports.
COUNTRY_LANGUAGES: dict[str, str] = {
    # East Asia
    "JP": "ja",
    "KR": "ko",
    "CN": "zh-CN",
    "TW": "zh-TW",
    "HK": "zh-HK",
    "MO": "zh-HK",
    "MN": "mn",
    # Southeast Asia
    "TH": "th",
    "VN": "vi",
    "ID": "id",
    "MY": "ms",
    "KH": "km",
    "LA": "lo",
    "MM": "my",
    # South Asia
    "NP": "ne",
    "BD": "bn",
    "LK": "si",
    # Central Asia and the Caucasus
    "KZ": "kk",
    "KG": "ky",
    "UZ": "uz",
    "GE": "ka",
    "AM": "hy",
    "AZ": "az",
    # Middle East and North Africa
    "TR": "tr",
    "IL": "iw",
    "IR": "fa",
    "SA": "ar",
    "AE": "ar",
    "QA": "ar",
    "BH": "ar",
    "KW": "ar",
    "OM": "ar",
    "JO": "ar",
    "LB": "ar",
    "EG": "ar",
    "MA": "ar",
    "TN": "ar",
    "DZ": "ar",
    # Western Europe
    "FR": "fr",
    "MC": "fr",
    "LU": "fr",
    "BE": "nl",
    "NL": "nl",
    "DE": "de",
    "AT": "de",
    "CH": "de",
    "LI": "de",
    "IT": "it",
    "SM": "it",
    "VA": "it",
    "ES": "es",
    "AD": "ca",
    "PT": "pt-PT",
    # Northern Europe
    "DK": "da",
    "SE": "sv",
    "NO": "no",
    "FI": "fi",
    "IS": "is",
    "EE": "et",
    "LV": "lv",
    "LT": "lt",
    # Central and Eastern Europe
    "PL": "pl",
    "CZ": "cs",
    "SK": "sk",
    "HU": "hu",
    "RO": "ro",
    "MD": "ro",
    "BG": "bg",
    "GR": "el",
    "CY": "el",
    "SI": "sl",
    "HR": "hr",
    "BA": "bs",
    "RS": "sr",
    "ME": "sr",
    "MK": "mk",
    "AL": "sq",
    "XK": "sq",
    "UA": "uk",
    "BY": "be",
    "RU": "ru",
    # Latin America
    "MX": "es",
    "GT": "es",
    "SV": "es",
    "HN": "es",
    "NI": "es",
    "CR": "es",
    "PA": "es",
    "CU": "es",
    "DO": "es",
    "CO": "es",
    "VE": "es",
    "EC": "es",
    "PE": "es",
    "BO": "es",
    "CL": "es",
    "AR": "es",
    "UY": "es",
    "PY": "es",
    "BR": "pt-BR",
    # Africa, where French or Portuguese is what places are named in
    "SN": "fr",
    "CI": "fr",
    "MG": "fr",
    "ET": "am",
    "MZ": "pt-PT",
    "AO": "pt-PT",
    "CV": "pt-PT",
    # French-speaking islands
    "PF": "fr",
    "NC": "fr",
    "RE": "fr",
    "GP": "fr",
    "MQ": "fr",
}


# Codes Google still uses that have a current BCP-47 form. Google is asked
# with its own code; what we store, and send to apps, is the current one,
# which is what a phone reports as its language.
_CURRENT_CODES = {"iw": "he"}


def normalise(language: str) -> str:
    """The code a language is stored under ("iw" is kept as "he")."""
    return _CURRENT_CODES.get(language, language)


def native_language(details: dict[str, Any]) -> str:
    """The language to ask for a Google place's native name in, from the
    country in its address components; English when the country is unknown or
    not listed. This is Google's code: `normalise` it before storing."""
    for component in details.get("addressComponents") or []:
        if "country" in (component.get("types") or []):
            return COUNTRY_LANGUAGES.get((component.get("shortText") or "").upper(), ENGLISH)
    return ENGLISH
