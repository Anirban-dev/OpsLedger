"""Blocks a reply whose citations or numbers don't match the evidence gathered by the tools.

For every line of the reply:
  - each citation must point at a section or order that was really looked up in this conversation
  - each amount, percentage or duration must appear in a source cited on that same line
It cannot judge a claim that has no number, so prompts and evals still matter there.
"""
import re

from .rules import inr

CITATION = re.compile(r"[A-Z]{3} §\d+|ORD-\d{4}")
_WORDS = {w: str(n) for n, w in enumerate(
    "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen".split(), 1)} | {"thirty": "30", "sixty": "60"}
_UNIT = r"(?:business |working |calendar )?(day|hour|week|month|year)s?\b"
_SAYS_PAID = re.compile(r"\b(refund|payment|money|order)\b[^.\n]{0,40}\b(has been|have been|is now) (issued|processed|sent|paid|refunded|cancelled)"
                        r"|\bI(?:'ve| have) (?:now |just )?(refunded|issued|paid|processed|cancelled)", re.I)


def numbers(text: str) -> set[str]:
    """'₹4,499.10, a 10% fee after 14 days' -> {'₹4,499.10', '10%', '14 day'}"""
    text = re.sub(r"\b(" + "|".join(_WORDS) + r")(?=[\s-](?:business |working |calendar )?(?:day|hour|week|month|year))",
                  lambda m: _WORDS[m[1].lower()], text, flags=re.I)
    found = set()
    for a, b in re.findall(r"(?:₹|Rs\.?|INR)\s?(\d[\d,]*(?:\.\d+)?)|(\d[\d,]*(?:\.\d+)?) rupees", text):
        found.add(inr(round(float((a or b).replace(",", "")) * 100)))
    for n in re.findall(r"(\d+(?:\.\d+)?)\s?(?:%|percent)", text):
        found.add(f"{float(n):g}%")
    for low, high, unit in re.findall(r"(\d+)(?:\s?(?:-|–|to)\s?(\d+))?[\s-]?" + _UNIT, text):
        found.update(f"{int(n)} {unit}" for n in (low, high) if n)
    return found


def check(reply: str, evidence: dict[str, str], refund_done: bool = False) -> list[str]:
    problems = []
    for line in reply.splitlines():
        cited = {label for bracket in re.findall(r"\[([^\]]+)\]", line) for label in CITATION.findall(bracket)}
        for label in sorted(cited - evidence.keys()):
            problems.append(f"[{label}] is cited but was never looked up")
        claimed = numbers(line)
        if claimed and not cited:
            problems.append(f"no citation on the line that says {', '.join(sorted(claimed))}")
        elif claimed:
            supported = numbers("\n".join(evidence.get(label, "") for label in cited))
            for n in sorted(claimed - supported):
                problems.append(f"{n} does not appear in {', '.join(sorted(cited))}")
    if _SAYS_PAID.search(reply) and not refund_done:
        problems.append("it says a refund or cancellation already happened, but nothing was executed")
    return problems
