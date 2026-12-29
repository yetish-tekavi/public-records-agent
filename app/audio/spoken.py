"""Spoken-number handling for machine transcripts.

Speech recognizers write numbers inconsistently: ``609-555-0173``, ``609-5550173``, ``6, 0, 9, 5 ...`` or
``six oh nine five five five ...``. Presidio's phone recognizer only handles the first forms reliably, so for
audio transcripts this module adds a deterministic rule:

* ``digit_runs`` finds runs of digit tokens (digits, or the words zero/oh/one..nine) separated only by
  spaces, commas, periods or hyphens, and reports the digit string each run spells.
* ``detect_spoken_numbers`` reports a run of 10 digits (or 11 starting with 1) as a PHONE_NUMBER, and a run of
  exactly 7 digits as a possible local PHONE_NUMBER with a lower rule score (so it goes to a human). Spans that
  overlap an existing finding are left to that finding.
* It also reports a spoken IP address ("two zero three point zero point one one three point four five"): four or
  more number groups joined by "point" or "dot". Policy still decides what happens to it.
* ``unplanned_repeats`` finds other places in the transcript that spell the same digits as a span being
  redacted, in any written form, so a number said twice cannot be muted once and heard the second time.

Scores are fixed rule scores on the same scale as Presidio's pattern recognizers, not probabilities.
"""

from __future__ import annotations

import re

from app.schemas import SensitiveCategory, SensitiveDataFinding

DIGIT_WORDS = {"zero": "0", "oh": "0", "o": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
               "six": "6", "seven": "7", "eight": "8", "nine": "9"}
TOKEN = re.compile(r"[A-Za-z]+|\d+")
SEPARATOR = re.compile(r"[\s,.\-\u2013]*")
PHONE_RULE_SCORE = 0.6   # equals the redaction rules' minimum detection confidence: policy still decides
IP_RULE_SCORE = 0.6
LOCAL_RULE_SCORE = 0.45  # 7 digits could be many things; below the minimum, so a human must confirm
DETECTOR = "spoken-digits-rule"

_NUMBER = (r"(?:\d+|(?:zero|oh|o|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|"
           r"sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|double|triple)\b)")
_GROUP = rf"{_NUMBER}(?:[\s,\-\u2013]*(?:and\s+)?{_NUMBER})*"
_DOT = r"[\s,]*(?:\b(?:point|dot)\b|\.)[\s,]*"
SPOKEN_IP = re.compile(rf"(?<![A-Za-z0-9]){_GROUP}(?:{_DOT}{_GROUP}){{3,}}", re.IGNORECASE)


def digit_runs(text: str) -> list[tuple[int, int, str]]:
    """(start, end, digits) for each maximal run of digit tokens."""
    runs, current = [], None
    for m in TOKEN.finditer(text):
        value = m.group(0)
        digits = value if value.isdigit() else DIGIT_WORDS.get(value.lower())
        joined = current is not None and SEPARATOR.fullmatch(text[current[1] : m.start()]) is not None
        if digits is None:
            if current:
                runs.append(tuple(current))
            current = None
        elif joined:
            current = [current[0], m.end(), current[2] + digits]
        else:
            if current:
                runs.append(tuple(current))
            current = [m.start(), m.end(), digits]
    if current:
        runs.append(tuple(current))
    # A single word such as "one" or "oh" on its own is not a number worth tracking.
    return [r for r in runs if len(r[2]) >= 2 or text[r[0] : r[1]].isdigit()]


def spoken_ip_spans(text: str) -> list[tuple[int, int]]:
    """Spans of four or more number groups joined by "point"/"dot". Purely written forms are left to Presidio."""
    return [m.span() for m in SPOKEN_IP.finditer(text) if re.search(r"point|dot", m.group(0), re.IGNORECASE)]


def _all_digits(text: str) -> str:
    return "".join(t if t.isdigit() else DIGIT_WORDS.get(t.lower(), "") for t in TOKEN.findall(text))


def number_spans(text: str) -> list[tuple[int, int, str]]:
    """Digit runs, with each spoken IP address as one span instead of one run per group."""
    ips = spoken_ip_spans(text)
    runs = [r for r in digit_runs(text) if not any(s < r[1] and e > r[0] for s, e in ips)]
    return sorted([*runs, *((s, e, _all_digits(text[s:e])) for s, e in ips)])


def span_digits(text: str) -> str:
    return "".join(d for _, _, d in number_spans(text))


def detect_spoken_numbers(text: str, record_id: str | None, existing: list[SensitiveDataFinding]) -> list[SensitiveDataFinding]:
    found = []
    prefix = record_id or "TEXT"
    ips = set(spoken_ip_spans(text))
    for start, end, digits in number_spans(text):
        if any(f.start < end and f.end > start for f in existing):
            continue
        category, kind = SensitiveCategory.PHONE_NUMBER, f"{len(digits)}-digits"
        if (start, end) in ips:
            category, kind, score = SensitiveCategory.IP_ADDRESS, "ip-address", IP_RULE_SCORE
        elif len(digits) == 10 or (len(digits) == 11 and digits.startswith("1")):
            score = PHONE_RULE_SCORE
        elif len(digits) == 7:
            score = LOCAL_RULE_SCORE
        else:
            continue
        found.append(SensitiveDataFinding(
            finding_id=f"{prefix}-S{len(found) + 1:02d}", record_id=record_id, category=category,
            text=text[start:end], start=start, end=end, detector=f"{DETECTOR}:{kind}", confidence=score))
    return found


def unplanned_repeats(text: str, planned: list[tuple[int, int]]) -> list[str]:
    """Places that spell the same digits (4 or more) as a planned span but are not covered by any planned span."""
    problems = []
    targets = {span_digits(text[s:e]) for s, e in planned}
    targets = {t for t in targets if len(t) >= 4}
    for start, end, digits in number_spans(text):
        if any(t in digits for t in targets) and not any(s <= start and end <= e for s, e in planned):
            problems.append(f"[{start}:{end}] {text[start:end]!r} repeats a value being redacted but is not in the redaction plan")
    return problems
