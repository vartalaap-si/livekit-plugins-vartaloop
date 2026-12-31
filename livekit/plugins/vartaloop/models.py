from typing import Literal

TTSModels = Literal["narad"]
"""The Vartaloop model family. ``narad`` is the current Hinglish / Indian-English model."""

TTSVoices = Literal[
    "saanvi",
    "sahil",
    "meera",
    "mahesh",
    "ananya",
    "arjun",
    "kiara",
    "kevin",
    "hx_bela",
    "hx_sahil",
    "x_becca",
    "x_stanley",
    "hx6_bela",
    "hx6_sahil",
    "hx6_meera_x",
    "hx6_meera_x_en",
]
"""A few of the voice ids. ``GET /v1/voices`` on the API lists every voice with its language,
gender, model and the expressions it carries; any id from that list is accepted.

The expressive voices take mood, sound and pause tags in the text (``<warm> … </warm>``,
``<laughs>``, ``<pause>``). They come in two naming schemes: the v5 voices are marked by a
**prefix** — ``hx_`` (Hinglish v5 Expressive) and ``x_`` (English (US) Expressive) — and the
v6 voices by a **suffix** — ``hx6_<name>_x`` (Hindi) and ``hx6_<name>_x_en`` (English). A plain
``hx6_<name>`` is the v6 model's neutral voice. The v6 (``hx6_``) voices are served only to an
admin-owned-org API key."""

TTSExpressions = Literal["neutral", "excited", "sad", "whisper"]
"""Expression of the delivery (the API's ``style`` field). ``neutral`` sends nothing and plays the
voice as is. A voice without the requested expression plays neutral; an unknown name is a 400.
On an expressive voice (``hx_…``, ``x_…``) it is sent as a mood tag, and any of the 82 moods
(``warm``, ``calm``, ``reassuring``, ``whispers``, ...) is accepted."""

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
