"""Mechanical checks of a finished deep-research branch against main, before it is merged.

What a script can decide on its own: which records changed outside the research's reach, which old values
vanished without a trace in a NOTE, where a corrected value still stands elsewhere in the tree, rows taken out
of the coordinate table, the Transkribus count, the account in the report heading and the queue against the
report. Whether a reading is right or a word on the certainty scale fits stays with the reviewing agent.
"""

from __future__ import annotations

import datetime as dt
import difflib
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from lineage import settings
from lineage.coordinates import TABLE
from lineage.gedcom import parse
from lineage.i18n import t
from lineage.queue import LEGACY_COLUMNS, LIVING_CUTOFF_YEAR, possibly_living
from lineage.verify import _REREAD

_RECORD = re.compile(r"^0 @([^@]+)@ ")
_POINTER = re.compile(r"@([IF]\d+)@")
_ID = re.compile(r"\b([IF]\d+)\b")
_VALUE_TAGS = ("DATE", "PLAC", "NAME", "GIVN", "SURN")
_DERIVED = re.compile(
    r"identificatie|identiteit|berust|kenmerk|geen andere|identification|identity|rests on|characteristic|no other",
    re.IGNORECASE,
)
# A sentence that anchors the identity in a record naming the parents is not a derived identity.
_PARENTS_NAMED = re.compile(
    r"beide ouders|vader en moeder|ouders genoemd|both parents|father and mother|parents named",
    re.IGNORECASE,
)
_PROVEN = re.compile(r"\b(?:bewezen|proven)\b", re.IGNORECASE)
_NOT_PROVEN = re.compile(r"\bniet bewezen\b|\bnot proven\b|\bonbewezen\b|\bunproven\b", re.IGNORECASE)
_NAMES_RELATION = re.compile(
    r"\bnoem(?:t|en|de|den)\b|verwantschap|\bnames?\b|\bnamed\b|relationship", re.IGNORECASE
)
_QUOTE = re.compile(r'["“„]([^"“”„]{20,})["”]')
_SHORT_QUOTE = re.compile(r'["“„]([^"“”„]{12,})["”]')
_HELPER_READING = re.compile(
    r"alleen door (?:de |een )?hulpagent|lezing (?:van )?(?:de |een )?hulpagent|volgens de hulpagent"
    r"|hulpagent(?:en)?[^.;]{0,40}niet (?:door mij |zelf )?nagelezen"
    r"|only (?:by |read by )?(?:the |a )?helper agent|reading (?:by |of )?(?:the |a )?helper agent"
    r"|according to the helper agent|helper agents?[^.;]{0,40}not (?:re-?read |checked )(?:by me |myself )?",
    re.IGNORECASE,
)
_RESERVATION = re.compile(
    r"onzeker|mogelijk|vermoedelijk|waarschijnlijk|hulpagent|niet zeker|niet nagelezen|lijkt"
    r"|uncertain|possibl[ey]|presum(?:abl[ey]|ed)|probabl[ey]|helper agent|not certain|not re-?read|seems|appears",
    re.IGNORECASE,
)
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"“„(])")
_ABBREVIATION = re.compile(
    r"(?:\b(?:inv|fol|fo|nr|nrs|no|art|ca|wed|vgl|cf|pp|pag|blz|reg|toeg|resp|bijv|ong|jr|sr|mr|dr|ds|st|vol)"
    r"|\b(?:o\.a|d\.w\.z|i\.p\.v|e\.a|z\.g\.n)|(?<![\w.])[A-Z])\.$",
    re.IGNORECASE,
)


class _SentenceSplitter:
    """Sentence split that does not cut after an archive abbreviation: "RAT 2002 inv. 28" is one sentence,
    and splitting there made the dropped-NOTE check report sentences the record still carries."""

    def split(self, text: str, maxsplit: int = 0) -> list[str]:
        parts: list[str] = []
        for part in _SENTENCE_BREAK.split(text):
            if parts and _ABBREVIATION.search(parts[-1]) and not (maxsplit and len(parts) > maxsplit):
                parts[-1] += " " + part
            else:
                parts.append(part)
        if maxsplit and len(parts) > maxsplit + 1:
            parts[maxsplit:] = [" ".join(parts[maxsplit:])]
        return parts


_SENTENCE = _SentenceSplitter()
_OFF_SCALE = re.compile(
    r"\b(aantoonbaar|vrijwel zeker|bijna zeker|ongetwijfeld|zonder twijfel"
    r"|demonstrabl[ey]|almost certain(?:ly)?|nearly certain|undoubtedly|without (?:a )?doubt)\b",
    re.IGNORECASE,
)
# The scale below "proven": "proven" is left out because a sentence often proves one thing (the parents) and
# grades another (a brother's child), which would give false alarms.
_GRADES = {
    "waarschijnlijk": "probable", "probable": "probable", "probably": "probable",
    "vermoedelijk": "presumed", "presumably": "presumed", "presumed": "presumed",
    "mogelijk": "possible", "possible": "possible", "possibly": "possible",
}  # fmt: skip
_GRADE = re.compile(r"\b(" + "|".join(_GRADES) + r")\b", re.IGNORECASE)
_NOT_A_GRADE = re.compile(
    r"\b(?:niet|zo|waar|indien|zoveel|zo veel) mogelijk\b|\bmogelijk (?:nog )?(?:in )?leven\w*|\bmogelijk levend"
    r"|\b(?:if|where|as \w+ as|not) possible\b|\bpossibly (?:still )?(?:living|alive)",
    re.IGNORECASE,
)
_UNREAD = re.compile(
    r"\bongelezen\b|\bniet (?:gelezen|ingezien|doorzocht|doorgebladerd)\b"
    r"|\bunread\b|\bnot (?:yet )?(?:read|searched|browsed)\b",
    re.IGNORECASE,
)
_SUPERSEDED = re.compile(
    r"achterhaald|superseded|niet online|not online|niet gescand|not scanned|niet gedigitaliseerd|not digiti[sz]ed",
    re.IGNORECASE,
)
_INDEX_OR_HELPER_READING = re.compile(
    r"lezing (?:van )?(?:de |een )?hulpagent|gelezen door (?:de |een )?hulpagent|alleen (?:de )?index|scan niet gelezen"
    r"|helper reading|reading (?:by |of )?(?:the |a )?helper agent|read by (?:the |a )?helper agent"
    r"|index only|only the index|scan not read",
    re.IGNORECASE,
)
_MAX_LINE = 255
_HTR_COUNT = re.compile(
    r"(\d+)\s+(?:Transkribus[- ])?(?:herkenning|recognitions?)"
    r"|(?:herkenningen|recognitions?)\b[^\n\d]{0,40}?(\d+)",
    re.IGNORECASE,
)


@dataclass
class Outcome:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def text(self) -> str:
        lines = [f"ERROR: {m}" for m in self.errors] + [f"WARNING: {m}" for m in self.warnings]
        return "\n".join(lines) if lines else t("no mechanical findings")


def records(text: str) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in text.lstrip("\ufeff").replace("\r\n", "\n").split("\n"):
        if m := _RECORD.match(line):
            current = found.setdefault(m.group(1), [])
        elif line.startswith("0 "):
            current = None
            continue
        if current is not None:
            current.append(line)
    return found


def _joined_notes(lines: list[str]) -> str:
    """All NOTE text of a record with CONC/CONT glued back, to search old values in."""
    out, in_note, level = [], False, 0
    for line in lines:
        lvl, _, rest = line.partition(" ")
        tag, _, value = rest.partition(" ")
        if tag == "NOTE":
            in_note, level = True, int(lvl)
            out.append("\n" + value)
        elif in_note and tag in ("CONC", "CONT") and int(lvl) == level + 1:
            out.append(value if tag == "CONC" else "\n" + value)
        else:
            in_note = False
    return "".join(out)


def out_of_reach(old: str, new: str, pid: str, id_block: str) -> list[str]:
    """Changed or removed records the research may not touch: allowed are the person, his families,
    the members of those families and new records in his own ID block."""
    before, after = records(old), records(new)
    tree = parse(new)
    person = tree.persons.get(pid)
    allowed = {pid}
    if person:
        for fid in person.child_of + person.spouse_in:
            allowed.add(fid)
            if fam := tree.families.get(fid):
                allowed.update(fam.partners, fam.children)
    low, _, high = id_block.partition("-")

    def in_block(xref: str) -> bool:
        number = xref[1:]
        return bool(low and number.isdigit() and int(low) <= int(number) <= int(high or low))

    outside = []
    for xref in sorted(set(before) | set(after)):
        if before.get(xref) == after.get(xref) or xref in allowed or in_block(xref):
            continue
        if xref not in before and xref.startswith(("OA", "S")):
            continue
        outside.append(xref)
    return outside


def vanished_values(old: str, new: str) -> list[tuple[str, str]]:
    """Removed DATE/PLAC/NAME values that no NOTE of the record mentions any more: a correction must keep the
    old value ("was ...")."""
    before, after = records(old), records(new)
    found = []
    for xref, lines in before.items():
        if xref not in after or after[xref] == lines:
            continue
        new_set = set(after[xref])
        notes = _joined_notes(after[xref])
        for line in lines:
            if line in new_set:
                continue
            parts = line.split(" ", 2)
            if len(parts) < 3 or parts[1] not in _VALUE_TAGS:
                continue
            # For a name, the given names carry the correction; the surname is often unchanged.
            value = (parts[2].split("/")[0] if parts[1] == "NAME" else parts[2]).strip()
            if value and value not in notes and value not in "\n".join(after[xref]).replace("/", ""):
                found.append((xref, line))
    return found


def vanished_metadata(old: str, new: str) -> list[tuple[str, str]]:
    """Level-1 program tags (_UPD, _UID, ...) dropped from a record that still exists: rewriting a record must
    not lose what the exporting program put there."""
    before, after = records(old), records(new)
    return [(xref, line) for xref, lines in before.items() if xref in after
            for line in lines if line.startswith("1 _") and line not in after[xref]]


_HTML = re.compile(r"<[^>]+>")
_MIN_NOTE_WORDS = 8


def _note_sentences(text: str) -> list[str]:
    return [
        s for line in _HTML.sub(" ", text).splitlines() for part in _SENTENCE.split(line)
        if len(s := " ".join(part.split())) and len(s.split()) >= _MIN_NOTE_WORDS
    ]


def _plain(text: str) -> str:
    return " ".join(_HTML.sub(" ", text).split()).casefold()


def dropped_note_sentences(old: str, new: str, report: str = "") -> list[tuple[str, str]]:
    """Sentences of a NOTE that a changed record no longer carries anywhere, in no other NOTE or PAGE of the
    record either, and that the report does not mention: a rewritten NOTE dropped the division of 1776 and the
    soundings of 1755-1758 without a word under Removed."""
    before, after = records(old), records(new)
    seen = _plain(report)
    found = []
    for xref, lines in before.items():
        if xref not in after or after[xref] == lines:
            continue
        kept = [_plain(s) for s in _note_sentences(_joined_notes(after[xref]))]
        every_line = _plain(_joined_notes([ln for ln in after[xref] if ln.split(" ", 2)[1:2] != ["NOTE"]])
                            + " " + " ".join(ln.split(" ", 2)[2] for ln in after[xref] if ln.count(" ") >= 2))
        for sentence in _note_sentences(_joined_notes(lines)):
            plain = _plain(sentence)
            if plain in every_line or plain in seen:
                continue
            if any(difflib.SequenceMatcher(None, plain, k).ratio() >= 0.6 for k in kept):
                continue
            if _words_carried(plain, " ".join(kept) + " " + every_line):
                continue
            found.append((xref, sentence))
    return found


_NEGATIONS = {"niet", "geen", "not", "no", "nooit", "never"}
_CONTENT_WORD = re.compile(r"\d[\d-]*|\w{4,}|\b(?:niet|geen|not|no|nooit|never)\b")


def _words_carried(sentence: str, text: str) -> bool:
    """A sentence rewritten into a longer one: five times its words, dates and negations all stood in the
    record again, in another order, and the warning was a false alarm."""
    words = _CONTENT_WORD.findall(sentence)
    have = set(_CONTENT_WORD.findall(text))
    if len(words) < 4 or any(w not in have for w in words if w[0].isdigit() or w in _NEGATIONS):
        return False
    return sum(w in have for w in words) >= 0.85 * len(words)


_REMOVED_HEADING = re.compile(r"^##\s+(?:removed|verwijderd)\b", re.I)
_NOTHING = frozenset({"", "nothing", "none", "niets", "geen", "n/a", "-", "—"})


def says_nothing_removed(report: str) -> bool:
    """The report's Removed section (its subsections included) says only "Nothing"."""
    body, inside = [], False
    for line in report.splitlines():
        if line.startswith("## "):
            if inside:
                break
            inside = bool(_REMOVED_HEADING.match(line))
        elif inside and not line.startswith("#"):
            body.append(line.strip(" -*_.").casefold())
    return inside and all(b in _NOTHING for b in body)


_EXACT_DATE = re.compile(r"^(\d{1,2}) ([A-Z]{3}) (\d{4})$")
_MONTHS = {m: i for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1)}
_CALENDAR_ESCAPE = re.compile(r"@#D[A-Z ]+@\s*")
_MIN_CHILD_GAP_DAYS = 270


def _exact_date(raw: str) -> dt.date | None:
    m = _EXACT_DATE.match(_CALENDAR_ESCAPE.sub("", raw.upper()).strip())
    if not m or m.group(2) not in _MONTHS:
        return None
    try:
        return dt.date(int(m.group(3)), _MONTHS[m.group(2)], int(m.group(1)))
    except ValueError:
        return None


def _christening_date(person) -> tuple[dt.date, str] | None:
    for tags in (("CHR", "BAPM"), ("BIRT",)):
        for event in person.events:
            if event.tag in tags and event.date and (day := _exact_date(event.date.raw)):
                return day, event.date.raw
    return None


def close_christenings(old: str, new: str) -> list[tuple[str, str, str, str, str, int]]:
    """(family, child, date, child, date, days) for children of a new or changed family whose exact baptism
    (or birth) dates lie 1 to 269 days apart: a mother cannot bear two children that close, so these are two
    mothers, a misread date or a wrongly linked child (a review missed baptisms 26-9-1723 and 9-2-1724)."""
    before = records(old)
    after = records(new)
    touched = {x for x, lines in after.items() if x in before and before[x] != lines or x not in before}
    tree = parse(new)
    found = []
    for fid in sorted(touched & tree.families.keys()):
        children = [(child, c) for child in tree.children(tree.families[fid]) if (c := _christening_date(child))]
        children.sort(key=lambda x: x[1][0])
        for (a, (day_a, raw_a)), (b, (day_b, raw_b)) in zip(children, children[1:]):
            gap = (day_b - day_a).days
            if 0 < gap < _MIN_CHILD_GAP_DAYS:
                found.append((fid, f"{a.name} ({a.id})", raw_a, f"{b.name} ({b.id})", raw_b, gap))
    return found


_TITLE_YEAR = re.compile(r"(?<!\d)(1\d{3}|20\d{2})(?!\d)")
# A qualifier anywhere earlier in the parenthesis covers a whole range ("ca. 1640-1655", "tussen 1750 en 1760").
_QUALIFIER = re.compile(
    r"\bca\.?|\bcirca\b|\bomstreeks\b|\brond\b|\bvóór\b|\bvoor\b|\bna\b|\bná\b|\btussen\b|\buiterlijk\b"
    r"|\bwaarschijnlijk\b|\bvermoedelijk\b|\bmogelijk\b|\bbefore\b|\bafter\b|\babout\b|\bbetween\b"
    r"|\bc\.|\bleefde\b|\blevend\b|\bgeleefd\b|\bof\s*$",
    re.IGNORECASE,
)
_GROUNDED_EVENTS = ("BIRT", "CHR", "BAPM", "DEAT", "BURI")


def ungrounded_title_years(ged_new: str, pid: str, story: str) -> list[str]:
    """Years in the heading of the life story that no birth, baptism, death or burial date of the person
    carries and that the title does not mark as uncertain (four rounds put a death year in the title that
    only stood as 'probably' in a NOTE)."""
    person = parse(ged_new).persons.get(pid)
    title = next((ln[2:].strip() for ln in story.splitlines() if ln.startswith("# ")), "")
    if not person or not title:
        return []
    grounded = {
        m.group(0) for event in person.events if event.tag in _GROUNDED_EVENTS and event.date
        for m in _TITLE_YEAR.finditer(event.date.raw)
    }
    found = []
    for m in _TITLE_YEAR.finditer(title):
        before = title[: m.start()]
        uncertain = _QUALIFIER.search(before[before.rfind("(") + 1:]) or re.match(r"[?/]|\s+of\b", title[m.end():]) or before.endswith("/")
        if m.group(1) in grounded or uncertain:
            continue
        if m.group(1) not in found:
            found.append(m.group(1))
    return found


def _events(lines: list[str]) -> list[tuple[str, str, str]]:
    """(tag or TYPE, DATE, PLAC) per level-1 event."""
    found, tag, date, plac = [], "", "", ""
    for line in lines + ["1 END"]:
        if line.startswith("1 "):
            if tag and date:
                found.append((tag, date, plac))
            tag, date, plac = line.split(" ")[1], "", ""
        elif line.startswith("2 TYPE "):
            tag = line[7:]
        elif line.startswith("2 DATE "):
            date = line[7:]
        elif line.startswith("2 PLAC "):
            plac = line[7:]
    return found


def old_values_elsewhere(old: str, new: str) -> list[tuple[str, str]]:
    """Events whose date the branch corrected, which other records still carry with the old date (same event
    type and place): the same act copied to a spouse or child, now out of step."""
    before, after = records(old), records(new)
    corrected = set()
    for xref, lines in before.items():
        if xref in after and after[xref] != lines:
            corrected |= set(_events(lines)) - set(_events(after[xref]))
    found = []
    for xref, lines in after.items():
        if before.get(xref) != lines:
            continue
        for ev in set(_events(lines)) & corrected:
            found.append((xref, f"{ev[0]} {ev[1]} {ev[2]}".strip()))
    return sorted(found)


def _famc_blocks(lines: list[str]) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in lines:
        if line.startswith("1 FAMC "):
            current = found.setdefault(line[7:].strip("@ "), [])
        elif line.startswith("1 "):
            current = None
        elif current is not None:
            current.append(line)
    return found


def _link_lines(lines: list[str], fam: str) -> list[str]:
    """The person's own NOTEs and the FAMC block of this link: an identification in the NOTE of an
    event (a baptism, a division) reasons about that event, not about the parent link."""
    out: list[str] = []
    keep = False
    for line in lines:
        if line.startswith("1 "):
            keep = line.startswith("1 NOTE") or line == f"1 FAMC @{fam}@"
        if keep:
            out.append(line)
    return out


def _argued_proven(block: list[str]) -> bool:
    """The link's own NOTE opens with "proven" and cites a record naming the relationship, under a source of
    QUAY 2 or 3: the leader made the case A or proven call on purpose and the reviewing agent weighs it. Five
    rounds in a row the warning was a false alarm on exactly such links."""
    note = _joined_notes(block).strip()
    first = _SENTENCE.split(note, 1)[0]
    return (
        any(line in ("3 QUAY 2", "3 QUAY 3") for line in block)
        and bool(_PROVEN.search(first)) and not _NOT_PROVEN.search(first)
        and bool(_NAMES_RELATION.search(note))
    )


def derived_links(old: str, new: str) -> list[tuple[str, str]]:
    """New FAMC links presented as proven (no QUAY 1 under the link) while a NOTE of the child reasons its
    identity from traits: that is case A of a probable link and needs the marking and a decision."""
    before, after = records(old), records(new)
    found = []
    for xref, lines in after.items():
        old_blocks = _famc_blocks(before.get(xref, []))
        for fam, block in _famc_blocks(lines).items():
            if fam in old_blocks or "3 QUAY 1" in block or _argued_proven(block):
                continue
            sentences = _SENTENCE.split(_joined_notes(_link_lines(lines, fam)))
            if any(_DERIVED.search(s) and not _PARENTS_NAMED.search(s) for s in sentences):
                found.append((xref, fam))
    return found


def unsourced_links(old: str, new: str) -> list[tuple[str, str]]:
    """New FAMC links without a SOUR under the link: the record that carries the link then only stands in a
    NOTE, and verify cannot check it."""
    before, after = records(old), records(new)
    found = []
    for xref, lines in after.items():
        old_blocks = _famc_blocks(before.get(xref, []))
        for fam, block in _famc_blocks(lines).items():
            if fam not in old_blocks and not any(line.startswith("2 SOUR") for line in block):
                found.append((xref, fam))
    return found


def unmarked_links(old: str, new: str) -> list[tuple[str, str]]:
    """New FAMC links whose sources are all QUAY 2: neither proven (QUAY 3) nor marked as a probable link
    (QUAY 1 with a decision of the user). One round linked a daughter so, with "QUAY 2" in the report where a
    word of the scale belonged."""
    before, after = records(old), records(new)
    found = []
    for xref, lines in after.items():
        old_blocks = _famc_blocks(before.get(xref, []))
        for fam, block in _famc_blocks(lines).items():
            quays = {line for line in block if line.startswith("3 QUAY ")}
            if fam not in old_blocks and quays == {"3 QUAY 2"}:
                found.append((xref, fam))
    return found


def _level(line: str) -> int | None:
    head = line.split(" ", 1)[0]
    return int(head) if head.isdigit() else None


def _level_one_blocks(lines: list[str]) -> list[list[str]]:
    blocks: list[list[str]] = []
    for line in lines:
        if _level(line) is None:
            continue
        if line.startswith("1 "):
            blocks.append([])
        if blocks:
            blocks[-1].append(line)
    return blocks


def _citations(block: list[str]) -> list[tuple[str, ...]]:
    """Every SOUR with its sub-lines, at any depth."""
    found = []
    for i, line in enumerate(block):
        lvl, rest = _level(line), line.partition(" ")[2]
        if lvl is not None and rest.startswith("SOUR "):
            end = next((j for j in range(i + 1, len(block)) if (_level(block[j]) or 0) <= lvl), len(block))
            found.append(tuple(block[i:end]))
    return found


def flag_with_date(old: str, new: str) -> list[tuple[str, str]]:
    """New or changed events written as "1 <TAG> Y" with a DATE under them: the Y flag means "happened, date
    unknown" and is only valid without a date."""
    before = records(old)
    found = []
    for xref, lines in records(new).items():
        old_blocks = {tuple(b) for b in _level_one_blocks(before.get(xref, []))}
        for block in _level_one_blocks(lines):
            flagged = block[0].endswith(" Y") and block[0].count(" ") == 2
            if flagged and tuple(block) not in old_blocks and any(line.startswith("2 DATE ") for line in block):
                found.append((xref, block[0].split(" ")[1]))
    return found


def quay3_on_unread_citation(old: str, new: str) -> list[str]:
    """New QUAY 3 citations in an event or FAMC block (or the citation itself) that call the reading a helper
    agent's or the index's, without the lead's reread marker: proven needs the scan read by the lead."""
    before = records(old)
    found = []
    for xref, lines in records(new).items():
        old_citations = {c for b in _level_one_blocks(before.get(xref, [])) for c in _citations(b)}
        for block in _level_one_blocks(lines):
            text = _joined_notes(block) + "\n" + "\n".join(block)
            if not _INDEX_OR_HELPER_READING.search(text) or _REREAD.search(text):
                continue
            if any(f"{_level(c[0]) + 1} QUAY 3" in c and c not in old_citations for c in _citations(block)):
                found.append(xref)
                break
    return found


_OWN_READING = re.compile(
    r"nagelezen door (?:de )?leider|zelf (?:na)?gelezen|(?:re)?read by the lead", re.IGNORECASE
)


def _text_values(block: list[str]) -> str:
    out = []
    for line in block:
        _, _, rest = line.partition(" ")
        tag, _, value = rest.partition(" ")
        out.append(value if tag == "CONC" else "\n" + value)
    return "".join(out)


def unread_proven_links(old: str, new: str) -> list[tuple[str, str]]:
    """New FAMC links with a QUAY 3 citation while no citation under the link marks a reading by the leader
    himself ("nagelezen door leider"). I1218001, I1224001 and I1221009 linked children as proven on an index
    citation or a helper agent's reading; an index or a helper's reading is never the record of proven."""
    before, after = records(old), records(new)
    found = []
    for xref, lines in after.items():
        old_blocks = _famc_blocks(before.get(xref, []))
        for fam, block in _famc_blocks(lines).items():
            if (fam not in old_blocks and "3 QUAY 3" in block
                    and not _OWN_READING.search(_text_values(block))):
                found.append((xref, fam))
    return found


# Civil registration known only from its index: the citation says so, the lead had no scan to read.
_INDEX_RECORD = re.compile(r"index record,? no scan|indexakte,? geen scan|index(?:record)?,? (?:zonder|geen) scan", re.I)


def index_only(new: str, xref: str, fam: str) -> bool:
    """Whether the new link's citations say they rest on an index record without a scan."""
    return bool(_INDEX_RECORD.search(_text_values(_famc_blocks(records(new).get(xref, [])).get(fam, []))))


_DMY = re.compile(r"\b(\d{1,2})-(\d{1,2})-(\d{4})\b")


def future_dates(texts: dict[str, str], today: dt.date) -> list[str]:
    """Dates after today in new text: a reading dated tomorrow ("12-11" written on 11-11) is a typo
    that a reader takes for a later check."""
    found = []
    for where, text in texts.items():
        for m in _DMY.finditer(text):
            try:
                day = dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
            except ValueError:
                continue
            if day > today:
                found.append(t("{where}: date {date} lies after today", where=where, date=m.group(0)))
    return found


def _grades(text: str) -> set[str]:
    return {_GRADES[w.lower()] for w in _GRADE.findall(_NOT_A_GRADE.sub(" ", text))}


def _changed_rows(queue_old: str, queue_new: str) -> list[dict[str, str]]:
    def rows(text: str) -> list[dict[str, str]]:
        if not text.strip():
            return []
        header, *lines = text.splitlines()
        columns = [LEGACY_COLUMNS.get(c, c) for c in header.split("\t")]
        return [dict(zip(columns, r.split("\t"), strict=False)) for r in lines if r.strip()]

    old = {r.get("id"): r for r in rows(queue_old)}
    return [r for r in rows(queue_new) if old.get(r.get("id")) != r]


def grade_mismatch(queue_old: str, queue_new: str, texts: dict[str, str]) -> list[str]:
    """A queue reason this round wrote with one word of the scale, while a sentence of the report or a new
    question about the same ID uses another one: the same claim got two grades (wachtrij "mogelijk vader",
    report "vermoedelijk"). Only sentences with a single grade count, so a sentence that grades two
    different claims is left alone."""
    found = []
    for row in _changed_rows(queue_old, queue_new):
        pid, reason = row.get("id", ""), row.get("reason", "")
        if len(grades := _grades(reason)) != 1:
            continue
        mention = re.compile(r"\b" + re.escape(pid) + r"\b")
        for where, text in texts.items():
            for line in text.splitlines():
                for sentence in _SENTENCE.split(line):
                    other = _grades(sentence)
                    if mention.search(sentence) and len(other) == 1 and other != grades:
                        found.append(t(
                            "{pid}: queue reason '{reason}', but {where} says: {sentence}",
                            pid=pid, reason=reason[:80], where=where, sentence=" ".join(sentence.split())[:140],
                        ))
    return found


def skipped_but_old(queue_old: str, queue_new: str, ged_new: str) -> list[str]:
    """Queue items this round skipped as possibly living while the tree at the end of the round dates them long
    ago: `queue add` judged them before the round added a birth bound or the parents' deaths."""
    markers = {"possibly living", t("{reason}; possibly living, do not research", reason="").strip("; ")}
    markers |= {m.split(",")[0] for m in markers}
    tree = parse(ged_new)
    found = []
    for row in _changed_rows(queue_old, queue_new):
        person = tree.persons.get(row.get("id", ""))
        reason = row.get("reason", "")
        if row.get("status") == "skipped" and person and any(m in reason for m in markers) \
                and not possibly_living(person, tree):
            found.append(person.id)
    return found


def _mail_tags(text: str) -> set[str]:
    """Each [mail: ...] question as the text up to its tag, so rewording the question after it is no new one."""
    return {" ".join(m.group(0).split()) for m in re.finditer(r"^.*?\[mail:[^\]]*\]", text, re.MULTILINE)}


def proven_next_to_helper(report: str) -> list[str]:
    """Sentences (or list items) of the report that call something proven and name a helper's reading.
    Per sentence, not per paragraph: a paragraph that proves a link on the lead's own reading and mentions a
    helper only for a negative search or an unlinked sibling gave false alarms."""
    found = []
    for part in re.split(r"\n|(?<=[.;!?])\s+(?=[A-Z*(\"'])", report):
        lowered = re.sub(r"['\"‘“](?:bewezen|proven)['\"’”]", "", part.lower())
        helper = "hulpagent" in lowered or "helper agent" in lowered
        proven = "bewezen" in lowered or "proven" in lowered
        negated = "niet bewezen" in lowered or "not proven" in lowered
        if helper and proven and not negated:
            found.append(part.strip())
    return found


def mail_while_unread(questions_new: str, report_new: str, questions_old: str = "") -> list[str]:
    """Sentences of the report that still call a source unread, in a round that adds a [mail: ...] question:
    a mail only goes out when every other source is exhausted. A source that is not online is no reason to
    wait."""
    if not _mail_tags(questions_new) - _mail_tags(questions_old):
        return []
    found = []
    for line in report_new.splitlines():
        flat = " ".join(line.split())
        if (m := _UNREAD.search(flat)) and not _SUPERSEDED.search(flat):
            found.append(flat[max(0, m.start() - 100):m.end() + 60])
    return found


def _fragments(quote: str) -> list[str]:
    pieces = re.split(r"\s*(?:\[\.\.\.\]|\.\.\.|…)\s*", " ".join(quote.split()).lower())
    return [s for s in pieces if len(s) >= 20]


def helper_quotes(report: str, story: str) -> list[str]:
    """Quotes the report attributes to a helper's reading that the life story repeats without a reservation in
    that sentence or the next."""
    fragments = set()
    for sentence in _SENTENCE.split(report):
        if _HELPER_READING.search(sentence):
            for quote in _QUOTE.findall(sentence):
                fragments.update(_fragments(quote))
    sentences = _SENTENCE.split(story)
    found = []
    for i, sentence in enumerate(sentences):
        flat = " ".join(sentence.split()).lower()
        # A shorter quote cut from the helper's passage ("dienen en oppassen") counts too.
        short = [" ".join(q.split()).lower() for q in _SHORT_QUOTE.findall(sentence)]
        short = [q for q in short if len(q.split()) >= 3]  # not a formula such as "wonende alhier"
        repeated = any(f in flat for f in fragments) or any(q in f for q in short for f in fragments)
        if repeated and not _RESERVATION.search(" ".join(sentences[i:i + 2])):
            found.append(" ".join(sentence.split())[:160])
    return found


_PROVEN_ON_DERIVED = re.compile(
    r"\b(?:bewezen|proven)\s+(?:op|uit|volgens|on|from|by)\s+(?:het|de|een|the|an?)\s+"
    r"(?:regest(?:en)?|index|catalogus(?:titel)?|catalogue(?: title)?|inventaris(?:beschrijving)?|abstract)\b",
    re.IGNORECASE,
)
# An enumerated feature "(2) residence ..." whose head word belongs to the name: name, patronymic and place.
_NAME_ITEM = re.compile(
    r"\(\s*(?:\d|i{1,3}|[a-c])\s*\)\s*(?:de |het |zijn |haar |the |his |her )?"
    r"(?:naam|namen|patroniem|achternaam|familienaam|woonplaats|plaats|name|patronymic|surname|residence|place)\b"
    r"(?! van (?:zijn|haar|de|het) | of (?:his|her|the) | onder | among )",
    re.IGNORECASE,
)


_ONE_FEATURE = re.compile(r"(?:één|een|one|single) kenmerk|one feature|samen één|together one", re.IGNORECASE)


def proven_on_derived(texts: dict[str, str]) -> list[str]:
    """'Proven on the regest/index': a derived source is never the record of 'proven'."""
    found = []
    for where, text in texts.items():
        for sentence in _SENTENCE.split(text):
            if _PROVEN_ON_DERIVED.search(sentence) and not _NOT_PROVEN.search(sentence):
                found.append(t(
                    "{where}: 'proven' on a derived source (regest, index, catalogue): {sentence}",
                    where=where,
                    sentence=" ".join(sentence.split())[:140],
                ))
    return found


def name_counted_twice(texts: dict[str, str]) -> list[str]:
    """Name, patronymic and place are one feature; reviews kept finding them counted as (1) and (2)."""
    found = []
    for where, text in texts.items():
        for sentence in (s for line in text.splitlines() for s in _SENTENCE.split(line)):
            if len(_NAME_ITEM.findall(sentence)) >= 2 and not _ONE_FEATURE.search(sentence):
                found.append(t(
                    "{where}: place, patronymic or surname counted as a separate feature "
                    "(name, patronymic and place are one): {sentence}",
                    where=where,
                    sentence=" ".join(sentence.split())[:140],
                ))
    return found


_SECOND_FEATURE = re.compile(r"\b(?:tweede|derde) kenmerk|\b(?:second|third) feature", re.IGNORECASE)
# Lower case only: "Peter" and "Peeter" are given names, "peter" and "meter" the godparents.
_NAME_FEATURE = re.compile(
    r"\b(?:peet|peten|peters?|peetouders?|meters?|peterschap|meterschap|patroniem|naamvorm|vernoem\w*"
    r"|godparents?|godmother|godfather|patronymic|name form|named after)\b"
)
_DENIAL = re.compile(
    r"\b(?:nooit|geen|niet|zou|ontbreekt|alleen namen|één kenmerk|rust op een naam|never|not|no|would|missing)\b",
    re.IGNORECASE,
)


def name_as_second_feature(texts: dict[str, str]) -> list[str]:
    """A godparent, a patronymic or a naming pattern offered as the second feature next to a record: those are
    names, one feature with the name itself (godparents, a patronymic, a godmother in three rounds)."""
    found = []
    for where, text in texts.items():
        for sentence in (s for line in text.splitlines() for s in _SENTENCE.split(line)):
            bare = _QUOTE.sub("", sentence)
            m = _SECOND_FEATURE.search(bare)
            near = bare[max(0, m.start() - 60):m.end() + 60] if m else ""
            if m and _NAME_FEATURE.search(near) and not _DENIAL.search(bare):
                found.append(t(
                    "{where}: a name feature (godparent, patronymic, naming) as second feature; a name is never "
                    "the second feature: {sentence}",
                    where=where, sentence=" ".join(sentence.split())[:140],
                ))
    return found


_ABSENCE = re.compile(
    r"\bgeen (?:eigen )?(?:doop|huwelijk|huwelijksakte|begrafenis|sterfakte|overlijdensakte|ander kind|kinderen"
    r"|akte bij|kohier|testament|rechtszaak)\b"
    r"|\bkomt (?:daar |er |hij |zij )?(?:niet|nergens) voor\b|\bkan niet bestaan\b"
    r"|\bno (?:own )?(?:baptism|marriage|burial|death record|other child|will)\b|\bcannot exist\b"
    r"|\bdoes not (?:appear|occur)\b",
    re.IGNORECASE,
)
# "Not named in the division of 1773, so died before it": a conclusion drawn from what a record leaves out.
# "In January 1707 seven of the eleven children were still alive": a division names seven, it does not
# say the other four were dead (a round the day after another had that sentence struck).
_ABSENCE_CONCLUSION = re.compile(
    r"\b(?:niet (?:genoemd|vermeld|opgenomen|aanwezig)|ontbre(?:ekt|ken)|sta(?:at|an) niet) (?:in|bij|op) "
    r"[^.;:]{0,80}?,? (?:en )?(?:dus|zodat)\b"
    r"|\bleefden\b[^.;:]{0,30}?\bnog\b[^.;:]{0,20}?\bvan (?:de|haar|zijn|hun)\b[^.;:]{0,25}?\bkinderen\b"
    r"|\bnot (?:named|mentioned|listed|present) (?:in|at|on) [^.;:]{0,80}?,? (?:and )?(?:so|thus|therefore)\b"
    r"|\bmissing from [^.;:]{0,80}?,? (?:and )?(?:so|thus|therefore)\b"
    r"|\bof (?:the|her|his|their)\b[^.;:]{0,25}?\bchildren\b[^.;:]{0,25}?\bwere still (?:alive|living)\b",
    re.IGNORECASE,
)
# "The index lacks 1699-1746, so ...": about what a source covers, not about a person.
_COVERAGE = re.compile(r"\bindex|\blijst|\blist", re.IGNORECASE)
_SEARCHED = re.compile(
    r"gevonden|doorzocht|gezocht|bekeken|ingezien|\bin de index\b|found|searched|\bin the index\b", re.IGNORECASE
)


def absence_as_fact(texts: dict[str, str]) -> list[str]:
    """'Not finding is no fact': two rounds wrote "no burial, no marriage" for what was only not found."""
    found = []
    for where, text in texts.items():
        for sentence in (s for line in text.splitlines() for s in _SENTENCE.split(line)):
            bare = _QUOTE.sub("", sentence)
            if (m := _ABSENCE.search(bare)) and not _SEARCHED.search(sentence):
                found.append(t(
                    "{where}: '{words}' reads as a fact; write what was searched and not found: {sentence}",
                    where=where, words=m.group(0), sentence=" ".join(sentence.split())[:140],
                ))
            elif ((m := _ABSENCE_CONCLUSION.search(bare)) and not _RESERVATION.search(bare[m.start():])
                  and not _COVERAGE.search(m.group(0))):
                found.append(t(
                    "{where}: '{words}' concludes from what a record leaves out; give it a word of the scale: {sentence}",
                    where=where, words=m.group(0), sentence=" ".join(sentence.split())[:140],
                ))
    return found


# A holding is the second feature only with the same abutters: size, co-owner and location alone are
# indications (one round had no abutters at all; another had all four abutters differing, yet "proven").
_PROVEN = re.compile(r"\bbewezen\b|\bproven\b", re.IGNORECASE)
_NOT_PROVEN = re.compile(
    r"\bniet (?:\w+ )?bewezen\b|\bbewezen is (?:het|dat|dit) niet\b|\bnot (?:\w+ )?proven\b"
    r"|\bproven it is not\b|\bvan [^.;:]{0,40}? naar bewezen\b|\bto proven\b",
    re.IGNORECASE,
)
_ABUTTERS_DIFFER = re.compile(
    r"\bbelending\w*\b[^.;]{0,120}?\b(?:verschil\w*|wijk\w* af|afwijk\w*|anders|ontbre\w*|onbekend)\b"
    r"|\b(?:verschil\w*|wijk\w* af|afwijk\w*)\b[^.;]{0,60}?\bbelending\w*\b"
    r"|\bzonder belendingen\b"
    r"|\babutters?\b[^.;]{0,120}?\b(?:differ\w*|deviat\w*|unknown|missing|not given)\b"
    r"|\b(?:differ\w*|deviat\w*)\b[^.;]{0,60}?\babutters?\b|\bwithout abutters\b",
    re.IGNORECASE,
)


def _join_notes(lines: list[str]) -> str:
    """New NOTE texts one per line, with CONC joined, so a check sees a whole NOTE and not one 255-char piece."""
    notes: list[str] = []
    for line in lines:
        parts = line.split(" ", 2)
        if len(parts) < 3:
            continue
        if parts[1] == "NOTE":
            notes.append(parts[2])
        elif parts[1] == "CONC" and notes:
            notes[-1] += parts[2]
        elif parts[1] == "CONT" and notes:
            notes[-1] += " " + parts[2]
    return "\n".join(notes)


def proven_with_differing_abutters(texts: dict[str, str]) -> list[str]:
    """A paragraph that calls something proven while it says the abutters differ or are missing."""
    found = []
    for where, text in texts.items():
        for paragraph in text.splitlines():
            if not (m := _ABUTTERS_DIFFER.search(paragraph)):
                continue
            if _PROVEN.search(_NOT_PROVEN.sub("", paragraph)):
                found.append(t(
                    "{where}: 'proven' while the abutters differ or are missing ('{words}'); the same holding is "
                    "a second feature only with the same abutters, otherwise probable: {paragraph}",
                    where=where, words=" ".join(m.group(0).split())[:60], paragraph=" ".join(paragraph.split())[:140],
                ))
    return found


_CASE_A = re.compile(r"\b(?:geval|case) A\b")
_NOT_CASE_A = re.compile(
    r"\b(?:geen|niet|not|no) (?:een )?(?:geval|case) A\b|\b(?:geval|case) B\b|~~", re.IGNORECASE
)
_DECIDED = re.compile(r"\bbesl(?:uit|ist|oten)\b|\bdecid(?:ed|es)\b|\bdecision\b", re.IGNORECASE)


_PRESUMED_ONLY = re.compile(r"vermoedelijk|presum", re.IGNORECASE)
_PROBABLE = re.compile(r"waarschijnlijk|probab", re.IGNORECASE)


def _case_a_sentences(report_new: str) -> list[str]:
    return [
        " ".join(sentence.split())[:160]
        for sentence in (s for line in report_new.splitlines() for s in _SENTENCE.split(line))
        if _CASE_A.search(sentence) and not _NOT_CASE_A.search(sentence) and not _DECIDED.search(sentence)
    ]


def _presumed(sentence: str) -> bool:
    return bool(_PRESUMED_ONLY.search(sentence)) and not _PROBABLE.search(sentence)


def case_a_without_question(report_new: str, questions_new: str) -> list[str]:
    """A probable link (case A) is the user's decision; three rounds named it in the report without a question
    for it in the open questions file, so the decision never reached the user."""
    if _CASE_A.search(questions_new):
        return []
    return [s for s in _case_a_sentences(report_new) if not _presumed(s)][:1]


def case_a_on_presumption(report_new: str) -> list[str]:
    """Case A is a probable link waiting for the user's decision; twice a lead put the label on a presumed,
    unlinked identification, which is only a NOTE and an open question."""
    return [s for s in _case_a_sentences(report_new) if _presumed(s)][:1]


_KIN = (
    r"broer|zus|zuster|dochter|zoon|vader|moeder|ouders|grootvader|grootmoeder|oom|tante|schoonzoon|schoondochter"
    r"|brother|sister|daughter|son|father|mother|parents|grandfather|grandmother|uncle|aunt|son-in-law"
)
_KIN_WORD = re.compile(rf"\b({_KIN})s?\b", re.IGNORECASE)
_GRADE_STEM = re.compile(r"vermoedelijk|waarschijnlijk|mogelijk|presum|probab|possib", re.IGNORECASE)
_OPEN_HEADING = re.compile(r"\?|[\"“„]|\bzonder\b|\bwithout\b|ouders,? partners|parents,? partners", re.IGNORECASE)
_GRADED_KIN = re.compile(rf"\b(?:{'|'.join(_GRADES)})\s+(?:\w+\s+){{0,3}}?({_KIN})s?\b", re.IGNORECASE)


def heading_firmer_than_text(texts: dict[str, str]) -> list[str]:
    """A heading "a widow and her brother marry ..." over a text that says "presumably her brother": the
    reader takes the heading as the finding. A kinship word in a heading without a grade, graded below it.
    A question, a quoted word or the fixed section on parents and partners is no claim."""
    found = []
    for where, text in texts.items():
        heading, body = "", []
        for line in [*text.splitlines(), "# "]:
            if not line.startswith("#"):
                body.append(line)
                continue
            if heading and not _GRADE_STEM.search(heading) and not _OPEN_HEADING.search(heading):
                graded = {m.group(1).lower() for m in _GRADED_KIN.finditer("\n".join(body))}
                kin = sorted({m.group(1).lower() for m in _KIN_WORD.finditer(heading)} & graded)
                if kin:
                    found.append(t(
                        "{where}: heading states '{kin}' as a fact, the text below grades it: {heading}",
                        where=where, kin=", ".join(kin), heading=heading.lstrip("# ").strip()[:120],
                    ))
            heading, body = line, []
    return found


_IDENTIFICATION = re.compile(
    r"\bIdentificat(?:ie|ion)(?: \([^)]*\))?:|\b[Dd]at het (?:onze|dezelfde|zijn|haar) \w+ is, volgt uit\b"
    r"|\b[Tt]hat (?:this|it) is (?:our|the same) \w+ follows from\b"
)
_ANY_GRADE = re.compile(r"\b(?:bewezen|proven|" + "|".join(_GRADES) + r")\b", re.IGNORECASE)


def ungraded_identification(texts: dict[str, str]) -> list[str]:
    """An identification argued without a word of the scale ("Identificatie: same co-buyer ...", "Dat het onze
    Jan is, volgt uit ..."): the reader cannot tell proven from probable. Two rounds in a row (I1265002, I500001)."""
    found = []
    for where, text in texts.items():
        for sentence in (s for line in text.splitlines() for s in _SENTENCE.split(line)):
            m = _IDENTIFICATION.search(sentence)
            if m and not _ANY_GRADE.search(_NOT_A_GRADE.sub(" ", sentence)):
                found.append(t(
                    "{where}: identification without a word of the certainty scale: {sentence}",
                    where=where, sentence=" ".join(sentence[m.start():].split())[:140],
                ))
    return found


def _sentences(text: str) -> list[str]:
    return [" ".join(s.split()) for line in text.splitlines() if line.strip() and not line.startswith(("#", "!["))
            for s in _SENTENCE.split(line) if len(s.split()) >= 6]


def stories_left_out(brief: str, stories_dir: str, changed: set[str]) -> list[str]:
    """A brief for two stories once got only the round person's story rewritten, although its first line named
    both. Life stories the brief names by path that the branch did not touch."""
    named = dict.fromkeys(re.findall(rf"{re.escape(stories_dir)}/(\w+)\.md", brief))
    return [pid for pid in named if f"{stories_dir}/{pid}.md" not in changed]


def dropped_sentences(story_old: str, story_new: str) -> list[str]:
    """An update round only adds what the tree gained; one story lost a closing sentence and another broke
    'two months later' by inserting a paragraph. Sentences of the old story with no close match in the new one."""
    new = _sentences(story_new)
    return [
        s for s in _sentences(story_old)
        if not any(difflib.SequenceMatcher(None, s, n).ratio() >= 0.6 for n in new)
    ]


def off_scale(texts: dict[str, str]) -> list[str]:
    """Certainty words that are not on the scale; reviews kept finding 'aantoonbaar' in five rounds out of six."""
    found = []
    for where, text in texts.items():
        for sentence in _SENTENCE.split(text):
            if m := _OFF_SCALE.search(sentence):
                found.append(t(
                        "{where}: '{word}' is not on the certainty scale: {sentence}",
                        where=where,
                        word=m.group(1),
                        sentence=" ".join(sentence.split())[:140],
                    ))
    return found


_OWN_EVENTS = ("BIRT", "CHR", "BAPM")
_WRONG_PRONOUN = {
    "F": re.compile(r"\b(?:Zijn|His)\s+(?:moeder|vader|ouders|mother|father|parents)\b"),
    "M": re.compile(r"\b(?:Haar|Her)\s+(?:moeder|vader|ouders|mother|father|parents)\b"),
}


def _own_event_notes(lines: list[str]) -> str:
    """NOTE text under the record's own birth and baptism, where the parents named are the person's."""
    out, event = [], ""
    for line in lines:
        if line.startswith("1 "):
            event = line.split(" ")[1]
        elif event in _OWN_EVENTS:
            out.append(line)
    return _joined_notes(out)


def pronoun_mismatch(old: str, new: str) -> list[tuple[str, str]]:
    """A NOTE copied from a brother kept "Zijn moeder" at his sister."""
    before = records(old)
    found = []
    for xref, lines in records(new).items():
        sex = next((line[6:].strip() for line in lines if line.startswith("1 SEX ")), "")
        if sex not in _WRONG_PRONOUN:
            continue
        old_text = _own_event_notes(before.get(xref, []))
        for m in _WRONG_PRONOUN[sex].finditer(_own_event_notes(lines)):
            if m.group(0) not in old_text:
                found.append((xref, m.group(0)))
    return found


def new_lines(old: str, new: str) -> list[str]:
    existing = set(old.splitlines())
    return [r for r in new.splitlines() if r not in existing]


def long_lines(old: str, new: str) -> list[str]:
    return [r for r in new_lines(old, new) if len(r) > _MAX_LINE]


_GEDCOM_LINE = re.compile(r"^\d+ \S")


def malformed_lines(old: str, new: str) -> dict[str, int]:
    """Blank or level-less lines a rewrite left between CONC lines, per record; `validate` parses past them."""
    def count(text: str) -> dict[str, int]:
        found: dict[str, int] = {}
        record = "HEAD"
        lines = text.lstrip("\ufeff").split("\r\n" if "\r\n" in text else "\n")
        if lines and not lines[-1]:
            lines.pop()
        for line in lines:
            if m := _RECORD.match(line):
                record = m.group(1)
            if not _GEDCOM_LINE.match(line) or "\r" in line or "\n" in line:
                found[record] = found.get(record, 0) + 1
        return found
    before, after = count(old), count(new)
    return {x: n - before.get(x, 0) for x, n in after.items() if n > before.get(x, 0)}


def removed_rows(old: str, new: str) -> list[str]:
    after = set(new.splitlines())
    # The header line is skipped: the table's column names were translated.
    return [r for r in old.splitlines()[1:] if r.strip() and r not in after]


def new_queue_ids(old: str, new: str) -> set[str]:
    def ids(text: str) -> set[str]:
        return {r.split("\t", 1)[0] for r in text.splitlines()[1:] if r.strip()}
    return ids(new) - ids(old)


def id_block(queue_text: str, pid: str) -> str:
    header, *rows = queue_text.splitlines()
    columns = [LEGACY_COLUMNS.get(c, c) for c in header.split("\t")]
    for row in rows:
        values = dict(zip(columns, row.split("\t"), strict=False))
        if values.get("id") == pid:
            return values.get("id_block", "")
    return ""


def htr_count(log: str, pid: str, since: dt.datetime) -> int:
    count = 0
    for line in log.splitlines():
        stamp, _, rest = line.partition("\t")
        try:
            moment = dt.datetime.fromisoformat(stamp)
        except ValueError:
            continue
        if moment >= since and f"dr-{pid}/" in rest:
            count += 1
    return count


def check(
    pid: str,
    ged_old: str,
    ged_new: str,
    queue_old: str,
    queue_new: str,
    coords_old: str,
    coords_new: str,
    report_new: str,
    account: str,
    htr: int,
    report_full: str = "",
    story: str = "",
    questions_new: str = "",
    questions_old: str = "",
    today: dt.date | None = None,
) -> Outcome:
    """`report_new` is only the text this branch added to the report, `report_full` the whole report,
    `questions_new` the lines it added to the open questions, `questions_old` those questions before."""
    u = Outcome()
    for row in removed_rows(coords_old, coords_new):
        u.errors.append(t("coordinate table: row removed or changed (only adding is allowed): {row}", row=row[:120]))
    numbers = {int(next(g for g in groups if g)) for groups in _HTR_COUNT.findall(report_new)}
    if htr not in numbers:
        reported = ", ".join(map(str, sorted(numbers))) or t("none")
        u.errors.append(t(
            "Transkribus: {count} recognitions in the log for dr-{pid}, the report mentions {reported}",
            count=htr,
            pid=pid,
            reported=reported,
        ))
    if account and account not in report_new:
        u.errors.append(t(
                "the report does not mention the account '{account}' (output/account) in the new text",
                account=account,
            ))
    added = new_queue_ids(queue_old, queue_new)
    mentioned = set(_ID.findall(report_new))
    for x in sorted(added - mentioned):
        u.errors.append(t("queue: {pid} added, but the report does not mention it", pid=x))
    block = id_block(queue_new, pid)
    for x in out_of_reach(ged_old, ged_new, pid, block):
        u.warnings.append(t("{xref} changed outside the reach of {pid}: does the report explain that?", xref=x, pid=pid))
    for x, line in vanished_values(ged_old, ged_new):
        u.warnings.append(t("{xref}: '{line}' vanished without a NOTE naming the old value", xref=x, line=line))
    for x, line in vanished_metadata(ged_old, ged_new):
        u.warnings.append(t("{xref}: program line '{line}' removed", xref=x, line=line))
    dropped = dropped_note_sentences(ged_old, ged_new, report_full or report_new)
    if dropped and says_nothing_removed(report_new):
        u.warnings.append(t(
            "the report says nothing was removed, but {count} NOTE sentence(s) are gone: quote them under "
            "'Notes replaced or rewritten' with what took their place", count=len(dropped),
        ))  # fmt: skip
    for x, sentence in dropped[:8]:
        u.warnings.append(t(
            "{xref}: NOTE sentence gone from the record and not quoted in the report (Notes replaced or rewritten): "
            "{sentence}",
            xref=x, sentence=sentence[:160],
        ))
    for fam, a, date_a, b, date_b, days in close_christenings(ged_old, ged_new):
        u.warnings.append(t(
            "gap of {days} days between baptisms of {a} ({date_a}) and {b} ({date_b}) in {fam}: "
            "two mothers, a wrong reading or a wrongly linked child?",
            days=days, a=a, date_a=date_a, b=b, date_b=date_b, fam=fam,
        ))
    for x, ev in old_values_elsewhere(ged_old, ged_new):
        u.warnings.append(t("{xref} still has '{event}', a value this round corrected elsewhere", xref=x, event=ev))
    for x in skipped_but_old(queue_old, queue_new, ged_new):
        u.warnings.append(t(
            "queue: {pid} skipped as possibly living, but the tree now dates him or her before {year}: set to open?",
            pid=x, year=LIVING_CUTOFF_YEAR,
        ))
    u.warnings.extend(grade_mismatch(
        queue_old, queue_new, {t("report"): report_new, t("open questions"): questions_new},
    ))
    for sentence in mail_while_unread(questions_new, report_new, questions_old)[:3]:
        u.warnings.append(t(
            "open questions: a new [mail: ...] question, while the report still calls a source unread: {sentence}",
            sentence=sentence,
        ))
    for sentence in proven_next_to_helper(report_new):
        u.warnings.append(t("report: 'proven' next to a helper agent's reading: {paragraph}", paragraph=sentence[:160]))
    for x, fam in derived_links(ged_old, ged_new):
        u.warnings.append(
            t(
                "{xref}: new FAMC @{fam}@ without QUAY 1, while a NOTE derives the identity: "
                "proven, or probable (case A, mark it and ask the user)?",
                xref=x,
                fam=fam,
            )
        )
    for x, fam in unsourced_links(ged_old, ged_new):
        u.warnings.append(t("{xref}: new FAMC @{fam}@ without a SOUR under the link", xref=x, fam=fam))
    for x, fam in unmarked_links(ged_old, ged_new):
        u.warnings.append(t(
            "{xref}: new FAMC @{fam}@ with only QUAY 2 sources: proven (QUAY 3) or probable "
            "(case A: QUAY 1 and a decision of the user)?",
            xref=x, fam=fam,
        ))
    for x, fam in unread_proven_links(ged_old, ged_new):
        if index_only(ged_new, x, fam):
            u.warnings.append(t(
                "{xref}: new FAMC @{fam}@ with a QUAY 3 source that is an index record without scan: "
                "read the record, or QUAY 2",
                xref=x, fam=fam,
            ))
            continue
        u.warnings.append(t(
            "{xref}: new FAMC @{fam}@ with a QUAY 3 source, but no citation marks a reading by the leader "
            "himself (an index or a helper agent's reading is not proven)",
            xref=x, fam=fam,
        ))
    for x, words in pronoun_mismatch(ged_old, ged_new):
        u.warnings.append(t("{xref}: '{words}' in a birth or baptism NOTE does not match the sex", xref=x, words=words))
    for x, tag in flag_with_date(ged_old, ged_new):
        u.warnings.append(t("{xref}: '1 {tag} Y' with a DATE under it: write '1 {tag}' without the Y", xref=x, tag=tag))
    for x in quay3_on_unread_citation(ged_old, ged_new):
        u.warnings.append(t(
            "{xref}: QUAY 3 on a helper agent's reading or the index alone: proven needs the scan read by the lead; "
            "read the scan, or set QUAY 2 and write 'according to the index'",
            xref=x,
        ))
    for xref, n in malformed_lines(ged_old, ged_new).items():
        u.errors.append(t(
            "GEDCOM: {count} new blank or malformed line(s) in {xref} (every line starts with a level number; "
            "a stray CR splits a line): remove them",
            count=n,
            xref=xref,
        ))
    for line in long_lines(ged_old, ged_new):
        u.errors.append(t(
                "GEDCOM: new line of {length} characters (max {max}, split with CONC): {line}",
                length=len(line),
                max=_MAX_LINE,
                line=line[:80],
            ))
    new_notes = "\n".join(r.split(" ", 2)[2] for r in new_lines(ged_old, ged_new)
                          if r.split(" ", 2)[1:2] in (["NOTE"], ["CONC"], ["CONT"]) and r.count(" ") >= 2)
    u.warnings.extend(off_scale({t("report"): report_new, "GEDCOM": new_notes}))
    u.warnings.extend(absence_as_fact({t("report"): report_new, "GEDCOM": new_notes, t("life story"): story}))
    notes_joined = _join_notes(new_lines(ged_old, ged_new))
    u.warnings.extend(proven_with_differing_abutters({t("report"): report_new, "GEDCOM": notes_joined, t("life story"): story}))
    for sentence in case_a_without_question(report_new, questions_new):
        u.warnings.append(t(
            "report names case A, but no new line in the open questions asks the user to decide: {sentence}",
            sentence=sentence,
        ))
    for sentence in case_a_on_presumption(report_new):
        u.warnings.append(t(
            "report names case A for a presumed identification (case A is a probable link; a presumption is a "
            "NOTE and an open question, without a decision): {sentence}",
            sentence=sentence,
        ))
    u.warnings.extend(heading_firmer_than_text({t("report"): report_new, t("life story"): story}))
    u.warnings.extend(proven_on_derived({t("report"): report_new, "GEDCOM": new_notes, t("life story"): story}))
    u.warnings.extend(name_counted_twice({t("report"): report_new, "GEDCOM": new_notes}))
    joined_notes = "".join(
        (" " if r.split(" ", 2)[1] != "CONC" else "") + r.split(" ", 2)[2] for r in new_lines(ged_old, ged_new)
        if r.split(" ", 2)[1:2] in (["NOTE"], ["CONC"], ["CONT"]) and r.count(" ") >= 2
    )
    u.warnings.extend(ungraded_identification(
        {t("report"): report_new, "GEDCOM": joined_notes, t("life story"): story}
    ))
    u.warnings.extend(name_as_second_feature(
        {t("report"): report_new, "GEDCOM": joined_notes, t("life story"): story}
    ))
    u.warnings.extend(future_dates(
        {t("report"): report_new, "GEDCOM": new_notes, t("open questions"): questions_new}, today or dt.date.today(),
    ))
    u.warnings.extend(
        t("GEDCOM: quote from a helper agent's reading without reservation in a new NOTE: {quote}", quote=z)
        for z in helper_quotes(report_full, joined_notes)
    )
    u.warnings.extend(_story_warnings(report_full, story))
    u.warnings.extend(_title_warnings(ged_new, pid, story))
    return u


def _title_warnings(ged_new: str, pid: str, story: str) -> list[str]:
    return [
        t("life story title names {year} without a birth, baptism, death or burial date with that year in the tree",
          year=year)
        for year in ungrounded_title_years(ged_new, pid, story)
    ]


def _story_warnings(report: str, story: str) -> list[str]:
    return [
        t("life story: quote from a helper agent's reading without reservation: {quote}", quote=z)
        for z in helper_quotes(report, story)
    ] + off_scale({t("life story"): story})


def _git(root: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else ""


def _show(root: Path, ref: str, *paths: str) -> str:
    for path in paths:
        if text := _git(root, "show", f"{ref}:{path}"):
            return text
    return ""


def _marker(directory: Path, *names: str) -> Path | None:
    return next((p for n in names if (p := directory / n).exists()), None)


def review_branch(root: Path, pid: str) -> Outcome:
    branch = f"dr/{pid}"
    base = _git(root, "merge-base", "main", branch).strip()
    if not base:
        raise ValueError(t("branch {branch} not found", branch=branch))
    project = settings.current()
    report = f"{project.rel('person_reports').as_posix()}/{pid}.md"

    def added_lines(path: str) -> str:
        return "\n".join(
            r[1:]
            for r in _git(root, "diff", f"{base}..{branch}", "--", path).splitlines()
            if r.startswith("+") and not r.startswith("+++")
        )

    added = added_lines(report)
    questions = added_lines(project.rel("questions").as_posix())
    common = Path(_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    wt = common.parent / ".worktrees" / f"dr-{pid}"
    report_full = _show(root, branch, report)
    story = _show(root, branch, f"{project.rel('life_stories').as_posix()}/{pid}.md")
    out = wt / project.rel("output")
    if _marker(out, "update", "stale", "bijwerk"):
        old_story = _show(root, base, f"{project.rel('life_stories').as_posix()}/{pid}.md")
        tree_new = _show(root, branch, project.rel("gedcom").as_posix())
        brief_file = out / "brief"
        brief = _show(root, branch, brief_file.read_text().strip()) if brief_file.exists() else ""
        changed = set(_git(root, "diff", "--name-only", f"{base}..{branch}").splitlines())
        return Outcome(warnings=_story_warnings(report_full, story) + _title_warnings(tree_new, pid, story) + [
            t("life story: sentence dropped by the update round (only add what the tree gained): {sentence}",
              sentence=z[:160])
            for z in dropped_sentences(old_story, story)
        ] + [
            t("update round: the brief names the life story of {pid}, which the branch did not change", pid=other)
            for other in stories_left_out(brief, project.rel("life_stories").as_posix(), changed)
        ])
    account_file = out / "account"
    account = account_file.read_text().strip() if account_file.exists() else ""
    since = dt.datetime.fromtimestamp(int(_git(root, "log", "-1", "--format=%ct", base).strip()))
    log = next((p for n in ("lineage-htr.log", "ndygen-htr.log") if (p := common / n).exists()), None)
    htr = htr_count(log.read_text(encoding="utf-8") if log else "", pid, since)

    gedcom = project.rel("gedcom")
    queue = project.rel("queue").as_posix()
    # Dutch-named coordinates next to the tree, as coordinates.table_for, for a branch from before the rename.
    coordinates = [(gedcom.parent / name).as_posix() for name in (TABLE.name, "coordinaten.tsv")]

    def show(ref: str, *paths: str) -> str:
        return _show(root, ref, *paths)

    return check(
        pid,
        show(base, gedcom.as_posix()), show(branch, gedcom.as_posix()),
        show(base, queue), show(branch, queue),
        show(base, *coordinates), show(branch, *coordinates),
        added, account, htr, report_full, story, questions, show(base, project.rel("questions").as_posix()),
    )
