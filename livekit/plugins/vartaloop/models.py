from typing import Literal

STTLanguages = Literal["hi", "en", "auto"]
"""Language of the speech: ``hi`` Hindi and Hinglish, ``en`` English, ``auto`` whichever is spoken."""

STTScripts = Literal["native", "roman", "deva"]
"""How a transcript is written: ``native`` Hindi in Devanagari and English in Latin letters,
``roman`` everything in Latin letters, ``deva`` everything in Devanagari."""

STTExpect = Literal["free", "digits", "amount", "date", "time"]
"""What the user is asked for, which decides how numbers are written."""

TTSModels = Literal["narad"]
"""The Vartaloop model family, for telemetry: the voice picks the model on the server."""

TTSVoices = Literal[
    "saanvi",
    "sahil",
    "meera",
    "mahesh",
    "ananya",
    "arjun",
    "kiara",
    "kevin",
    "hx6_bela",
    "hx6_sahil",
    "x_becca",
    "x_stanley",
]
"""A few of the voice ids. ``GET /v1/voices`` on the API lists every voice of the key with its
language, gender and the expressions it carries; any id from that list is accepted.

The voices starting ``hx6_`` (Hinglish v6), ``x_`` (English (US)) and ``hx_`` (Hinglish v5, which
v6 replaces) are expressive: they take mood, sound and pause tags in the text
(``<cheerful> … </cheerful>``, ``<laughs>``, ``<pause>``)."""

TTSExpressions = Literal["neutral", "excited", "sad", "whisper"]
"""Expression of the delivery (the API's ``style`` field). ``neutral`` sends nothing and plays the
voice as is. A voice without the requested expression plays neutral; any other name is refused.
On an expressive voice it is sent as a mood tag, and any mood is accepted (``friendly``,
``soothing``, ``whispers``, ...)."""

TTSDigits = Literal["auto", "hi", "mixed", "en"]
"""How digits are read in Hinglish text: ``hi`` Hindi number words, ``mixed`` codes/OTPs/phones in
English digit names with amounts in Hindi, ``en`` English number words with Indian grouping,
``auto`` picks ``en`` when the text has Latin words and ``hi`` otherwise. English voices ignore it."""

TTSProfiles = Literal["default", "telephony"]
"""Output chain profile. ``telephony`` adds a 300 Hz high-pass, a presence lift and a de-esser tuned
for 8 kHz mu-law / PSTN delivery."""

TTSRomanHindi = Literal["auto", "off"]
"""Typed Roman Hindi: ``auto`` (server default) reads "aapka order kal aayega" as Hindi, ``off``
reads Latin words as written."""
